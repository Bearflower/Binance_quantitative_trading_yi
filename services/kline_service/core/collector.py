"""K 线数据采集器"""

import asyncio
import time
from typing import List, Dict, Optional
from datetime import datetime, timedelta
import traceback

from shared.core.database import DatabaseManager
from shared.utils.logger import get_logger
from shared.utils.table_exists import table_exists
from . import freshness, hourly_gap
from .binance_client import BinanceClient
from .registry import registry
from .table_name_guard import build_kline_table_name, read_non_negative_int
from models.kline import KlineData

logger = get_logger(__name__)

# 空表首次回填的默认窗口（分钟）与单页条数/最大页数护栏
_EMPTY_TABLE_BACKFILL_MINUTES = 1000
_BACKFILL_PAGE_LIMIT = 500
_BACKFILL_MAX_PAGES = 2000
# 内部连续性扫描窗口默认值（小时，7 天）
_INTEGRITY_SCAN_HOURS_DEFAULT = 168


class KlineCollector:
    """K 线数据采集器"""

    def __init__(
        self,
        binance_client: BinanceClient,
        db: DatabaseManager,
        symbols: Optional[List[str]] = None,
        intervals: Optional[List[str]] = None,
        strict_errors: bool = False,
    ):
        """
        初始化采集器

        Args:
            binance_client: 币安 API 客户端
            db: 数据库连接
            symbols: 要采集的交易对列表
            intervals: 要采集的时间间隔列表
            strict_errors: 为 True 时采集、解析或写库异常直接向上抛出；默认 False
                           保持实时采集链路原有的容错行为
        """
        self.binance_client = binance_client
        self.db = db

        # 默认配置
        self.symbols = symbols or [
            "BTCUSDT",
            "ETHUSDT",
            "BNBUSDT",
        ]
        self.intervals = intervals or ["15m", "1h", "4h", "1d"]
        self.strict_errors = strict_errors

        self.ws_stored_opens = {}
        self.verified_opens = {}
        self.running = False
        self.stats = {
            "total_collected": 0,
            "total_stored": 0,
            "total_corrected": 0,
            "total_backfilled": 0,
            "total_errors": 0,
            "last_collect_time": None,
        }

    async def collect_klines(
        self,
        symbol: str,
        interval: str,
        start_time: Optional[int] = None,
        end_time: Optional[int] = None,
        limit: int = 500,
        *, history=None, strict_errors: Optional[bool] = None,
    ) -> List[KlineData]:
        """
        采集单个交易对的 K 线数据

        Args:
            symbol: 交易对
            interval: 时间间隔
            start_time: 开始时间（毫秒）
            end_time: 结束时间（毫秒）
            limit: 每次请求数量
            strict_errors: 单次调用覆盖 strict_errors 行为；None 使用实例默认值

        Returns:
            KlineData 列表
        """
        strict = self.strict_errors if strict_errors is None else strict_errors
        try:
            requested_at_ms = int(datetime.now().timestamp() * 1000)
            raw_data = await self.binance_client.get_klines(
                symbol=symbol,
                interval=interval,
                start_time=start_time,
                end_time=end_time,
                limit=limit,
            )

            # BinanceClient 用 None 表示请求/重试最终失败；空列表才是合法的
            # “该窗口没有数据”。严格补采不能把失败误报成成功空结果。
            if raw_data is None:
                if strict:
                    raise RuntimeError(
                        f"Binance API 获取 {symbol} {interval} K 线失败"
                    )
                logger.warning(f"未获取到 {symbol} {interval} 的 K 线数据")
                return []

            if not raw_data:
                logger.warning(f"未获取到 {symbol} {interval} 的 K 线数据")
                return []

            klines = []
            for data in raw_data:
                try:
                    if history is not None:
                        normal_start, target, candidates = history
                        if data[0] == target:
                            candidates.append(data)
                        if type(data[0]) is not int or data[0] < normal_start:
                            continue
                    kline = KlineData.from_binance_data(symbol, interval, data)
                    if kline.close_time < requested_at_ms:
                        klines.append(kline)
                except Exception as e:
                    logger.error(f"解析 K 线数据失败：{e}")
                    self.stats["total_errors"] += 1
                    if strict:
                        raise
                    continue

            logger.info(
                f"采集 {symbol} {interval} 完成，共 {len(klines)} 条数据"
            )
            self.stats["total_collected"] += len(klines)
            self.stats["last_collect_time"] = datetime.now()

            return klines

        except Exception as e:
            logger.error(f"采集 {symbol} {interval} 失败：{e}")
            self.stats["total_errors"] += 1
            if strict:
                raise
            return []

    async def store_klines(self, klines: List[KlineData], *, fail_on_error=False) -> int:
        """
        存储 K 线数据到数据库

        Args:
            klines: KlineData 列表

        Returns:
            实际新增条数，已有行的修正单独计数
        """
        if not klines:
            return 0

        try:
            # 按 symbol 和 interval 分组
            grouped = {}
            for kline in klines:
                key = (kline.symbol, kline.interval)
                if key not in grouped:
                    grouped[key] = []
                grouped[key].append(kline.to_dict())

            # 批量插入
            total_stored = 0
            for (symbol, interval), data_list in grouped.items():
                # 表名统一走 guard（R01 单词点），禁止内联拼接；registry 参与白名单层校验
                table_name = build_kline_table_name(symbol, interval, registry=registry)
                stored = await self._batch_insert(table_name, data_list)
                total_stored += stored

            self.stats["total_stored"] += total_stored
            logger.info(f"存储 {total_stored} 条 K 线数据到数据库")

            return total_stored

        except Exception as e:
            from .table_name_guard import TableNameValidationError
            if isinstance(e, TableNameValidationError):
                # 白名单校验失败：通常是 registry 刷新移除标的后，stale job 还在触发。
                # scheduler.collect_task 已有 _symbol_is_active 自删（下次触发会清理），
                # 此处降级为 WARNING 避免刷屏；单次失败不影响数据完整性。
                logger.warning(
                    f"存储 K 线数据跳过：{e}（标的可能已过期或下架，下次触发将自删）"
                )
            else:
                logger.error(f"存储 K 线数据失败：{e}")
                self.stats["total_errors"] += 1
            if self.strict_errors or fail_on_error:
                raise
            return 0

    async def store_kline_stream(self, kline: KlineData) -> int:
        """入库一条 WebSocket 收盘 K 线；复用 _batch_insert 的终值修正语义（ON CONFLICT 更新）。

        与 store_klines 共用同一批量插入路径，单条走分组批量逻辑，
        已收盘 K 线到达时以最终值幂等修正既有行。
        入库前校验时间边界与 OHLC/成交量合法性，非法数据直接丢弃不入库。

        Args:
            kline: WebSocket 解析出的已收盘 K 线

        Returns:
            实际新增条数（终值修正计入 total_corrected，不计入返回值）
        """
        error = freshness.validate_kline(kline)
        if error:
            logger.warning(
                f"丢弃无效 WebSocket K 线：symbol={getattr(kline, 'symbol', None)} "
                f"interval={getattr(kline, 'interval', None)} "
                f"open_time={getattr(kline, 'open_time', None)} 原因={error}"
            )
            self.stats["total_errors"] += 1
            return 0
        # Only a validated, committed WS close may replace a REST sample.
        # A successful upsert of an existing row also returns zero.
        try:
            added = await self.store_klines([kline], fail_on_error=True)
        except Exception:
            if self.strict_errors:
                raise
            return 0
        pair = (kline.symbol, kline.interval)
        self.ws_stored_opens[pair] = max(kline.open_time, self.ws_stored_opens.get(pair, -1))
        return added

    async def latest_kline_row(self, symbol: str, interval: str) -> Optional[Dict]:
        """读取该表最新一行（UTC naive datetime 原样返回）；表不存在或无数据返回 None。"""
        table_name = build_kline_table_name(symbol, interval, registry=registry)
        async with self.db.get_connection() as conn:
            if not await table_exists(conn, table_name):
                return None
            rows = await conn.fetch_all(
                f"SELECT open_time, close_time, open_price, high_price, low_price, close_price, "
                f"volume, quote_volume, trade_count, taker_buy_volume, taker_buy_quote_volume "
                f"FROM {table_name} ORDER BY open_time DESC LIMIT 1",
                {},
            )
            return dict(rows[0]) if rows else None

    @staticmethod
    def _ms_to_db_datetime(ms: int) -> datetime:
        """K 线表时间口径：naive UTC（与写入端 UTC 容器一致，不依赖进程时区）。"""
        return datetime.utcfromtimestamp(ms / 1000)

    async def _verify_gap_rows(
        self, symbol: str, interval: str, gap_start: int, expected_open: int, step: int
    ) -> int:
        """逐行核验回补区间在库内连续、无重复、时间边界与 OHLC 有效；返回行数。"""
        table_name = build_kline_table_name(symbol, interval, registry=registry)
        async with self.db.get_connection() as conn:
            rows = await conn.fetch_all(
                f"SELECT open_time, close_time, open_price, high_price, low_price, close_price, "
                f"volume, quote_volume, trade_count, taker_buy_volume, taker_buy_quote_volume "
                f"FROM {table_name} WHERE open_time >= :lo AND open_time <= :hi ORDER BY open_time",
                {
                    "lo": self._ms_to_db_datetime(gap_start),
                    "hi": self._ms_to_db_datetime(expected_open),
                },
            )
        expected_count = (expected_open - gap_start) // step + 1
        if len(rows) != expected_count:
            raise RuntimeError(
                f"回补后连续性核验失败：期望 {expected_count} 行，实际 {len(rows)} 行"
            )
        previous_open = None
        for raw in rows:
            row = dict(raw)
            error = freshness.validate_row(row, interval)
            if error:
                raise RuntimeError(f"回补后库内 K 线无效（{error}）：{row.get('open_time')}")
            open_ms = freshness.utc_ms_from_db(row.get("open_time"))
            if open_ms is None:
                raise RuntimeError("回补后库内 K 线开盘时间无法解析")
            if previous_open is not None and open_ms != previous_open + step:
                raise RuntimeError(
                    f"回补后库内 K 线不连续：{previous_open} -> {open_ms}"
                )
            previous_open = open_ms
        if previous_open is not None and previous_open != expected_open:
            raise RuntimeError(
                f"回补后最新一根不符：期望 {expected_open}，实际 {previous_open}"
            )
        return len(rows)

    async def _missing_open_ms(
        self, symbol: str, interval: str, start_ms: int, end_ms: int, step: int
    ) -> List[int]:
        """返回 [start_ms, end_ms] 网格上库内缺失的开盘时间（毫秒，升序）。"""
        table_name = build_kline_table_name(symbol, interval, registry=registry)
        step_secs = max(1, int(step) // 1000)
        async with self.db.get_connection() as conn:
            if not await table_exists(conn, table_name):
                return []
            rows = await conn.fetch_all(
                f"SELECT extract(epoch from (g AT TIME ZONE 'UTC')) * 1000 AS ms "
                f"FROM generate_series(CAST(:lo AS timestamp), CAST(:hi AS timestamp), "
                f"interval '{step_secs} seconds') g "
                f"WHERE NOT EXISTS (SELECT 1 FROM {table_name} t WHERE t.open_time = g) "
                f"ORDER BY g",
                {
                    "lo": self._ms_to_db_datetime(start_ms),
                    "hi": self._ms_to_db_datetime(end_ms),
                },
            )
        result = []
        for row in rows:
            data = dict(row)
            value = data.get("ms")
            if value is None:
                continue
            result.append(int(round(float(value))))
        return result

    async def _verify_window_rows(
        self, symbol: str, interval: str, start_ms: int, end_ms: int
    ) -> int:
        """逐行核验扫描窗口内全部 K 线的时间边界与 OHLC/成交量合法性（06 修复）。

        无时间缺口时仍可能存在内部异常行（high 非法、负成交量、close_time 错误、
        非有限值等），不得直接 verified=True。复用 freshness.validate_row 逐行核验，
        异常行不得参与指标计算/latest 返回；任一异常即显式失败并记录含
        symbol/interval/行字段原因的日志。

        同时做行数校验（06 无缺口场景完整行数校验）：当 `_missing_open_ms` 返回空、
        第二次完整读取却为空/少行时，不再出现 gap_bars=0/verified=True 的幻觉放行。
        周期未知（interval_ms 返回 None）即 ValueError；窗口 [start_ms, end_ms] 按
        step 网格应有的行数与实际行数不符即 RuntimeError。

        Returns:
            核验通过的行数
        """
        step = freshness.interval_ms(interval)
        if step is None:
            raise ValueError(f"不支持的新鲜度/回补周期：{interval}")
        expected_count = (end_ms - start_ms) // step + 1
        table_name = build_kline_table_name(symbol, interval, registry=registry)
        async with self.db.get_connection() as conn:
            rows = await conn.fetch_all(
                f"SELECT open_time, close_time, open_price, high_price, low_price, close_price, "
                f"volume, quote_volume, trade_count, taker_buy_volume, taker_buy_quote_volume "
                f"FROM {table_name} WHERE open_time >= :lo AND open_time <= :hi ORDER BY open_time",
                {
                    "lo": self._ms_to_db_datetime(start_ms),
                    "hi": self._ms_to_db_datetime(end_ms),
                },
            )
        if len(rows) != expected_count:
            raise RuntimeError(
                f"扫描窗口行数不符：期望 {expected_count}，实际 {len(rows)}"
            )
        invalid_reason = None
        invalid_open = None
        for raw in rows:
            row = dict(raw)
            error = freshness.validate_row(row, interval)
            if error:
                invalid_reason = error
                invalid_open = row.get("open_time")
                logger.error(
                    f"扫描窗口发现无效 K 线行：symbol={symbol} interval={interval} "
                    f"open_time={invalid_open} 原因={error}（该行不得参与指标计算/latest 返回）"
                )
                break
        if invalid_reason:
            raise RuntimeError(
                f"扫描窗口存在无效 K 线行（{invalid_reason}）：symbol={symbol} "
                f"interval={interval} open_time={invalid_open}"
            )
        return len(rows)

    async def backfill_gap(
        self,
        symbol: str,
        interval: str,
        *,
        now_ms: Optional[int] = None,
        max_pages: Optional[int] = None,
        bootstrap_empty: bool = False,
    ) -> Dict:
        """扫描最近完整性窗口内的内部缺口并分页回补，随后复核整个扫描窗口。

        不仅补齐最后一根之后的数据，还按固定网格扫描窗口内所有缺失区间
        （覆盖内部历史缺口），逐段回补并复核缺失数、总行数与 OHLC 有效性。
        仅写库，不触发任何交易信号或回调，避免历史行情重放产生交易信号。
        bootstrap_empty=False 时，表不存在或表为空会跳过（避免为未采集周期建噪）。

        Returns:
            dict：gap_bars / missing_runs / pages / fetched / inserted / verified 等
        """
        from shared.core.config import settings as _settings

        step = freshness.interval_ms(interval)
        if step is None:
            raise ValueError(f"不支持的新鲜度/回补周期：{interval}")
        now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
        expected_open = freshness.expected_latest_open_ms(interval, now_ms)

        latest = await self.latest_kline_row(symbol, interval)
        if latest is not None:
            error = freshness.validate_row(latest, interval)
            if error:
                raise RuntimeError(
                    f"最后一根 K 线不可信（{error}）：{latest.get('open_time')}，拒绝以错误基准回补"
                )
            if freshness.utc_ms_from_db(latest.get("open_time")) is None:
                raise RuntimeError("最后一根 K 线开盘时间无法解析")
            scan_hours = read_non_negative_int(
                getattr(_settings, "KLINE_INTEGRITY_SCAN_HOURS", None),
                _INTEGRITY_SCAN_HOURS_DEFAULT,
            ) or _INTEGRITY_SCAN_HOURS_DEFAULT
            window_start = expected_open - ((scan_hours * 3600_000) // step) * step
        else:
            if not bootstrap_empty:
                return {
                    "gap_bars": 0,
                    "missing_runs": 0,
                    "pages": 0,
                    "fetched": 0,
                    "inserted": 0,
                    "verified": True,
                    "skipped": "empty_or_missing_table",
                    "gap_start": expected_open,
                    "gap_end": expected_open,
                }
            minutes = read_non_negative_int(
                getattr(_settings, "MIN_INITIAL_COLLECT_MINUTES", None),
                _EMPTY_TABLE_BACKFILL_MINUTES,
            ) or _EMPTY_TABLE_BACKFILL_MINUTES
            if interval == "1d":
                minutes = max(minutes, 43200)
            bars = max(1, minutes * 60_000 // step)
            window_start = expected_open - (bars - 1) * step

        missing = await self._missing_open_ms(
            symbol, interval, window_start, expected_open, step
        )
        if not missing:
            # 06 修复：无时间缺口 ≠ 无异常行。窗口内仍可能存在
            # high 非法、负成交量、close_time 错误等内部异常行，
            # 必须复用 freshness 校验逐行核验，不得直接 verified=True。
            await self._verify_window_rows(symbol, interval, window_start, expected_open)
            return {
                "gap_bars": 0,
                "missing_runs": 0,
                "pages": 0,
                "fetched": 0,
                "inserted": 0,
                "verified": True,
                "gap_start": window_start,
                "gap_end": expected_open,
            }

        runs: List[tuple] = []
        run_start = previous = missing[0]
        for ms in missing[1:]:
            if ms == previous + step:
                previous = ms
                continue
            runs.append((run_start, previous))
            run_start = previous = ms
        runs.append((run_start, previous))

        page_limit = read_non_negative_int(
            getattr(_settings, "KLINE_BACKFILL_MAX_PAGES", None), _BACKFILL_MAX_PAGES
        ) or _BACKFILL_MAX_PAGES
        if max_pages is not None:
            page_limit = max(1, int(max_pages))

        pages = 0
        fetched = 0
        inserted = 0
        seen: Dict[int, tuple] = {}
        for run_begin, run_end in runs:
            cursor = run_begin
            run_end_ms = run_end + step - 1
            while cursor <= run_end:
                if pages >= page_limit:
                    raise RuntimeError(
                        f"分页回补超过最大页数 {page_limit}，仍未补齐到 {run_end}"
                    )
                page = await self.collect_klines(
                    symbol,
                    interval,
                    start_time=cursor,
                    end_time=run_end_ms,
                    limit=_BACKFILL_PAGE_LIMIT,
                    strict_errors=True,
                )
                pages += 1
                if not page:
                    raise RuntimeError(
                        f"回补区间无数据：{symbol} {interval} {cursor}..{run_end}"
                    )
                page.sort(key=lambda item: item.open_time)
                normalized: List[KlineData] = []
                for kline in page:
                    if kline.symbol != symbol or kline.interval != interval:
                        raise RuntimeError(
                            f"回补返回交易对/周期不符：{kline.symbol}/{kline.interval}"
                        )
                    if kline.open_time < cursor or kline.open_time > run_end:
                        raise RuntimeError(
                            f"回补返回越界 K 线：{kline.open_time}（区间 {cursor}..{run_end}）"
                        )
                    error = freshness.validate_kline(kline)
                    if error:
                        raise RuntimeError(
                            f"回补 K 线无效（{error}）：{kline.open_time}"
                        )
                    signature = (
                        kline.close_time, str(kline.open_price), str(kline.high_price),
                        str(kline.low_price), str(kline.close_price), str(kline.volume),
                        str(kline.quote_volume), kline.trade_count,
                    )
                    if kline.open_time in seen:
                        if seen[kline.open_time] != signature:
                            raise RuntimeError(
                                f"回补返回重复且内容不一致的 K 线：{kline.open_time}"
                            )
                        continue
                    seen[kline.open_time] = signature
                    normalized.append(kline)
                if not normalized:
                    raise RuntimeError(f"回补分页无新增数据：{symbol} {interval} {cursor}")
                expected_cursor = cursor
                for kline in normalized:
                    if kline.open_time != expected_cursor:
                        raise RuntimeError(
                            f"回补 K 线不连续：期望 {expected_cursor}，实际 {kline.open_time}"
                        )
                    expected_cursor += step
                fetched += len(normalized)
                stored = await self.store_klines(normalized, fail_on_error=True)
                inserted += stored
                self.stats["total_backfilled"] = (
                    self.stats.get("total_backfilled", 0) + stored
                )
                cursor = normalized[-1].open_time + step

        still_missing = await self._missing_open_ms(
            symbol, interval, window_start, expected_open, step
        )
        if still_missing:
            raise RuntimeError(
                f"回补后扫描窗口仍有缺失：{len(still_missing)} 根，"
                f"首个={still_missing[0]}"
            )
        # 06：回补后逐行核验窗口全行合法性（含内部异常行）并核对完整行数，
        # 行数校验由 _verify_window_rows 单一来源负责，此处不再重复判定。
        total_rows = await self._verify_window_rows(
            symbol, interval, window_start, expected_open
        )
        logger.info(
            f"历史缺口回补完成（仅写库，不触发交易信号）：{symbol} {interval} "
            f"缺口 {len(missing)} 根 / {len(runs)} 段，分页 {pages}，新增 {inserted}，"
            f"扫描窗口核验 {total_rows} 行通过"
        )
        return {
            "gap_bars": len(missing),
            "missing_runs": len(runs),
            "pages": pages,
            "fetched": fetched,
            "inserted": inserted,
            "verified": True,
            "gap_start": window_start,
            "gap_end": expected_open,
        }

    async def reconcile_all(
        self,
        pairs: Optional[List] = None,
        *,
        evidence_ok: bool = True,
        evidence_detail: Optional[str] = None,
    ) -> Dict:
        """对给定 (symbol, interval) 集合逐一执行缺口对账与回补（不触发交易信号）。

        evidence_ok=False 表示目标集合解析证据不足（如注册表读取失败），
        本轮结果仍需写入统计供健康接口与巡检识别并告警，不得当作正常零失败。
        """
        from shared.core.config import settings as _settings
        from . import targets as target_rules

        targets = list(pairs) if pairs is not None else [
            (symbol, interval)
            for symbol in self.symbols
            for interval in self.intervals
        ]
        summary = {
            "checked": 0,
            "backfilled": 0,
            "filled_bars": 0,
            "failed": 0,
            "failed_core": 0,
            "failed_dynamic": 0,
            "core_checked": 0,
            "dynamic_checked": 0,
            "failures": [],
            "core_failures": [],
            "dynamic_failures": [],
            "evidence_ok": bool(evidence_ok),
            "evidence_detail": evidence_detail if not evidence_ok else None,
        }
        if not evidence_ok:
            logger.warning(
                f"K 线对账目标证据不足（将告警）：{evidence_detail or '注册表读取异常'}"
            )
        for symbol, interval in targets:
            summary["checked"] += 1
            is_core = target_rules.is_fixed(symbol, _settings)
            if is_core:
                summary["core_checked"] += 1
            else:
                summary["dynamic_checked"] += 1
            try:
                self.verified_opens.pop((symbol, interval), None)
                result = await self.backfill_gap(symbol, interval)
                if (result.get("verified") is True and not result.get("skipped")
                        and type(result.get("gap_end")) is int):
                    self.verified_opens[symbol, interval] = result["gap_end"]
                if result.get("gap_bars", 0) > 0:
                    summary["backfilled"] += 1
                    summary["filled_bars"] += int(result.get("inserted", 0))
            except Exception as exc:  # noqa: BLE001 - 单个标的失败不阻断其他标的对账
                summary["failed"] += 1
                detail = f"{symbol} {interval}: {type(exc).__name__}: {exc}"
                summary["failures"].append(detail)
                if is_core:
                    summary["failed_core"] += 1
                    summary["core_failures"].append(detail)
                else:
                    summary["failed_dynamic"] += 1
                    summary["dynamic_failures"].append(detail)
                logger.warning(f"K 线缺口对账失败：{detail}")
            # 平滑 REST 突发，保护共享 egress 预算与交易所权重
            await asyncio.sleep(0.05)
        if summary["failures"]:
            logger.warning(
                f"K 线缺口对账存在失败：{summary['failed']}/{summary['checked']}，"
                f"核心失败 {summary['failed_core']} 组、动态失败 {summary['failed_dynamic']} 组，"
                f"示例：{summary['failures'][:3]}"
            )
        else:
            logger.info(
                f"K 线缺口对账完成：检查 {summary['checked']} 组"
                f"（核心 {summary['core_checked']}、动态 {summary['dynamic_checked']}），"
                f"回补 {summary['backfilled']} 组，共新增 {summary['filled_bars']} 根"
            )
        self.stats["last_reconcile"] = {
            **summary,
            "failures": summary["failures"][:5],
            "core_failures": summary["core_failures"][:3],
            "dynamic_failures": summary["dynamic_failures"][:3],
            "finished_at_ms": int(time.time() * 1000),
        }
        return summary

    async def _batch_insert(
        self, table_name: str, data_list: List[Dict]
    ) -> int:
        """
        批量插入数据

        Args:
            table_name: 表名
            data_list: 数据列表

        Returns:
            实际新增条数，终值修正计入 total_corrected
        """
        try:
            async with self.db.get_connection() as conn:
                # 建表（幂等，如果失败继续尝试插入）
                try:
                    await self._create_table_if_not_exists(
                        conn, table_name, data_list[0] if data_list else {}
                    )
                except Exception as create_err:
                    logger.warning(f"建表检查异常（{create_err}），继续尝试插入")

                # 逐条插入，用 RETURNING 精确统计真实新增行数
                inserted = 0
                for data in data_list:
                    query = f"""
                        INSERT INTO {table_name} AS existing (
                            open_time, open_price, high_price, low_price, close_price,
                            volume, close_time, quote_volume, trade_count,
                            taker_buy_volume, taker_buy_quote_volume
                        ) VALUES (
                            :open_time, :open_price, :high_price, :low_price, :close_price,
                            :volume, :close_time, :quote_volume, :trade_count,
                            :taker_buy_volume, :taker_buy_quote_volume
                        )
                        ON CONFLICT (open_time) DO UPDATE SET
                            open_price = EXCLUDED.open_price,
                            high_price = EXCLUDED.high_price,
                            low_price = EXCLUDED.low_price,
                            close_price = EXCLUDED.close_price,
                            volume = EXCLUDED.volume,
                            quote_volume = EXCLUDED.quote_volume,
                            trade_count = EXCLUDED.trade_count,
                            taker_buy_volume = EXCLUDED.taker_buy_volume,
                            taker_buy_quote_volume = EXCLUDED.taker_buy_quote_volume
                        WHERE existing.close_time = EXCLUDED.close_time
                          AND EXCLUDED.trade_count >= existing.trade_count
                          AND EXCLUDED.volume >= existing.volume
                          AND (EXCLUDED.trade_count > existing.trade_count
                               OR EXCLUDED.volume > existing.volume)
                        RETURNING (xmax = 0) AS inserted
                    """
                    values = {
                        'open_time': data['open_time'],
                        'open_price': data['open_price'],
                        'high_price': data['high_price'],
                        'low_price': data['low_price'],
                        'close_price': data['close_price'],
                        'volume': data['volume'],
                        'close_time': data['close_time'],
                        'quote_volume': data['quote_volume'],
                        'trade_count': data['trade_count'],
                        'taker_buy_volume': data['taker_buy_volume'],
                        'taker_buy_quote_volume': data['taker_buy_quote_volume']
                    }
                    rows = await conn.fetch_all(query, values)
                    if rows:
                        if rows[0]["inserted"]:
                            inserted += 1
                        else:
                            self.stats["total_corrected"] += 1
                
                logger.info(f"成功插入 {inserted} 条数据到 {table_name}")
                return inserted

        except Exception as e:
            logger.error(f"批量插入 {table_name} 失败：{e}")
            raise

    async def _create_table_if_not_exists(
        self, conn, table_name: str, sample_data: Dict
    ):
        """检查表是否存在，不存在则创建（存在性判断复用唯一助手，尊重 search_path）"""
        exists = await table_exists(conn, table_name)

        if not exists:
            logger.info(f"创建表：{table_name}")
            create_query = f"""
                CREATE TABLE IF NOT EXISTS {table_name} (
                    id SERIAL PRIMARY KEY,
                    open_time TIMESTAMP NOT NULL UNIQUE,
                    open_price DECIMAL(20, 8) NOT NULL,
                    high_price DECIMAL(20, 8) NOT NULL,
                    low_price DECIMAL(20, 8) NOT NULL,
                    close_price DECIMAL(20, 8) NOT NULL,
                    volume DECIMAL(30, 8) NOT NULL,
                    close_time TIMESTAMP NOT NULL,
                    quote_volume DECIMAL(30, 8) NOT NULL,
                    trade_count INTEGER NOT NULL,
                    taker_buy_volume DECIMAL(30, 8) NOT NULL,
                    taker_buy_quote_volume DECIMAL(30, 8) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """
            await conn.execute(create_query)

            # 创建索引（使用 IF NOT EXISTS 避免竞态条件）
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table_name}_open_time ON {table_name} (open_time)"
            )
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table_name}_close_time ON {table_name} (close_time)"
            )

    async def collect_all(self) -> int:
        """
        采集所有配置的币种和周期

        Returns:
            采集的数据条数
        """
        total = 0

        for symbol in self.symbols:
            for interval in self.intervals:
                klines = await self.collect_klines(symbol, interval)
                if klines:
                    stored = await self.store_klines(klines)
                    total += stored

        logger.info(f"批量采集完成，共存储 {total} 条数据")
        return total

    async def ensure_table(self, symbol: str, interval: str) -> bool:
        """
        确保 K 线表存在（如果不存在则创建空表）
        
        Args:
            symbol: 交易对
            interval: 时间间隔
            
        Returns:
            是否创建成功（或已存在）
        """
        try:
            # 表名统一走 guard（R01 单词点），禁止内联拼接；registry 参与白名单层校验。
            # 注意：本行若抛异常，table_name 将未绑定 → 下方 except 日志改用原始 symbol/interval。
            table_name = build_kline_table_name(symbol, interval, registry=registry)
            async with self.db.get_connection() as conn:
                if not await table_exists(conn, table_name):
                    logger.info(f"预创建 K 线表：{table_name}")
                    await self._create_table_if_not_exists(conn, table_name, {})
                    logger.info(f"K 线表创建成功：{table_name}")
                return True
        except Exception as e:
            logger.error(f"确保 K 线表存在失败：symbol={symbol} interval={interval} - {e}")
            return False

    async def collect_recent(
        self, symbol: str, interval: str, minutes: int = 5, *, repair_hour: bool = False
    ) -> int:
        """
        采集最近 N 分钟的 K 线数据（采集已收盘的 K 线）
        
        逻辑：采集上一个完整周期的 K 线数据
        例如：
        - 15m 周期：在 03:15 时，采集 02:45-03:00 的 K 线
        - 1h 周期：在 03:05 时，采集 02:00-03:00 的 K 线

        Args:
            symbol: 交易对
            interval: 时间间隔
            minutes: 采集最近多少分钟（通常设置为周期长度）

        Returns:
            存储的数据条数
        """
        # 计算采集时间范围
        # 结束时间：当前时间往前推 1 分钟（确保 K 线已收盘）
        # 开始时间：结束时间往前推 minutes 分钟
        now = datetime.now()
        end_time = int((now - timedelta(minutes=1)).timestamp() * 1000)
        start_time = int((now - timedelta(minutes=minutes + 1)).timestamp() * 1000)

        current_time = int(now.timestamp() * 1000)
        target = None
        candidates = []
        if repair_hour and hourly_gap.eligible(symbol, interval, minutes):
            try:
                target = await asyncio.wait_for(
                    hourly_gap.find_gap(self.db, symbol, current_time, start_time), timeout=0.5)
            except Exception as exc:
                logger.warning(f"{symbol} 小时缺口检查失败，继续采集最新行情 {type(exc).__name__}")

        extra = {"history": (start_time, target, candidates)} if target is not None else {}
        klines = await self.collect_klines(
            symbol, interval, start_time=target or start_time, end_time=end_time, **extra
        )
        if klines:
            filtered_klines = [k for k in klines if k.close_time < current_time]
            if filtered_klines:
                if target is None:
                    stored = await self.store_klines(filtered_klines)
                else:
                    # 最新窗口写失败必须让定时任务失败，零新增（已存在）才可继续。
                    stored = await self.store_klines(filtered_klines, fail_on_error=True)
                    hour = hourly_gap.HOUR
                    latest = current_time // hour * hour - hour
                    if not any(k.open_time == latest and k.close_time == latest+hour-1
                               for k in filtered_klines):
                        raise ValueError("缺少最新已闭合行情")
                    try:
                        added = await asyncio.wait_for(
                            hourly_gap.insert_missing(self.db, symbol, target, candidates), timeout=2)
                        stored += added
                        self.stats["total_stored"] += added
                    except Exception as exc:
                        logger.error(f"{symbol} 小时补点未完成 {target} {type(exc).__name__}")
                logger.info(f"采集 {symbol} {interval}：获取{len(klines)}条，过滤后{len(filtered_klines)}条，存储{stored}条")
                return stored

        if target is not None:
            raise RuntimeError("缺口检查时未取得当前窗口行情")
        return 0

    async def validate_registered_symbols(self) -> int:
        """
        验证所有注册的标的在币安上是否有效，自动移除无效标的
        
        Returns:
            移除的无效标的数量
        """
        cleaned = 0
        try:
            # 获取币安所有有效交易对
            valid_symbols = await self.binance_client.get_all_symbols()
            if not valid_symbols:
                logger.warning("获取币安有效交易对列表失败，跳过验证")
                return 0

            valid_set = set(valid_symbols)
            active_symbols = registry.get_active_symbols()

            for config in active_symbols:
                if config.symbol not in valid_set:
                    logger.warning(
                        f"标的 {config.symbol} 在币安期货上不存在或已下架，自动取消注册"
                    )
                    await registry.unregister(config.symbol)
                    cleaned += 1

            if cleaned > 0:
                logger.info(f"🧹 自动清理了 {cleaned} 个无效的标的（已在币安下架）")
            return cleaned

        except Exception as e:
            logger.error(f"验证注册标的失败：{e}")
            return 0

    def get_stats(self) -> Dict:
        """获取采集统计信息"""
        return self.stats.copy()
