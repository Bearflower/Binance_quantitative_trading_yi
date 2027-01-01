"""
利润提取提醒任务

每天 07:34（北京时间）检查账户总权益是否创新高，
若创新高则计算应提取盈利，通过飞书推送提醒（结果同时写入 07:35 汇总 outbox）。

逻辑：
    - 获取币安账户总权益（totalWalletBalance）
    - 与数据库持久化的历史最高值（ATH）比较
    - 创新高则更新 ATH，计算盈利 = 当前权益 - 初始资金
    - 盈利 > 0 且建议提取额 >= 最小提取额 → 发送通知
    - 每周最多推送一次，避免重复骚扰
"""

from datetime import datetime
from hashlib import sha256
from decimal import Decimal
from typing import Any, Dict, Optional

import json
import os
import time

import structlog
from apscheduler.triggers.cron import CronTrigger

from shared.binance_api import BinanceClient
from shared.database import DatabaseManager
from shared.notification import NotificationClient

try:
    from ai_tuner.ops import digest_outbox
except ImportError:  # 旧镜像没有汇总模块时回退直发
    digest_outbox = None

logger = structlog.get_logger()

# 系统状态表，存储所有系统级全局键值
_SYSTEM_STATE_TABLE = "system_state"

_SKIP_HINT = "（触发时的内容：当前权益 / 初始资金 / 累计盈利 / 建议提取金额及比例 / ATH 变更）"


def _amount(value) -> str:
    """把金额格式化为两位小数；缺失时返回「未知」。"""
    return f"{float(value):.2f}" if value is not None else "未知"


def render_skip(reason: str, *, equity=None, ath=None, initial_capital=None) -> str:
    """渲染未触发时的段落正文（保留「本次未触发」状态行）。"""
    if reason == "disabled":
        detail = "利润提取提醒已在配置中关闭。"
    elif reason == "zero_or_negative_equity":
        detail = f"当前权益 {_amount(equity)} U，未转正，不发送提取建议。"
    elif reason == "not_new_high":
        detail = (
            f"当前权益 {_amount(equity)} U 未超过历史最高 ATH {_amount(ath)} U，"
            "未创新高，不发送提取建议。"
        )
    elif reason == "not_profitable":
        detail = (
            f"当前权益 {_amount(equity)} U，累计盈利未转正"
            f"（初始资金 {_amount(initial_capital)} U），不发送提取建议。"
        )
    elif reason == "below_min_extract":
        detail = f"当前权益 {_amount(equity)} U 创新高，但建议提取额低于最小提取额，本次不发送建议。"
    elif reason == "already_notified_this_week":
        detail = f"本周已发送过提取建议（ATH {_amount(ath)} U），本次不重复提醒。"
    elif reason == "classic_equity_anchor_missing":
        detail = "PM 期末或经典期初权益证据尚未补齐，不计算累计盈利和提取建议。"
    else:
        detail = f"未触发（{reason or '未知原因'}）。"
    return f"【利润提取提醒】本次未触发\n{detail}\n{_SKIP_HINT}"


