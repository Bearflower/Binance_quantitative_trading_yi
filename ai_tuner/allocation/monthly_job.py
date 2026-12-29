"""
月度资金分配主流程

每月初在上一个自然月结束后自动触发，编排完整的月度资金分配流程：

月份口径（需求 §14.1，v1.4 修复）：
- 盈亏归属月（pnl_month）：刚结束的上月，PnL/成交行数采集范围
- 生效月（effective_month）：当前月，作为幂等键、写库 month、配置
  allocation_month、通知卡片月份与返回字典月份，与消费方
  （capital_manager / daily_refresher / dashboard 按当前月查询）对齐

流程：
1. 幂等性检查：查询生效月是否已存在分配记录
2. 计算时间范围：盈亏归属月起止时间
3. 盈亏采集：从数据库查询各策略盈亏归属月已实现盈亏
4. 分配计算：按收益率排名或首月默认比例计算分配方案
5. 写入存储：数据库 + 配置文件
6. 飞书通知：推送月度分配报告卡片
"""

from datetime import datetime, timezone, timedelta
from dataclasses import replace
import math
import time
import inspect
from typing import Any, Dict, List, Optional, Tuple

from shared.entry_risk_policy import allocation_frozen

import structlog

from ai_tuner.allocation.allocation_calculator import (
    AllocationCalculator,
    AllocationResult,
)
from ai_tuner.allocation.balance_provider import get_actual_balance
from ai_tuner.allocation.config_updater import AllocationConfigUpdater
from ai_tuner.allocation.pnl_collector import PnLCollector, AllocationInputUnavailable
from ai_tuner.allocation.history_acceptance import retained_allocation, cap_result, approved_hrs_amount
from ai_tuner.allocation.classic_publication import publish_classic_allocation
from ai_tuner.monitor.classic_account_risk import risk_allows_allocation
from shared.accounting.history_tolerance import read_history_acceptance

logger = structlog.get_logger()

# 中国标准时间时区 (UTC+8)
CST = timezone(timedelta(hours=8))


def _next_month(year: int, month: int) -> Tuple[int, int]:
    """
    计算指定月份的下一个月

    Args:
        year: 年份
        month: 月份（1~12）

    Returns:
        (下一年份, 下一月份)；12 月跨年到次年 1 月
    """
    if month == 12:
        return year + 1, 1
    return year, month + 1


def _resolve_months(now: datetime) -> Tuple[str, str]:
    """
    依据运行时刻推导（盈亏归属月, 生效月）

    月度任务在月初运行：盈亏采集归属已结束的上月，分配记录对当前月生效。

    Args:
        now: 运行时刻

    Returns:
        (pnl_month, effective_month)，格式均为 "YYYY-MM"
    """
    previous_day = datetime(now.year, now.month, 1, tzinfo=now.tzinfo) - timedelta(days=1)
    pnl_month = previous_day.strftime("%Y-%m")
    effective_month = now.strftime("%Y-%m")
    return pnl_month, effective_month


