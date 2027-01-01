"""定时任务调度器"""

import asyncio
import zlib
from typing import List, Dict, Optional
from datetime import datetime, timedelta
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from shared.utils.logger import get_logger
from shared.core.config import normalize_collection_mode
from .collector import KlineCollector
from . import freshness, hourly_gap, targets
from .registry import registry
from .table_name_guard import read_non_negative_int

logger = get_logger(__name__)

# WebSocket 模式定期抽样校验：兜底周期（分钟）
# 与 settings.WS_SAMPLE_VALIDATE_MINUTES 默认值保持一致，集中管理避免魔法数字
_WS_SAMPLE_VALIDATE_MINUTES_DEFAULT = 5
# WebSocket 模式定期缺口对账周期默认值（分钟），与 settings.WS_RECONCILE_MINUTES 默认一致
_WS_RECONCILE_MINUTES_DEFAULT = 5


class TaskScheduler:
    """定时任务调度器"""

    def __init__(
        self,
        collector: KlineCollector,
        collection_mode: str = "rest",
        reconcile_pairs: Optional[List] = None,
    ):
        """
        初始化调度器

        Args:
            collector: K 线采集器
            collection_mode: 采集模式（websocket / rest）；websocket 模式下
                start() 只保留注册表刷新/校验与定期抽样校验，不触发 REST 高频回填
            reconcile_pairs: WebSocket 模式定期缺口对账的 (symbol, interval) 列表；
                None 时使用 collector.symbols × collector.intervals
        """
        self.collector = collector
        self.collection_mode = normalize_collection_mode(collection_mode)
        # reconcile_pairs=None 时每次对账前按固定标的 + 当前有效注册实时计算，
        # 避免把启动时刻快照写死导致注册失效标的一直失败。
        self.reconcile_pairs = list(reconcile_pairs) if reconcile_pairs is not None else None
        self.kline_stream = None
        self._target_resolver = None
        self.scheduler = AsyncIOScheduler()
        self.tasks = {}
        self._sampled_opens = {}

    def add_job(
        self,
        symbol: str,
        interval: str,
        cron_expression: Optional[str] = None,
        minutes: Optional[int] = None,  # 改为可选，自动根据周期计算
    ):
        """
        添加定时采集任务

        Args:
            symbol: 交易对
            interval: 时间间隔
            cron_expression: Cron 表达式（可选）
            minutes: 采集最近 N 分钟的数据（可选，默认根据周期自动计算）
        """
        # 根据时间间隔设置采集频率和采集窗口
        scheduled_second = 10 if cron_expression is None else 0
        if cron_expression is None:
            # 默认策略：在每个周期结束后 10 秒采集
            # ⚠️ 注意：minutes 必须 > 周期长度，否则 start_time 会落在目标蜡烛 open_time 之后，
            # 导致上一个已收盘的 K 线被遗漏。使用 2 倍周期长度确保可靠性。
            if interval == "1m":
                cron_expression = "* * * * *"  # 每分钟
                if minutes is None:
                    minutes = 2
            elif interval == "5m":
                cron_expression = "*/5 * * * *"  # 每 5 分钟
                if minutes is None:
                    minutes = 10
            elif interval == "15m":
                cron_expression = "*/15 * * * *"  # 每 15 分钟
                if minutes is None:
                    minutes = 30
            elif interval == "30m":
                cron_expression = "*/30 * * * *"  # 每 30 分钟
                if minutes is None:
                    minutes = 60
            elif interval == "1h":
                cron_expression = "0 * * * *"  # 每小时第 0 分钟（与策略运行时间对齐）
                if minutes is None:
                    minutes = 120  # 2小时，确保始终覆盖到已收盘的 1h K 线
            elif interval == "4h":
                cron_expression = "0 0,4,8,12,16,20 * * *"  # 每 4 小时（与策略运行时间对齐）
                if minutes is None:
                    minutes = 480  # 8小时（2个周期），确保始终覆盖到已收盘的 4h K 线
            elif interval == "1d":
                cron_expression = "0 0 * * *"  # 每天 0:00（与策略运行时间对齐）
                if minutes is None:
                    minutes = 2880  # 2天，确保始终覆盖到已收盘的日K线
            else:
                cron_expression = "*/15 * * * *"  # 默认 15 分钟
                if minutes is None:
                    minutes = 30
        else:
            # 如果提供了自定义 cron 表达式，使用默认 minutes
            if minutes is None:
                minutes = 5

        # 解析 cron 表达式
        parts = cron_expression.split()
        if len(parts) == 5:
            minute, hour, day, month, day_of_week = parts
            trigger = CronTrigger(
                # 给交易所留出发布收盘终值的时间，下一周期的重叠窗口再次核对。
                second=scheduled_second,
                minute=minute,
                hour=hour,
                day=day,
                month=month,
                day_of_week=day_of_week,
            )
        else:
            logger.warning(f"无效的 Cron 表达式：{cron_expression}，使用默认 15 分钟")
            trigger = CronTrigger(minute="*/15")

        # 创建任务函数（闭包内捕获 symbol / interval / minutes / self）
        async def collect_task():
            # 防御性自删：如果 scheduler ↔ registry 同步漏掉了，标的已过期/下架后
            # 本 job 仍会被 cron 触发 → 在 collect_recent 之前自检并自删，
            # 避免 stale job 持续抛「symbol 不在白名单」错误（PHAUSDT 事故）
            if not self._symbol_is_active(symbol):
                logger.warning(
                    f"定时任务 {symbol} {interval} 触发时标的已不在 active 列表，自删任务"
                )
                self.remove_task(f"{symbol}_{interval}")
                return
            try:
                logger.info(f"定时任务：采集 {symbol} {interval}")
                stored = await self.collector.collect_recent(
                    symbol, interval, minutes,
                    **({"repair_hour": True} if hourly_gap.eligible(symbol, interval, minutes) else {})
                )
                logger.info(f"定时任务完成：存储 {stored} 条数据")
            except Exception as e:
                logger.error(f"定时任务失败：{symbol} {interval} - {e}")

        # 添加任务
        task_id = f"{symbol}_{interval}"
        self.scheduler.add_job(
            collect_task,
            trigger=trigger,
            id=task_id,
            name=f"Collect {symbol} {interval}",
            replace_existing=True,
            misfire_grace_time=60,  # 允许任务延迟 60 秒执行
        )

        self.tasks[task_id] = {
            "symbol": symbol,
            "interval": interval,
            "cron": cron_expression,
            "minutes": minutes,
        }

        logger.info(f"添加定时任务：{task_id} - {cron_expression}")

    def _symbol_is_active(self, symbol: str) -> bool:
        """判断 symbol 是否仍应被采集：固定标的 or registry active。

        用于 collect_task 闭包的防御性自删，避免 registry.cleanup_expired /
        validate_registered_symbols 只删 registry 不删 scheduler 的漂移期间
        持续触发 store_klines 白名单校验失败。
        """
        from shared.core.config import settings as _settings

        upper = symbol.upper()
        fixed = {s.upper() for s in (_settings.fixed_symbols_list or [])}
        if upper in fixed:
            return True
        active = {
            cfg.symbol.upper() for cfg in registry.get_active_symbols()
        }
        return upper in active

    def add_jobs_from_config(
        self, config: Dict[str, Dict[str, Optional[str]]]
    ):
        """
        从配置批量添加任务

        Args:
            config: 配置字典
                {
                    "BTCUSDT": {
                        "15m": "*/15 * * * *",
                        "1h": "5 * * * *"
                    },
                    "ETHUSDT": {
                        "15m": "*/15 * * * *",
                        "4h": "5 0,4,8,12,16,20 * * *"
                    }
                }
        """
        for symbol, intervals in config.items():
            for interval, cron in intervals.items():
                self.add_job(symbol, interval, cron_expression=cron)

    def start(self):
        """启动调度器"""
        # 添加定时清理过期配置的任务（每小时执行一次）
        self.scheduler.add_job(
            self._cleanup_expired_symbols,
            trigger='cron',
            minute=0,  # 每小时整点执行
            id='cleanup_expired_symbols',
            name='Cleanup Expired Symbols',
        )
        logger.info("⏰ 已添加清理过期配置任务（每小时执行）")
        
        # 添加定期验证标的有效性的任务（每6小时执行一次）
        self.scheduler.add_job(
            self._validate_registered_symbols,
            trigger='cron',
            hour='0,6,12,18',  # 每天 0:00, 6:00, 12:00, 18:00
            id='validate_registered_symbols',
            name='Validate Registered Symbols',
        )
        logger.info("🔍 已添加定期验证标的有效性任务（每6小时执行）")
        
        # 从注册表加载所有活跃的标的，恢复采集任务（重启后恢复）
        self._load_from_registry()

        # P0-1：按配置周期性重载注册表内存缓存，消除与 DB 的漂移（0 = 禁用）
        refresh_seconds = self._registry_refresh_seconds()
        if refresh_seconds > 0:
            self.scheduler.add_job(
                self._refresh_registry_cache,
                trigger='interval',
                seconds=refresh_seconds,
                id='refresh_registry_cache',
                name='Refresh Registry Cache',
            )
            logger.info(f"🔄 已添加注册表缓存刷新任务（每 {refresh_seconds} 秒）")

        # WebSocket 模式：追加定期抽样校验任务（每品种×周期用 REST 取最近已收盘 K 线幂等修正）
        if self.collection_mode == "websocket":
            sample_minutes = self._sample_validate_minutes()
            if sample_minutes > 0:
                self.scheduler.add_job(
                    self._sample_validate_recent,
                    trigger='interval',
                    minutes=sample_minutes,
                    id='ws_sample_validate',
                    name='WS Sample Validate Recent Kline',
                )
                logger.info(f"🧪 已添加 WebSocket 抽样校验任务（每 {sample_minutes} 分钟）")

            # WebSocket 模式：定期按数据库最后可信 K 线对账补齐缺口（仅写库，不触发交易信号）
            reconcile_minutes = self._reconcile_minutes()
            if reconcile_minutes > 0:
                self.scheduler.add_job(
                    self._reconcile_gaps,
                    trigger='interval',
                    minutes=reconcile_minutes,
                    id='ws_gap_reconcile',
                    name='WS Gap Reconcile',
                )
                logger.info(f"🧩 已添加 WebSocket 缺口对账任务（每 {reconcile_minutes} 分钟）")

        self.scheduler.start()
        logger.info("✅ 定时任务调度器已启动")

        # 触发启动后的首次采集，避免重启后数据为空（策略查询时无数据）
        # WebSocket 模式不触发 REST 高频回填（由实时流 + 抽样校验 + 重连回填承担）
        if self.collection_mode != "websocket":
            self._trigger_initial_collection()
    
    def _trigger_initial_collection(self):
        """触发启动后的首次采集（异步执行，不阻塞启动流程）
        
        覆盖所有已注册的任务（包括固定标的和注册表标的），
        避免重启后数据为空（策略查询时无数据）。
        """
        if not self.tasks:
            return
        
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                loop.create_task(self._do_initial_collection(self.tasks))
                logger.info(f"已调度启动后首次采集：{len(self.tasks)} 个任务")
            else:
                logger.warning("事件循环未运行，跳过启动后首次采集")
        except RuntimeError as e:
            logger.warning(f"获取事件循环失败，跳过启动后首次采集：{e}")
    
    async def _do_initial_collection(self, tasks: dict):
        """执行启动后的首次采集，覆盖所有任务
        
        使用每个任务自身的 minutes 配置，确保各周期能获取足量历史数据：
        - 15m: 30分钟 → 约2根
        - 1h: 120分钟 → 约2根
        - 4h: 480分钟 → 约2根
        - 1d: 43200分钟(30天) → 约30根（网格策略需要至少30根日线计算ATR基线）
        """
        # 按 symbol 分组，避免重复采集
        symbol_intervals = {}
        for task_id, task_info in tasks.items():
            symbol = task_info["symbol"]
            interval = task_info["interval"]
            if symbol not in symbol_intervals:
                symbol_intervals[symbol] = set()
            symbol_intervals[symbol].add(interval)
        
        for symbol, intervals in symbol_intervals.items():
            for interval in intervals:
                try:
                    # 查找该任务的 minutes 配置，覆盖所有间隔
                    task_minutes = 1000  # 默认值
                    for task_id, task_info in tasks.items():
                        if task_info["symbol"] == symbol and task_info["interval"] == interval:
                            task_minutes = task_info.get("minutes", 1000)
                            break
                    # 日线周期使用更大窗口（30天），确保网格策略有足够日线数据计算ATR基线
                    if interval == '1d' and task_minutes < 43200:
                        task_minutes = 43200
                    stored = await self.collector.collect_recent(
                        symbol, interval, minutes=task_minutes
                    )
                    if stored > 0:
                        logger.info(f"启动后首次采集成功：{symbol} {interval}，存储{stored}条")
                except Exception as e:
                    logger.warning(f"启动后首次采集失败：{symbol} {interval} - {e}")
    
    def _load_from_registry(self):
        """从注册表加载所有活跃的标的，添加采集任务"""
        active_symbols = registry.get_active_symbols()
        count = 0
        for config in active_symbols:
            for interval in config.intervals:
                self.add_job(config.symbol, interval)
                count += 1
        logger.info(f"从注册表加载 {len(active_symbols)} 个活跃标的，添加 {count} 个采集任务")

    def _registry_refresh_seconds(self) -> int:
        """读取注册表缓存刷新间隔（秒）；缺失/非法（含 MagicMock）一律回退 0（禁用）"""
        from shared.core.config import settings as _settings

        return read_non_negative_int(
            getattr(_settings, "REGISTRY_CACHE_REFRESH_SECONDS", None), 0
        )

    def _sample_validate_minutes(self) -> int:
        """读取 WebSocket 模式定期抽样校验周期（分钟）；缺失/非法回退命名常量默认值"""
        from shared.core.config import settings as _settings

        return read_non_negative_int(
            getattr(_settings, "WS_SAMPLE_VALIDATE_MINUTES", None),
            _WS_SAMPLE_VALIDATE_MINUTES_DEFAULT,
        )

    def _reconcile_minutes(self) -> int:
        """读取 WebSocket 模式定期缺口对账周期（分钟）；缺失/非法回退命名常量默认值"""
        from shared.core.config import settings as _settings

        return read_non_negative_int(
            getattr(_settings, "WS_RECONCILE_MINUTES", None),
            _WS_RECONCILE_MINUTES_DEFAULT,
        )

    def resolve_targets(self):
        """解析当前精确 (symbol, interval) 目标集合及证据健康状态。

        返回 (pairs, healthy)；读取注册表失败时沿用最近可信动态目标集合
        （无缓存时仅固定业务标的）并返回 healthy=False 供对账/巡检告警。
        """
        if self._target_resolver is None:
            from shared.core.config import settings as _settings

            self._target_resolver = targets.TargetResolver(_settings)
        return self._target_resolver.resolve(registry)

    def current_reconcile_pairs(self):
        """当前应参与缺口对账的 (symbol, interval) 清单。"""
        if self.reconcile_pairs is not None:
            return list(self.reconcile_pairs)
        return self.resolve_targets()[0]

    def attach_stream(self, stream):
        """绑定 WebSocket 实时流，使注册变化可同步更新订阅集合。"""
        self.kline_stream = stream

    def sync_stream_subscription(self):
        """把当前精确目标集合同步到 WebSocket 订阅（与对账/回补同源）。"""
        if self.kline_stream is None:
            return
        pairs, healthy = self.resolve_targets()
        if not healthy:
            logger.warning("标的注册表读取异常，沿用最近可信订阅目标并标记本轮证据不足")
        subscribe_pairs = getattr(self.kline_stream, "subscribe_pairs", None)
        if callable(subscribe_pairs):
            subscribe_pairs(pairs)
            return
        symbols = list(dict.fromkeys(symbol for symbol, _ in pairs))
        intervals = list(dict.fromkeys(interval for _, interval in pairs))
        self.kline_stream.subscribe_set(symbols, intervals)

    def sync_targets(self):
        """对外暴露的目标同步入口（注册/取消/续期后调用）。"""
        self.sync_stream_subscription()

    async def _reconcile_gaps(self):
        """定期按数据库最后可信 K 线对账补齐缺口；仅写库，不触发任何交易信号。"""
        try:
            if self.reconcile_pairs is not None:
                pairs, healthy, detail = list(self.reconcile_pairs), True, None
            else:
                pairs, healthy = self.resolve_targets()
                detail = self._target_resolver.last_error if self._target_resolver else None
            await self.collector.reconcile_all(
                pairs, evidence_ok=healthy, evidence_detail=detail,
            )
        except Exception as e:
            logger.warning(f"WS 缺口对账任务失败：{e}")

    async def _sample_validate_recent(self):
        """WS 成功入库的终值每十根轮查一根。没有对应终值则保留 REST 兜底。"""
        pairs = self.current_reconcile_pairs()
        active = set(pairs)
        stored = getattr(self.collector, "ws_stored_opens", None)
        if not isinstance(stored, dict):
            stored = {}
        verified = getattr(self.collector, "verified_opens", None)
        if not isinstance(verified, dict):
            verified = {}
        for evidence in (stored, verified):
            for pair in set(evidence) - active:
                evidence.pop(pair, None)
        skipped = requested = 0
        self._sampled_opens = {
            pair: start for pair, start in self._sampled_opens.items() if pair in active
        }
        now_ms = int(datetime.now().timestamp() * 1000)
        for symbol, interval in pairs:
            try:
                step = freshness.interval_ms(interval)
                if not step:
                    raise ValueError(f"未知周期：{interval}")
                # 周线从 UTC 周一开始，Unix epoch 为周四。
                offset = 4 * 86_400_000 if interval == "1w" else 0
                start = freshness.expected_latest_open_ms(interval, now_ms - offset) + offset
                if self._sampled_opens.get((symbol, interval), -1) >= start:
                    continue
                pair = (symbol, interval)
                # A restart loses in-memory WS receipts. A completed integrity
                # scan of this exact close also qualifies, unlike a skipped table.
                if stored.get(pair) == start or verified.get(pair) == start:
                    # Spread audits across symbols and rotate deterministically across bars.
                    slot = zlib.crc32(symbol.encode()) % 10
                    if (start - offset) // step % 10 != slot:
                        skipped += 1
                        continue
                if self.kline_stream is not None:
                    from . import egress_budget
                    try:
                        # A check is never a debit or transport authorization.
                        # Gap repair has its own independent schedule.
                        await egress_budget._admission(1, priority=False, check_only=True)
                    except egress_budget.Deferred as exc:
                        logger.info(f"收盘抽查等待下轮，配额预检={type(exc).__name__}")
                        break
                requested += 1
                end = start + step - 1
                bars = await self.collector.collect_klines(
                    symbol, interval, start_time=start, end_time=end, limit=1,
                    strict_errors=True,
                )
                if len(bars) != 1 or bars[0].open_time != start or bars[0].close_time != end:
                    raise ValueError(f"缺少预期已收盘 K 线 {start}")
                await self.collector.store_klines(bars, fail_on_error=True)
                self._sampled_opens[symbol, interval] = start
            except Exception as e:
                logger.warning(f"WS 抽样校验失败：{symbol} {interval} - {e}")

        logger.info(f"收盘校验 已核验免查={skipped} REST请求={requested}")

    async def _refresh_registry_cache(self):
        """周期重载注册表内存缓存（refresh_active 内部已做异常兜底并保留旧缓存）"""
        await registry.refresh_active()
        # 同步 scheduler job：DB 直改导致 registry 缓存漂移时，刷新后也要清理 stale job
        await self._sync_jobs_to_registry()

    async def _cleanup_expired_symbols(self):
        """清理过期的标的配置，并同步移除对应的 scheduler job"""
        try:
            cleaned = await registry.cleanup_expired()
            if cleaned > 0:
                logger.info(f"🧹 清理了 {cleaned} 个过期的标的配置")
            # 同步 scheduler job：过期标的的采集任务必须一并移除，避免 stale job
            # 持续触发并在 store_klines 白名单校验时抛错（PHAUSDT 事故根因）
            await self._sync_jobs_to_registry()
        except Exception as e:
            logger.error(f"清理过期配置失败：{e}")

    async def _validate_registered_symbols(self):
        """验证所有注册的标的在币安上是否有效，并同步移除被下架标的的 scheduler job"""
        try:
            cleaned = await self.collector.validate_registered_symbols()
            if cleaned > 0:
                logger.info(f"🧹 定期验证完成，清理了 {cleaned} 个无效的标的")
            # 同步 scheduler job：被自动下架清理的标的，其采集任务必须一并移除
            await self._sync_jobs_to_registry()
        except Exception as e:
            logger.error(f"定期验证标的失败：{e}")

    async def _sync_jobs_to_registry(self) -> None:
        """将 scheduler 任务列表与 registry active 列表对齐。

        仅处理「注册标的」（symbol 不在 settings.fixed_symbols_list）：
        - scheduler 中有、registry 中无 active 记录 → 移除任务（标的已过期/下架/DB 直改）
        - 固定标的（BTCUSDT 等）始终保留，不受 registry 变化影响

        这是对 registry.cleanup_expired / validate_registered_symbols / refresh_active
        只动 registry 不动 scheduler 的补偿，避免 stale job 持续触发 store_klines 白名单
        校验失败（PHAUSDT 事故根因）。
        """
        from shared.core.config import settings as _settings

        fixed = {s.upper() for s in (_settings.fixed_symbols_list or [])}
        try:
            active_registry_symbols = {
                cfg.symbol.upper() for cfg in registry.get_active_symbols()
            }
        except Exception as e:
            # 读取失败时保留现有任务，不清空/不误删；证据不足由目标解析器与巡检告警。
            logger.warning(f"同步采集任务时读取注册表失败，保留现有任务：{type(e).__name__}: {e}")
            active_registry_symbols = None

        stale_ids = []
        if active_registry_symbols is not None:
            for task_id, task_info in list(self.tasks.items()):
                symbol = task_info["symbol"].upper()
                if symbol in fixed:
                    # 固定标的：跳过，不受 registry 影响
                    continue
                if symbol not in active_registry_symbols:
                    stale_ids.append(task_id)

        for task_id in stale_ids:
            logger.warning(
                f"🧹 移除 stale 采集任务（标的已不在 registry active 列表）：{task_id}"
            )
            self.remove_task(task_id)

        if stale_ids:
            logger.info(f"registry ↔ scheduler 同步完成：移除 {len(stale_ids)} 个 stale 任务")
        # 注册变化同时同步 WS 订阅集合（取消/过期标的停止订阅，新注册标的加入订阅）。
        self.sync_stream_subscription()

    def shutdown(self, wait: bool = True):
        """
        关闭调度器

        Args:
            wait: 是否等待任务完成
        """
        self.scheduler.shutdown(wait=wait)
        logger.info("🛑 定时任务调度器已关闭")

    def get_tasks(self) -> Dict:
        """获取所有任务"""
        return self.tasks.copy()

    def get_next_run_time(self, task_id: str) -> Optional[datetime]:
        """
        获取任务下次运行时间

        Args:
            task_id: 任务 ID

        Returns:
            下次运行时间
        """
        job = self.scheduler.get_job(task_id)
        if job:
            return job.next_run_time
        return None

    def pause_task(self, task_id: str):
        """暂停任务"""
        self.scheduler.pause_job(task_id)
        logger.info(f"暂停任务：{task_id}")

    def resume_task(self, task_id: str):
        """恢复任务"""
        self.scheduler.resume_job(task_id)
        logger.info(f"恢复任务：{task_id}")

    def remove_task(self, task_id: str):
        """移除任务"""
        self.scheduler.remove_job(task_id)
        if task_id in self.tasks:
            del self.tasks[task_id]
        logger.info(f"移除任务：{task_id}")