class ProfitExtractionJob:
    """
    利润提取提醒任务

    每天定时检查账户权益，创新高时发送提取建议通知。
    数据持久化到 system_state 表，重启后 ATH 值不丢失。
    """

    def __init__(
        self,
        db_manager: DatabaseManager,
        notification_client: NotificationClient,
        binance: BinanceClient,
        config: Dict[str, Any],
    ):
        """
        Args:
            db_manager: 数据库管理器
            notification_client: 飞书通知客户端
            binance: 币安 API 客户端
            config: 完整系统配置 dict
        """
        self.db_manager = db_manager
        self.notification_client = notification_client
        self.binance = binance
        self.extraction_cfg = config.get("profit_extraction", {})
        self._ath_balance: Decimal = Decimal("0")
        self._last_notified_week: Optional[str] = None

    # ──────────────────────────────────────
    # 对外接口
    # ──────────────────────────────────────

    async def run_daily_check(self) -> Dict[str, Any]:
        """
        执行每日利润提取检查

        Returns:
            包含检查结果的字典，如 {"action": "skip", "reason": "..."}
        """
        if not self.extraction_cfg.get("enabled", True):
            logger.info("利润提取提醒未启用，跳过")
            await self._publish(render_skip("disabled"), "skip", "未触发")
            return {"action": "skip", "reason": "disabled"}

        try:
            # 1. 获取账户总权益
            account_info = await self.binance.get_account_info()
            classic = getattr(self.binance, "use_unified_account", True) is False
            equity_field = "totalMarginBalance" if classic else "totalWalletBalance"
            total_equity = Decimal(str(account_info[equity_field]))
            initial_capital = Decimal(str(self.extraction_cfg.get("initial_capital_usdt", 500)))
            ath_key = "ath_balance"
            if total_equity <= Decimal("0"):
                await self._publish(
                    render_skip("zero_or_negative_equity", equity=total_equity),
                    "skip", "未触发",
                )
                return {"action": "skip", "reason": "zero_or_negative_equity"}

            if classic and ("PROFIT_RECONSTRUCTION_RECEIPT" in os.environ
                            or "PROFIT_RECONSTRUCTION_SHA256" in os.environ):
                return await self._run_reconstructed(account_info, initial_capital)

            # 2. 加载持久化 ATH
            if classic:
                from shared.accounting.account_cutover import classic_cutover_ms
                from shared.accounting.equity_bridge import main_account, read_financial_anchors, signed_spot_uid_sha256
                cutover = classic_cutover_ms()
                if cutover is None:
                    raise ValueError("利润提取提醒缺少账户切点")
                try:
                    pm_final, classic_open = await read_financial_anchors(
                        self.db_manager, cutover, purpose="profit_scaling",
                        expected_uid=await signed_spot_uid_sha256(self.binance))
                except ValueError as exc:
                    # Preserve the production predecessor's typed missing-anchor diagnostic.
                    from shared.accounting import equity_bridge
                    missing_type = getattr(equity_bridge, "MissingCutoverAnchors", None)
                    if missing_type is not None and isinstance(exc, missing_type):
                        await self._publish(
                            f"【利润提取提醒】{exc}。本次无法计算提取金额，保留原资金基准和历史高水位。",
                            "warn", "待补切换权益凭据")
                        return dict(action="blocked",reason="classic_equity_anchor_missing",missing=exc.missing)
                    if str(exc) != "缺少有效的 PM 期末或经典期初权益":
                        raise
                    logger.info("利润提取提醒等待切换权益证据", reason=str(exc))
                    await self._publish(
                        render_skip("classic_equity_anchor_missing"), "skip", "切换权益证据待补")
                    return {"action": "skip", "reason": "classic_equity_anchor_missing"}
                # Express old capital and peak in opening USDT at the same relative performance.
                factor = classic_open / pm_final
                initial_capital *= factor
                identity = sha256(main_account().encode()).hexdigest()[:24]
                ath_key = f"ath_balance:classic:{identity}:{cutover}"
                pm_peak = await self._read_ath("ath_balance")
                self._ath_balance = max(classic_open, pm_peak * factor, await self._read_ath(ath_key))
            else:
                await self._load_ath_balance()

            # 3. 检查是否创新高
            if total_equity <= self._ath_balance:
                logger.debug("账户权益未创新高", equity=float(total_equity), ath=float(self._ath_balance))
                await self._publish(
                    render_skip("not_new_high", equity=total_equity, ath=self._ath_balance),
                    "skip", "未触发",
                )
                return {"action": "skip", "reason": "not_new_high"}

            # 4. 创新高，更新持久化 ATH
            old_ath = self._ath_balance

            # 5. 计算盈利
            profit = total_equity - initial_capital
            if profit <= Decimal("0"):
                await self._publish(
                    render_skip(
                        "not_profitable", equity=total_equity, ath=self._ath_balance,
                        initial_capital=initial_capital,
                    ),
                    "skip", "未触发",
                )
                return {"action": "skip", "reason": "not_profitable"}

            # 6. 计算建议提取额
            extract_ratio = Decimal(str(self.extraction_cfg.get("extract_ratio", 0.50)))
            min_extract = Decimal(str(self.extraction_cfg.get("min_extract_usdt", 10)))
            extract_amount = profit * extract_ratio

            if extract_amount < min_extract:
                logger.debug(
                    "建议提取额低于最小提取额，跳过",
                    extract_amount=float(extract_amount),
                    min_extract=float(min_extract),
                )
                await self._publish(
                    render_skip("below_min_extract", equity=total_equity, ath=self._ath_balance),
                    "skip", "未触发",
                )
                return {"action": "skip", "reason": "below_min_extract"}

            # 7. 每周最多推送一次
            current_week = datetime.now().strftime("%Y-W%W")
            if self._last_notified_week == current_week:
                await self._publish(
                    render_skip("already_notified_this_week", equity=total_equity, ath=self._ath_balance),
                    "skip", "本周已提醒",
                )
                return {"action": "skip", "reason": "already_notified_this_week"}


            # 8. 写入 07:35 汇总 outbox（不再单独直发，避免重复通知）
            message = self._build_notification(
                total_equity=total_equity,
                initial_capital=initial_capital,
                profit=profit,
                extract_amount=extract_amount,
                extract_ratio=extract_ratio,
                old_ath=old_ath,
            )
            await self._publish(message, "warn", f"已触发，建议提取 {float(extract_amount):.2f} U")
            self._last_notified_week = current_week
            self._ath_balance = total_equity
            await self._save_ath_balance(total_equity, ath_key)
            logger.info(
                "利润提取提醒已发送",
                equity=float(total_equity),
                profit=float(profit),
                extract_amount=float(extract_amount),
            )
            return {
                "action": "notified",
                "equity": float(total_equity),
                "profit": float(profit),
                "extract_amount": float(extract_amount),
            }

        except Exception as e:
            logger.error("利润提取检查异常", error=str(e), exc_info=True)
            await self._publish(f"【利润提取提醒】本次检查异常\n{type(e).__name__}: {e}", "error", "检查异常")
            return {"action": "error", "reason": str(e)}

    async def _run_reconstructed(self, account_info, initial_capital):
        """Explicit reviewed alternative; never synthesize native PM fields."""
        from shared.accounting.account_cutover import classic_cutover_ms
        from shared.accounting.equity_bridge import main_account, signed_spot_uid_sha256
        from ai_tuner.allocation.profit_reconstruction import (
            ReconstructionBlocked, load_receipt, assess, number,
        )
        try:
            account, cutover = main_account(), classic_cutover_ms()
            uid = await signed_spot_uid_sha256(self.binance)
            receipt_sha = os.getenv("PROFIT_RECONSTRUCTION_SHA256", "")
            receipt = load_receipt(os.getenv("PROFIT_RECONSTRUCTION_RECEIPT", ""), receipt_sha,
                                   account, uid, cutover)
            async with self.db_manager.pool.acquire() as conn:
                async with conn.transaction():
                    if not await conn.fetchval("SELECT pg_try_advisory_xact_lock(hashtextextended($1,7241))",
                                               f"profit-reconstruction:{account}:{cutover}"):
                        raise ReconstructionBlocked("profit_check_in_progress")
                    result = await self._run_reconstructed_locked(conn,account_info,initial_capital,
                                                                receipt,receipt_sha,account,cutover)
            publication = result.pop('_publication')
            await self._publish(**publication)
            logger.info('profit_reconstruction_assessed',receipt_sha256=receipt_sha,
                        reason=result['reason'],conservative_profit=str(result['profit']))
            return result
        except ReconstructionBlocked as exc:
            if str(exc) == "profit_check_in_progress":
                return dict(action="skip",reason="reconstruction_evidence_blocked",detail=str(exc))
            await self._publish(f"【利润提取提醒】重建估值证据待核验\n{exc}；不计算提取建议，原始锚点和风险锁不变。",
                                "skip", "重建凭据核验受阻")
            logger.info("profit_reconstruction_blocked", reason=str(exc))
            return dict(action="skip", reason="reconstruction_evidence_blocked", detail=str(exc))

    async def _run_reconstructed_locked(self,conn,account_info,initial_capital,receipt,receipt_sha,account,cutover, *, preview=False):
        from ai_tuner.allocation.profit_reconstruction import ReconstructionBlocked, assess, number
        row = await conn.fetchrow(
            "SELECT payload FROM trading.classic_account_risk_point "
            "WHERE account_id=$1 ORDER BY sample_time_ms DESC LIMIT 1", account)
        if not row:
            raise ReconstructionBlocked("current_financial_evidence_missing")
        risk = json.loads(row["payload"]) if isinstance(row["payload"], str) else dict(row["payload"])
        peak_row = await conn.fetchrow("SELECT value FROM btc_eth.system_state WHERE key=$1", "ath_balance")
        legacy_peak = number(peak_row['value']) if peak_row else Decimal(0)
        if not legacy_peak.is_finite() or legacy_peak <= 0:
            raise ReconstructionBlocked("original_peak_missing")
        identity = sha256(account.encode()).hexdigest()[:24]
        prefix = f"ath_balance:reconstructed:{identity}:{cutover}:"
        prior = await conn.fetchrow(
            "SELECT MAX(value::numeric)::text AS value FROM btc_eth.system_state WHERE key LIKE $1 AND key <> $2",
            prefix + "%",prefix+"week")
        previous = await conn.fetchrow(
            "SELECT payload FROM trading.classic_account_risk_point WHERE account_id=$1 AND sample_time_ms<$2 "
            "ORDER BY sample_time_ms DESC LIMIT 1", account, risk['as_of_ms'])
        if previous:
            previous = json.loads(previous['payload']) if isinstance(previous['payload'],str) else dict(previous['payload'])
            if (previous.get('baseline') != risk.get('baseline') or previous.get('account_id') != account
                    or previous.get('financial_evidence_verified') is not True
                    or not previous['as_of_ms'] < risk['as_of_ms']):
                raise ReconstructionBlocked('historical_peak_source_invalid')
            past_peak = number(previous['high_water_adjusted_equity_usdt'])
        else:
            past_peak = number(receipt['classic_open_usdt'])
        current_adjusted = number(risk['observation']['margin_balance_usdt'])-number(risk['observation']['cumulative_net_transfer_usdt'])
        carried_peak = number(risk['high_water_adjusted_equity_usdt'])
        if carried_peak < max(past_peak,current_adjusted):
            raise ReconstructionBlocked('historical_peak_regression')
        if carried_peak > current_adjusted:
            past_peak = max(past_peak,carried_peak)
        risk['prior_high_water_adjusted_equity_usdt'] = str(past_peak)
        assets = account_info.get('assets')
        if not isinstance(assets,list) or not assets or any(
            r.get('asset') != 'USDT' and (number(r.get('walletBalance')) != 0 or number(r.get('unrealizedProfit')) != 0)
            for r in assets):
            raise ReconstructionBlocked('current_single_usdt_required')
        result = assess(receipt, risk, principal=initial_capital, legacy_peak=legacy_peak,
            prior_peak=prior["value"] if prior and prior.get("value") is not None else "0",
            now_ms=int(time.time()*1000), live_equity=account_info["totalMarginBalance"],
            live_wallet=account_info.get("totalWalletBalance"), live_unrealized=account_info.get("totalUnrealizedProfit"),
            available=account_info.get("availableBalance"),
            ratio=self.extraction_cfg.get("extract_ratio", .5),
            minimum=self.extraction_cfg.get("min_extract_usdt", 10))
        if preview:
            # Read-only deployment verification must never claim a week or move a peak.
            return {"action": "preview", "reason": result["reason"]}
        # Preserve every observed upper peak, including on skips; CAS-free monotone SQL.
        # A new reviewed receipt also inherits all prior peaks for this account/cutover.
        await conn.execute(
            "INSERT INTO btc_eth.system_state (key,value,updated_at) VALUES ($1,$2,NOW()) "
            "ON CONFLICT (key) DO UPDATE SET value=GREATEST(btc_eth.system_state.value::numeric,"
            "EXCLUDED.value::numeric)::text,updated_at=NOW()", prefix+receipt_sha[:32],
            str(max(result["current_high"],result["prior_peak"])))
        reason = result["reason"]
        week = datetime.now().strftime("%Y-W%W")
        week_row = await conn.fetchrow("SELECT value FROM btc_eth.system_state WHERE key=$1",prefix+'week')
        if reason == "eligible":
            if week_row and week_row['value'] == week:
                reason = "already_notified_this_week"
            else:
                await conn.execute("INSERT INTO btc_eth.system_state (key,value,updated_at) VALUES ($1,$2,NOW()) "
                    "ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value,updated_at=NOW()",prefix+'week',week)
        labels = {"eligible":"满足保守提取条件", "not_new_high":"未超过保留的历史高水位",
            "uncertainty_crosses_peak":"估值区间跨越高水位，暂不建议提取",
            "not_profitable":"扣除历史亏损后尚无可提利润", "below_min_extract":"建议金额低于最小提取额",
            "already_notified_this_week":"本周已提醒"}
        text = (
            f"【利润提取提醒】重建估值 · {labels[reason]}\n"
            f"计价口径：USDT 市值重建，非币安原生 PM 权益；原生可用余额未知。\n"
            f"切换资产估值：{result['initial_low']:.8f}～{result['initial_high']:.8f} USDT\n"
            f"衔接后估值：{result['current_low']:.8f}～{result['current_high']:.8f} USDT\n"
            f"保留原本金 {initial_capital:.2f}，原高水位 {legacy_peak:.8f} USDT 计量值；无比例缩减。\n"
            f"尚待弥补本金缺口 {result['capital_deficit']:.8f}，距高水位 {result['peak_deficit']:.8f} USDT\n"
            f"切换后净入金 {result['net_transfers']:.8f}，已实现净收益 {result['realized_net_income']:.8f} USDT\n"
            f"保守累计可计利润 {result['conservative_profit']:.8f} USDT；"
            f"建议提取 {result['suggestion'] if reason == 'eligible' else 0:.8f} USDT。\n"
            f"历史 PM 抵押折扣及 USD/USDT 口径差异保留为方法限制；风险锁与历史记录继续保留。\n"
            f"凭据 SHA256 {receipt_sha}；历史/当前风险原因：{','.join(result['risk_reasons']) or '无新增'}"
        )
        publication = dict(text=text,status="warn" if reason == "eligible" else "skip",
                           summary="重建估值 · " + labels[reason])
        return dict(action="notified" if reason == "eligible" else "skip", reason=reason,
            method=result["method"], receipt_sha256=receipt_sha, _publication=publication,
            profit=float(result["conservative_profit"]),
            extract_amount=float(result["suggestion"]) if reason == "eligible" else 0)

    def get_cron_trigger(self) -> CronTrigger:
        """返回每日 07:34 CST 的 cron trigger（早于 07:35 汇总）"""
        return CronTrigger(
            hour=7,
            minute=34,
            timezone="Asia/Shanghai",
        )

    # ──────────────────────────────────────
    # 数据库操作
    # ──────────────────────────────────────

    async def _ensure_system_state_table(self) -> None:
        """创建系统状态表（如果不存在）"""
        create_sql = f"""
        CREATE TABLE IF NOT EXISTS {_SYSTEM_STATE_TABLE} (
            key VARCHAR(100) PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT NOW()
        )
        """
        try:
            await self.db_manager.execute_ddl(create_sql)
        except Exception as e:
            logger.warning("创建系统状态表失败", error=str(e))

    async def _read_ath(self, key: str) -> Decimal:
        row = await self.db_manager.fetch_one(
            f"SELECT value FROM {_SYSTEM_STATE_TABLE} WHERE key = $1", key)
        return Decimal(row["value"]) if row and row.get("value") is not None else Decimal(0)

    async def _load_ath_balance(self) -> None:
        """从数据库加载 ATH 余额"""
        try:
            await self._ensure_system_state_table()
            self._ath_balance = await self._read_ath("ath_balance")
        except Exception as e:
            logger.warning("加载ATH余额失败", error=str(e))

    async def _save_ath_balance(self, new_ath: Decimal, key: str = "ath_balance") -> None:
        """保存 ATH 余额到数据库"""
        try:
            await self._ensure_system_state_table()
            await self.db_manager.execute(
                f"""INSERT INTO {_SYSTEM_STATE_TABLE} (key, value, updated_at)
                    VALUES ($1, $2, NOW())
                    ON CONFLICT (key) DO UPDATE SET
                        value = EXCLUDED.value,
                        updated_at = NOW()
                """,
                key,
                str(new_ath),
            )
        except Exception as e:
            logger.warning("保存ATH余额失败", error=str(e))

    # ──────────────────────────────────────
    # 通知
    # ──────────────────────────────────────

    async def _publish(self, text: str, status: str, summary: str) -> None:
        """写入 07:35 汇总 outbox；旧镜像缺少汇总模块时回退直发。"""
        if digest_outbox is None:
            if not await self._send_notification(text):
                logger.warning("利润提取回退直发失败")
            return
        try:
            digest_outbox.publish("profit", text, status=status, summary=summary)
        except (OSError, ValueError) as e:
            logger.warning("利润提取写入 outbox 失败", error=str(e))

    def _build_notification(
        self,
        total_equity: Decimal,
        initial_capital: Decimal,
        profit: Decimal,
        extract_amount: Decimal,
        extract_ratio: Decimal,
        old_ath: Decimal,
    ) -> str:
        """构造利润提取通知正文（直发与 outbox 共用）。"""
        return (
            f"💰 利润提取提醒\n"
            f"账户权益创新高！\n\n"
            f"当前权益：{float(total_equity):.2f} U\n"
            f"初始资金：{float(initial_capital):.2f} U\n"
            f"累计盈利：{float(profit):.2f} U\n"
            f"建议提取：{float(extract_amount):.2f} U（盈利的 {extract_ratio * 100:.0f}%）\n"
            f"上次最高：{float(old_ath):.2f} U → 当前：{float(total_equity):.2f} U"
        )

    async def _send_notification(self, message: str) -> bool:
        """发送利润提取通知"""
        try:
            return await self.notification_client.send(
                message=message,
                level="info",
                project="tuner",
            )
        except Exception as e:
            logger.error("发送利润提取通知失败", error=str(e))
            return False