class MonthlyAllocationJob:
    """
    月度资金分配作业

    编排完整的月度分配流程，包含幂等性保护。
    """

    # 幂等性检查：查询当月是否已有分配记录
    _IDEMPOTENCY_CHECK_QUERY = """
        SELECT month, status FROM public.capital_allocation
        WHERE left(month::text, 7) = $1
        LIMIT 1
    """

    # 检查是否为首月：查询是否有任何历史记录
    _FIRST_MONTH_CHECK_QUERY = """
        SELECT COUNT(*) as cnt FROM public.capital_allocation
    """

    # 建表 DDL（幂等，确保表存在）
    _CAPITAL_ALLOCATION_DDL = """
        CREATE TABLE IF NOT EXISTS public.capital_allocation (
            id              SERIAL PRIMARY KEY,
            month           DATE NOT NULL UNIQUE,
            total_capital   DECIMAL(20, 8) NOT NULL,
            strategy_count  INTEGER NOT NULL,
            is_first_month  BOOLEAN NOT NULL DEFAULT FALSE,
            entries         JSONB NOT NULL,
            status          VARCHAR(20) NOT NULL DEFAULT 'active',
            created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """

    def __init__(
        self,
        config: Dict[str, Any],
        db_manager,
        notification_client,
        messenger,
        config_operator,
        rollback_manager,
        binance_client=None,
        account_risk_provider=None,
    ):
        """
        初始化月度分配任务

        Args:
            config: 完整系统配置字典
            db_manager: DatabaseManager 实例
            notification_client: NotificationClient 实例
            messenger: Messenger 实例
            config_operator: ConfigOperator 实例
            rollback_manager: RollbackManager 实例
            binance_client: BinanceClient 实例（可选），用于获取合约账户实际可用余额
        """
        self.config = config
        self.db_manager = db_manager
        self.notification_client = notification_client
        self.messenger = messenger
        self.config_operator = config_operator
        self.rollback_manager = rollback_manager
        self.binance_client = binance_client
        self.account_risk_provider = account_risk_provider

        # 从配置中读取资金分配参数
        self.allocation_cfg = config.get("capital_allocation", {})
        self.participating_strategies = self.allocation_cfg.get("participating_strategies", [])

        # 构建参与策略配置列表（从完整策略列表中筛选）
        self._strategy_configs = self._build_participating_configs()

        # 初始化子模块
        self.pnl_collector = PnLCollector(
            db_manager=db_manager,
            strategies=self._strategy_configs,
            binance_client=binance_client,
            strict_hrs_income=True,
        )
        self.calculator = AllocationCalculator()
        self.config_updater = AllocationConfigUpdater()

    def _build_participating_configs(self) -> List[Dict[str, Any]]:
        """
        从完整策略配置列表中筛选出参与资金分配的策略

        Returns:
            参与策略的配置列表
        """
        all_strategies = self.config.get("strategies", [])
        participating = []
        for s in all_strategies:
            if s.get("strategy_id", "") in self.participating_strategies:
                participating.append(s)
        return participating

    async def _ensure_table(self) -> None:
        """确保 public.capital_allocation 表存在（幂等）"""
        try:
            await self.db_manager.execute_ddl(self._CAPITAL_ALLOCATION_DDL)
        except Exception as e:
            logger.warning("capital_allocation 建表异常（可能已存在）", error=str(e))

    async def _get_actual_balance(self) -> Optional[float]:
        """
        从交易所获取合约账户净资产（USDT）

        委托公共模块 balance_provider.get_actual_balance 实现，保持对外
        方法签名不变，行为等价。有 binance_client 且查询成功返回净资产；
        查询失败或没有 binance_client 返回 None（拒绝本轮分配）。

        Returns:
            净资产（USDT），失败返回 None
        """
        return await get_actual_balance(self.binance_client)

    async def _classic_guard(self):
        if getattr(self.binance_client, 'use_unified_account', True) is not False:
            return None, None
        policy = await read_history_acceptance(self.db_manager, 'default')
        if policy is None or not policy.automatic_allocation or self.account_risk_provider is None:
            raise AllocationInputUnavailable('classic_allocation_approval_or_risk_missing')
        risk = self.account_risk_provider()
        if inspect.isawaitable(risk):
            risk = await risk
        if not risk_allows_allocation(risk, policy, int(time.time()*1000)):
            raise AllocationInputUnavailable('classic_account_risk_not_ready')
        return policy, risk

    async def run_monthly_allocation(
        self,
        pnl_month: Optional[str] = None,
        effective_month: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        执行月度资金分配主流程

        流程：
        1. 确保表存在
        2. 幂等性检查（按生效月）
        3. 计算盈亏归属月时间范围
        4. 盈亏采集
        5. 获取实际余额（有 binance_client 时从交易所查询）
        6. 分配计算（结果月份为生效月）
        7. 写入存储
        8. 飞书通知

        Args:
            pnl_month: 盈亏归属月 "YYYY-MM"（缺省按运行时刻取当月）
            effective_month: 生效月 "YYYY-MM"（缺省取次月）；
                补生成历史月份时由手动脚本显式提供，两者必须同时给出

        Returns:
            分配结果字典（month 为生效月），如果跳过或失败返回 None
        """
        from shared.live_portfolio import four_live
        if four_live():
            logger.warning("四策略切换期间保留原账本，禁止旧分配规则回写")
            return None
        logger.info("月度资金分配开始")

        try:
            policy, initial_risk = await self._classic_guard()
            if self.allocation_cfg.get("mode") == "shadow_only" and policy is None:
                logger.info("资金分配只生成影子结果；实盘恢复须另行审阅批准")
                return None
            if policy is None and await allocation_frozen(self.db_manager):
                logger.warning("整改期间资金分配冻结，保留现有额度及配置")
                return None

            # 0. 确保表存在（幂等）
            if policy is None:
                await self._ensure_table()

            # The signed classic approval is a separate publication authority.
            # The legacy enabled flag remains untouched and still gates PM.
            if policy is None and not self.allocation_cfg.get("enabled", False):
                logger.info("月度资金分配未启用，跳过")
                return None

            # 1. 解析月份口径：盈亏归属月（采集范围）与生效月（幂等键/写库/通知）
            now = datetime.now(CST)
            pnl_month, effective_month = self._resolve_month_inputs(
                now, pnl_month, effective_month
            )

            # 未结束的自然月不能结算，包含显式月份补算入口。
            month_start, month_end = self._calculate_month_range(pnl_month)
            if now < month_end:
                logger.error("盈亏归属月尚未结束，拒绝月度分配",
                             pnl_month=pnl_month, month_end=month_end.isoformat())
                return None

            # 2. 幂等性检查（生效月）
            if await self._check_idempotency(effective_month):
                logger.info("生效月已存在分配记录，跳过", month=effective_month)
                return None

            # 4. 判断是否为首月
            is_first_month = await self._check_is_first_month()

            # 5. 盈亏采集
            retain_history = False
            try:
                pnl_data = await self.pnl_collector.collect_all_realized_pnl(
                    month_start=month_start, month_end=month_end)
            except AllocationInputUnavailable:
                if policy is None or not policy.accepted_from <= month_start < policy.accepted_through:
                    raise
                retain_history, pnl_data = True, None
            if not pnl_data and not retain_history:
                logger.warning("没有采集到任何策略盈亏数据，跳过分配")
                return None

            # Unavailable equity is not a configured bankroll. Never fall back to 1000/config.
            actual_balance = await self._get_actual_balance()
            if actual_balance is None or not math.isfinite(actual_balance) or actual_balance <= 0:
                logger.error("账户净资产无法验证，拒绝资金分配")
                return None
            total_capital = actual_balance
            reserve_ratio = float(self.allocation_cfg["reserve_ratio"])
            rank_ratios = self.allocation_cfg["rank_ratios"]
            fallback_ratios = self.allocation_cfg.get("fallback", {}).get("ratios", {})
            fallback_capitals = self.allocation_cfg.get("fallback", {}).get("capitals", {})

            # 构建策略名称映射
            strategy_names = {
                s.get("strategy_id", ""): s.get("name", s.get("strategy_id", ""))
                for s in self._strategy_configs
            }

            fixed_hrs = (await approved_hrs_amount(self.db_manager,policy,effective_month)
                         if policy is not None else None)
            if retain_history:
                result = await retained_allocation(self.db_manager, policy, month_start, month_end,
                    total_capital, reserve_ratio, effective_month, strategy_names)
            else:
                result = self.calculator.calculate(
                    total_capital=total_capital, pnl_data=pnl_data, is_first_month=is_first_month,
                    fallback_ratios=fallback_ratios, fallback_capitals=fallback_capitals,
                    rank_ratios=rank_ratios, reserve_ratio=reserve_ratio,
                    strategy_names=strategy_names, month=effective_month)
                if policy is not None:
                    result = cap_result(result, policy, reserve_ratio, fixed_hrs_amount=fixed_hrs)
            if policy is not None:
                final_policy, final_risk = await self._classic_guard()
                if final_policy.receipt_sha256 != policy.receipt_sha256:
                    raise AllocationInputUnavailable('classic_allocation_policy_changed')
                # A newer lower signed equity narrows this proposal; never enlarge it.
                result = cap_result(replace(result,total_capital=min(result.total_capital,
                    float(final_risk['current_equity_usd']))),policy,reserve_ratio,fixed_hrs_amount=fixed_hrs)
                total_capital = result.total_capital
                update_success = await publish_classic_allocation(self.db_manager,result,
                    final_policy,final_risk,reserve_ratio,pnl_month)
                if not update_success:
                    logger.info('生效月已由另一任务完成分配，保留已有结果',month=effective_month)
                    return None
            else:
                # Legacy publication retains its existing global freeze and writer.
                update_success = await self.config_updater.update_all(
                    result=result,
                    config=self.config,
                    db_manager=self.db_manager,
                    config_operator=self.config_operator,
                    rollback_manager=self.rollback_manager,
                )

            if not update_success:
                logger.error("配置更新失败，但分配结果已计算")
                # 即使写入失败，也尝试发送通知
                await self._send_notification(result, failed=True)
                return None

            # 8. 飞书通知
            await self._send_notification(result)

            logger.info(
                "月度资金分配完成",
                pnl_month=pnl_month,
                month=effective_month,
                total_capital=total_capital,
                strategy_count=len(result.entries),
                is_first_month=is_first_month,
            )

            return {
                "month": effective_month,
                "total_capital": total_capital,
                "entries": [
                    {
                        "strategy_id": e.strategy_id,
                        "allocated_amount": e.allocated_amount,
                        "allocated_ratio": e.allocated_ratio,
                    }
                    for e in result.entries
                ],
                "is_first_month": is_first_month,
                "caliber": result.caliber,
                "history_acceptance_sha256": result.history_acceptance_sha256,
            }

        except Exception as e:
            logger.error("月度资金分配异常", error=str(e), exc_info=True)
            return None

    def _resolve_month_inputs(
        self,
        now: datetime,
        pnl_month: Optional[str],
        effective_month: Optional[str],
    ) -> Tuple[str, str]:
        """
        解析月份入参

        - 两者均缺省：按运行时刻推导（盈亏归属月=已结束的上月，生效月=当前月）
        - 两者均显式提供：直接使用（手动补生成历史月份场景）
        - 仅提供其一：拒绝执行，避免盈亏范围与记录月份错配（R3 资金安全）

        Args:
            now: 运行时刻
            pnl_month: 显式盈亏归属月（可缺省）
            effective_month: 显式生效月（可缺省）

        Returns:
            (pnl_month, effective_month)
        """
        if pnl_month is None and effective_month is None:
            return _resolve_months(now)
        if pnl_month is None or effective_month is None:
            raise ValueError("pnl_month 与 effective_month 必须同时提供或同时缺省")
        return pnl_month, effective_month

    async def _check_idempotency(self, month: str) -> bool:
        """
        幂等性检查：查询当月是否已有分配记录

        Args:
            month: 月份标识，格式 "YYYY-MM"

        Returns:
            True 表示已存在记录，应跳过
        """
        try:
            row = await self.db_manager.fetch_one(
                self._IDEMPOTENCY_CHECK_QUERY,
                month,
            )
            if row:
                logger.info(
                    "当月已存在分配记录",
                    month=month,
                    status=row.get("status"),
                )
                return True
            return False
        except Exception as e:
            logger.error("幂等性检查异常", error=str(e))
            raise RuntimeError("无法确认生效月是否已有分配记录，停止本轮分配") from e

    async def _check_is_first_month(self) -> bool:
        """
        判断是否为首月分配

        查询 public.capital_allocation 表，如果完全没有记录，就是首月。

        Returns:
            True 表示首月
        """
        try:
            row = await self.db_manager.fetch_one(self._FIRST_MONTH_CHECK_QUERY)
            if row and row.get("cnt", 0) > 0:
                logger.info("存在历史分配记录，非首月")
                return False
            logger.info("无历史分配记录，判定为首月")
            return True
        except Exception as e:
            logger.error("首月判断异常，默认非首月", error=str(e))
            return False

    def _calculate_month_range(self, pnl_month: str) -> Tuple[datetime, datetime]:
        """
        计算盈亏归属月的采集窗口（左闭右开）

        Args:
            pnl_month: 盈亏归属月标识，格式 "YYYY-MM"

        Returns:
            (month_start, month_end)：该月 1 日 00:00:00（含）至次月
            1 日 00:00:00（不含），CST 墙钟时间；跨年由 _next_month 处理
        """
        # 月初第一天 00:00:00（strptime 同时校验月份格式）
        anchor = datetime.strptime(pnl_month, "%Y-%m").replace(tzinfo=CST)
        month_start = anchor

        # 次月第一天 00:00:00（即归属月结束，不包含）
        next_year, next_month = _next_month(anchor.year, anchor.month)
        month_end = datetime(next_year, next_month, 1, tzinfo=CST)

        return month_start, month_end

    async def _send_notification(
        self,
        result: AllocationResult,
        failed: bool = False,
    ) -> None:
        """
        发送月度分配结果通知

        Args:
            result: AllocationResult 对象
            failed: 是否配置更新失败（仅通知已计算的结果）
        """
        try:
            if failed:
                # 配置更新失败通知
                error_msg = (
                    f"月度资金分配计算完成，但配置更新失败，请检查日志。\n"
                    f"月份：{result.month}\n"
                    f"请手动检查并修复配置。"
                )
                await self.messenger.send_error_notification(
                    strategy_name="月度资金分配",
                    strategy_id="monthly_allocation",
                    error_message=error_msg,
                )
            else:
                await self.messenger.send_allocation_card(result)
        except Exception as e:
            logger.error("发送分配通知异常", error=str(e))
