"""K 线数据服务 API 路由"""

import time
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import JSONResponse
from typing import Optional
from datetime import datetime, timezone

from shared.utils.logger import get_logger
from shared.core.config import normalize_collection_mode, settings
from shared.core.database import Database
from shared.utils.table_exists import table_exists
from core.binance_client import BinanceClient
from core.collector import KlineCollector
from core import freshness
from core.indicator import TechnicalIndicatorCalculator
from core.registry import registry
from core.table_name_guard import (
    SymbolNotCollectedError,
    TableNameFormatError,
    TableNameValidationError,
    TableUnavailableError,
    build_kline_table_name,
    build_readable_table_name,
    build_table_name_by_format,
    read_non_negative_int,
)
from models.kline import KlineData

logger = get_logger(__name__)
router = APIRouter()

# 全局对象（由 main.py 初始化）
db: Optional[Database] = None
binance_client: Optional[BinanceClient] = None
collector: Optional[KlineCollector] = None
kline_stream = None  # WebSocket 实时流（仅 websocket 模式存在）


def init_globals(
    database: Database, client: BinanceClient, coll: KlineCollector
):
    """初始化全局对象"""
    global db, binance_client, collector
    db = database
    binance_client = client
    collector = coll


def init_kline_stream(stream):
    """注入 WebSocket 实时流引用（stats 只读字段用）"""
    global kline_stream
    kline_stream = stream


# 健康检查默认覆盖的核心标的/周期（配置缺失或非法时回退）
_HEALTH_SYMBOLS_DEFAULT = ("BTCUSDT", "ETHUSDT", "BNBUSDT", "SOLUSDT", "XRPUSDT")
_HEALTH_INTERVALS_DEFAULT = ("15m", "1h", "4h")


def _csv_config(raw, default) -> tuple:
    """稳健解析逗号分隔配置：仅接受真实字符串/序列，其余（含 MagicMock）回退默认值。"""
    if isinstance(raw, str):
        items = tuple(item.strip() for item in raw.split(",") if item.strip())
        return items or tuple(default)
    if isinstance(raw, (list, tuple)):
        items = tuple(str(item).strip() for item in raw if str(item).strip())
        return items or tuple(default)
    return tuple(default)


def _max_lag_bars() -> int:
    """读取允许落后的最新已收盘 K 线根数；缺失/非法回退 0（必须包含最新一根）。"""
    return read_non_negative_int(
        getattr(settings, "KLINE_FRESHNESS_MAX_LAG_BARS", None), 0
    )


def _window_continuity(rows, interval: str) -> dict:
    """校验本次返回的完整行情窗口是否连续（无缺柱/重复/未对齐）。"""
    step = freshness.interval_ms(interval)
    result = {"contiguous": True, "missing_bars": 0, "checked_bars": len(rows)}
    if step is None or len(rows) <= 1:
        return result
    opens = []
    for raw in rows:
        row = dict(raw)
        ms = freshness.utc_ms_from_db(row.get("open_time"))
        if ms is None or ms % step != 0:
            result.update(contiguous=False, reason="misaligned_open_time")
            return result
        opens.append(ms)
    opens.sort()
    missing = 0
    for prev, nxt in zip(opens, opens[1:]):
        diff = nxt - prev
        if diff < step:
            result.update(contiguous=False, reason="duplicate_or_overlap")
            return result
        if diff > step:
            missing += diff // step - 1
    if missing:
        result.update(contiguous=False, missing_bars=missing, reason="window_gap")
    return result


def _window_row_quality(rows, interval: str, symbol: str) -> Optional[str]:
    """06：逐行校验返回窗口内全部 K 线（含中间行）的时间边界与 OHLC/成交量合法性。

    此前只读最新单行 validate_row，窗口内部异常行（high 非法、负成交量、
    close_time 错误、非有限值）会被返回并参与指标计算。逐行核验，
    任一异常即返回原因（供上层把 fresh 置 False 并带 invalid_row: 前缀）。
    """
    for raw in rows:
        row = dict(raw)
        error = freshness.validate_row(row, interval)
        if error:
            open_ms = freshness.utc_ms_from_db(row.get("open_time"))
            logger.warning(
                f"行情窗口存在无效 K 线行，拒绝返回/参与指标计算："
                f"symbol={symbol} interval={interval} open_time={open_ms} 原因={error}"
            )
            return error
    return None


def _apply_window_integrity(assessment: dict, continuity: dict) -> dict:
    """把窗口连续性并入新鲜度结论：窗口内有缺柱不得报告 fresh。"""
    assessment["contiguous"] = continuity["contiguous"]
    assessment["missing_bars"] = continuity["missing_bars"]
    if not continuity["contiguous"] and assessment.get("fresh"):
        assessment["fresh"] = False
        assessment["reason"] = continuity.get("reason") or "window_gap"
    return assessment


def _reconcile_health_snapshot():
    """读取采集器最近一次缺口对账摘要（供 health/巡检展示）。"""
    if collector is None:
        return None
    stats = getattr(collector, "stats", None)
    if isinstance(stats, dict):
        return stats.get("last_reconcile")
    return None


async def _table_freshness(
    conn, symbol: str, interval: str, now_ms: int, max_lag_bars: int
) -> dict:
    """读取单表最新一根 K 线并评估新鲜度（含行合法性校验）。"""
    item = {
        "symbol": symbol,
        "interval": interval,
        "fresh": False,
        "latest_open_time": None,
        "expected_open_time": None,
        "lag_bars": None,
        "reason": "",
    }
    try:
        table_name = await build_readable_table_name(
            symbol,
            interval,
            table_exists=_make_table_exists_checker(conn),
            registry=registry,
        )
    except SymbolNotCollectedError:
        item["reason"] = "table_missing"
        return item
    except Exception as e:  # noqa: BLE001 - 健康检查需要把不可用原因显式上报
        item["reason"] = f"table_unavailable:{type(e).__name__}"
        return item
    rows = await conn.fetch_all(
        f"SELECT * FROM {table_name} ORDER BY open_time DESC LIMIT 1", {}
    )
    if not rows:
        item["reason"] = "no_kline"
        return item
    row = dict(rows[0])
    latest_ms = freshness.utc_ms_from_db(row.get("open_time"))
    assessment = freshness.assess(interval, latest_ms, now_ms, max_lag_bars)
    item.update(assessment)
    row_error = freshness.validate_row(row, interval)
    if row_error:
        item["fresh"] = False
        item["reason"] = f"invalid_row:{row_error}"
    return item


@router.get("/health")
async def health_check():
    """健康检查：除进程存活外，验证核心标的/周期的最新已收盘 K 线真实新鲜。

    存在过期/无效行情时返回 503 + stale 明细，避免「昨天行情仍显示 healthy」。
    """
    now_ms = int(time.time() * 1000)
    symbols = _csv_config(
        getattr(settings, "HEALTH_FRESHNESS_SYMBOLS", None), _HEALTH_SYMBOLS_DEFAULT
    )
    intervals = _csv_config(
        getattr(settings, "HEALTH_FRESHNESS_INTERVALS", None), _HEALTH_INTERVALS_DEFAULT
    )
    max_lag_bars = _max_lag_bars()
    if not db:
        return JSONResponse(
            status_code=503,
            content={"status": "unhealthy", "reason": "database_not_initialized"},
        )
    items = []
    try:
        async with db.get_connection() as conn:
            for symbol in symbols:
                for interval in intervals:
                    items.append(
                        await _table_freshness(conn, symbol, interval, now_ms, max_lag_bars)
                    )
    except Exception as e:  # noqa: BLE001 - 新鲜度查询异常即 fail-closed
        logger.error(f"K 线新鲜度健康检查失败：{type(e).__name__}: {e}")
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "reason": "freshness_check_failed",
                "message": f"{type(e).__name__}: {e}",
                "timestamp": datetime.now().isoformat(),
            },
        )
    stale = [item for item in items if not item["fresh"]]
    if stale:
        logger.warning(
            f"K 线新鲜度检查未通过：{len(stale)}/{len(items)} 过期或缺失，"
            f"示例：{[(i['symbol'], i['interval'], i['reason'], i['lag_bars']) for i in stale[:5]]}"
        )
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "reason": "kline_stale",
                "checked": len(items),
                "stale": stale[:20],
                "reconcile": _reconcile_health_snapshot(),
                "timestamp": datetime.now().isoformat(),
            },
        )
    return {
        "status": "healthy",
        "timestamp": datetime.now(),
        "freshness": {
            "checked": len(items),
            "max_lag_bars": max_lag_bars,
            "symbols": list(symbols),
            "intervals": list(intervals),
        },
        "reconcile": _reconcile_health_snapshot(),
    }


async def _table_exists(conn, table_name: str) -> bool:
    """检查表是否存在：复用唯一助手 table_exists（尊重 search_path、参数化）。

    历史实现硬编码 table_schema='public'，而 kline 表实际落在 search_path
    命中的 schema（生产为 btc_eth），导致判断恒为 False、相关放行分支不可达。
    """
    return await table_exists(conn, table_name)


def _validated_table_name(symbol: str, interval: str) -> str:
    """校验并返回合法表名（R01 单词点）；非法输入抛 HTTPException(400)，不触达任何 SQL

    本函数是 K 线路由的唯一实现（routes / registry_routes 共用），统一带 error 明细的提示文案。
    """
    try:
        return build_kline_table_name(symbol, interval, registry=registry)
    except TableNameValidationError as e:
        logger.warning(f"K 线查询参数非法：symbol={symbol!r} interval={interval!r} - {e}")
        raise HTTPException(status_code=400, detail=f"参数非法：{e}") from e


# 表存在性检查结果缓存：{table_name: (exists: bool, ts: float)}（TTL=0 时不写入）
_table_exists_cache: dict = {}


def _read_table_exists_cache_ttl() -> int:
    """读取表存在性缓存 TTL（秒）；缺失/非法（含 MagicMock）一律回退 0（实时查询）"""
    from shared.core.config import settings as _settings

    return read_non_negative_int(
        getattr(_settings, "EXISTING_TABLE_CHECK_CACHE_TTL_SECONDS", None), 0
    )


def _cache_lookup(table_name: str, ttl: int) -> Optional[bool]:
    """命中未过期的缓存则返回存在性，未命中/已过期返回 None"""
    if ttl <= 0:
        return None
    entry = _table_exists_cache.get(table_name)
    if entry is not None and (time.monotonic() - entry[1]) < ttl:
        return entry[0]
    return None


async def _resolve_table_exists(conn, table_name: str) -> bool:
    """带 TTL 缓存的表存在性查询（复用参数化查询；异常不写缓存，交由上层 fail-closed）"""
    ttl = _read_table_exists_cache_ttl()
    cached = _cache_lookup(table_name, ttl)
    if cached is not None:
        return cached
    exists = bool(await _table_exists(conn, table_name))
    if ttl > 0:
        _table_exists_cache[table_name] = (exists, time.monotonic())
    return exists


def _make_table_exists_checker(conn):
    """构造注入给读路径 guard 的存在性回调（表名以绑定参数传入，绝不拼接）"""

    async def _check(table_name: str) -> bool:
        return await _resolve_table_exists(conn, table_name)

    return _check


def _precheck_read_format(symbol: str, interval: str) -> None:
    """读路径前置格式校验（无 DB）：非法输入在触达 DB 之前即抛 HTTPException(400)"""
    try:
        build_table_name_by_format(symbol, interval)
    except TableNameValidationError as e:
        logger.warning(f"K 线查询参数非法：symbol={symbol!r} interval={interval!r} - {e}")
        raise HTTPException(status_code=400, detail=f"参数非法：{e}") from e


async def _validated_read_table_name(conn, symbol: str, interval: str) -> str:
    """读路径唯一入口（P0-2/P0-C）：白名单 OR「表已存在且格式合法」。

    - 格式非法（注入风险）→ HTTPException(400)；
    - SymbolNotCollectedError / TableUnavailableError **原样上抛**，由
      `_resolve_ready_table` 与端点按类型转换为 200 空 / 503（不再解析 detail 文案）。
    """
    try:
        return await build_readable_table_name(
            symbol,
            interval,
            table_exists=_make_table_exists_checker(conn),
            registry=registry,
        )
    except TableNameFormatError as e:
        logger.warning(f"K 线查询参数非法：symbol={symbol!r} interval={interval!r} - {e}")
        raise HTTPException(status_code=400, detail=f"参数非法：{e}") from e


async def _ensure_table_ready(conn, table_name: str, symbol: str, interval: str) -> None:
    """确保查询表可用；表不存在时尝试自动建表。

    不可用（表缺失且采集器不可用 / 建表失败）→ 抛 TableUnavailableError（503 + 告警），
    不再静默返回「无数据」——那是「应采集却不可用」被误解为「未采集」的旧缺陷。
    """
    if await _resolve_table_exists(conn, table_name):
        return
    if not collector:
        raise TableUnavailableError(f"表 {table_name} 不存在且采集器不可用")
    try:
        await collector.ensure_table(symbol, interval)
    except Exception as e:  # noqa: BLE001 - 建表失败即视为该表不可用
        raise TableUnavailableError(f"K 线表自动创建失败：{table_name} - {e}") from e
    logger.info(f"K 线表自动创建成功：{table_name}")


async def _resolve_ready_table(conn, symbol: str, interval: str, *, read_only=False) -> str:
    """读路径共用（/klines/latest 与 /indicators）：校验表名并确保表可用。

    契约（P0-C-AC1）：
      - 未采集（SymbolNotCollectedError）→ 返回空字符串，调用方 200 空数据（不告警）；
      - 应采集却不可用（TableUnavailableError）/ 格式非法（HTTPException 400）→ 上抛。

    Returns:
        str: 可用表名；未采集时返回空字符串
    """
    try:
        table_name = await _validated_read_table_name(conn, symbol, interval)
    except SymbolNotCollectedError:
        return ""
    if read_only:
        if not await _resolve_table_exists(conn, table_name):
            raise TableUnavailableError(f"历史行情表缺失：{table_name}")
    else:
        await _ensure_table_ready(conn, table_name, symbol, interval)
    return table_name


@router.get("/klines/latest")
async def get_latest_klines(
    symbol: str = Query(..., description="交易对，如 BTCUSDT"),
    interval: str = Query(..., description="时间间隔，如 1h"),
    limit: int = Query(10, ge=1, le=100, description="获取数量"),
    closed_before_ms: Optional[int] = None,
    allow_stale: bool = Query(
        False, description="是否允许返回已过期的行情（默认否；过期返回 503 并带 freshness 明细）"
    ),
):
    """
    获取最新 K 线数据

    Args:
        symbol: 交易对
        interval: 时间间隔
        limit: 获取数量

    Returns:
        K 线数据列表
    """
    try:
        if not db:
            raise HTTPException(status_code=500, detail="数据库未初始化")

        # P0-2：读路径前置格式校验（不触达 DB）；非法输入在连库之前即 400
        _precheck_read_format(symbol, interval)
        table_name = ""
        params = {"limit": limit}
        response = {}
        predicate = ""
        if closed_before_ms is not None:
            if (type(closed_before_ms) is not int or closed_before_ms <= 0
                    or closed_before_ms > int(time.time()*1000)):
                raise HTTPException(status_code=400, detail="历史截止毫秒无效")
            # 行情表采用 UTC 无时区时间，按开盘列定位索引，再核实收盘边界。
            params["cutoff"] = datetime.fromtimestamp(closed_before_ms / 1000, timezone.utc).replace(tzinfo=None)
            predicate = "WHERE open_time < :cutoff AND close_time < :cutoff"
            response["closed_before_ms"] = closed_before_ms

        async with db.get_connection() as conn:
            # P0-2：白名单 OR「表已存在且格式合法」+ 确保表可用；不可用即返回「无数据」
            table_name = await _resolve_ready_table(conn, symbol, interval, read_only=closed_before_ms is not None)
            if not table_name:
                return {**response, "code": 0, "message": "无数据", "data": []}

            query = f"""
                SELECT * FROM {table_name} {predicate}
                ORDER BY open_time DESC
                LIMIT :limit
            """
            rows = await conn.fetch_all(query, params)

            if not rows:
                return {**response, "code": 0, "message": "无数据", "data": []}

            if closed_before_ms is None:
                latest_row = dict(rows[0])
                latest_open_ms = freshness.utc_ms_from_db(latest_row.get("open_time"))
                assessment = freshness.assess(
                    interval, latest_open_ms, int(time.time() * 1000), _max_lag_bars()
                )
                row_error = freshness.validate_row(latest_row, interval)
                if row_error:
                    assessment["fresh"] = False
                    assessment["reason"] = f"invalid_row:{row_error}"
                assessment["latest_close_time"] = freshness.utc_ms_from_db(
                    latest_row.get("close_time")
                )
                continuity = _window_continuity(rows, interval)
                assessment = _apply_window_integrity(assessment, continuity)
                # 06：窗口内部异常行不得被返回/参与指标计算，逐行核验后 fail-closed
                row_quality_error = _window_row_quality(rows, interval, symbol)
                if row_quality_error:
                    assessment["fresh"] = False
                    assessment["reason"] = f"invalid_row:{row_quality_error}"
                response["fresh"] = assessment["fresh"]
                response["contiguous"] = continuity["contiguous"]
                response["missing_bars"] = continuity["missing_bars"]
                response["freshness"] = assessment
                # 06：内部异常行（invalid_row:）属于数据合法性问题，
                # 即使 allow_stale=True 也无条件 503 拒绝，不得放行参与返回
                if not assessment["fresh"] and (
                    not allow_stale
                    or str(assessment.get("reason", "")).startswith("invalid_row:")
                ):
                    logger.warning(
                        f"K 线行情过期或窗口不连续拒绝返回：{symbol} {interval} "
                        f"latest={latest_open_ms} expected={assessment['expected_open_time']} "
                        f"lag_bars={assessment['lag_bars']} reason={assessment['reason']} "
                        f"missing_bars={continuity['missing_bars']}"
                    )
                    return JSONResponse(
                        status_code=503,
                        content={
                            "code": 503,
                            "message": (
                                f"K线行情过期或不连续：{symbol} {interval} "
                                f"（{assessment['reason']}，落后 {assessment['lag_bars']} 根，"
                                f"窗口缺 {continuity['missing_bars']} 根）"
                            ),
                            "freshness": assessment,
                            "data": [],
                        },
                    )

            def millis(value):
                if closed_before_ms is not None and value.tzinfo is None:
                    value = value.replace(tzinfo=timezone.utc)
                return int(value.timestamp() * 1000)

            klines = []
            for row in rows:
                open_price = float(row["open_price"])
                close_price = float(row["close_price"])
                
                # 计算涨跌幅（相对于开盘价）
                price_change = close_price - open_price
                price_change_percent = (price_change / open_price * 100) if open_price > 0 else 0.0
                
                kline = {
                    "symbol": symbol,
                    "interval": interval,
                    "open_time": millis(row["open_time"]),
                    "open_price": open_price,
                    "high_price": float(row["high_price"]),
                    "low_price": float(row["low_price"]),
                    "close_price": close_price,
                    "volume": float(row["volume"]),
                    "close_time": millis(row["close_time"]),
                    "quote_volume": float(row["quote_volume"]),
                    "trade_count": row["trade_count"],
                    "taker_buy_volume": float(row["taker_buy_volume"]),
                    "taker_buy_quote_volume": float(row["taker_buy_quote_volume"]),
                    # 新增涨跌幅字段
                    "price_change": round(price_change, 2),
                    "price_change_percent": round(price_change_percent, 2),
                }
                klines.append(kline)

            # 反转顺序，按时间正序返回
            klines.reverse()

            return {**response, "code": 0, "message": "success", "data": klines}

    except HTTPException:
        # 格式非法（注入风险）→ 400，原样上抛（不再按 detail 文案区分）
        raise
    except TableUnavailableError as e:
        # 应采集却不可用（建表失败/存在性查询异常）→ 503 + 告警（不再静默 200 空）
        logger.error(f"K 线数据不可用（应采集却缺失）：symbol={symbol} interval={interval} - {e}")
        raise HTTPException(status_code=503, detail="K线数据暂不可用") from e
    except Exception as e:
        error_msg = str(e)
        # 防御性处理：表存在检查有竞态条件时兜底
        if "does not exist" in error_msg:
            logger.warning(f"K 线表 {table_name} 不存在（竞态），返回空数据")
            return {**response, "code": 0, "message": "无数据", "data": []}
        logger.error(f"获取 K 线数据失败：{e}")
        raise HTTPException(status_code=500, detail=error_msg)


@router.get("/indicators")
async def get_indicators(
    symbol: str = Query(..., description="交易对"),
    interval: str = Query(..., description="时间间隔"),
    period: int = Query(100, ge=10, le=500, description="计算周期"),
    allow_stale: bool = Query(
        False, description="是否允许返回已过期的行情指标（默认否；过期返回 503）"
    ),
):
    """
    获取技术指标

    Args:
        symbol: 交易对
        interval: 时间间隔
        period: 用于计算的 K 线数量

    Returns:
        技术指标数据
    """
    try:
        if not db:
            raise HTTPException(status_code=500, detail="数据库未初始化")

        # P0-2：读路径前置格式校验（不触达 DB）；非法输入在连库之前即 400
        _precheck_read_format(symbol, interval)
        table_name = ""

        async with db.get_connection() as conn:
            # P0-2：白名单 OR「表已存在且格式合法」+ 确保表可用；不可用即返回「无数据」
            table_name = await _resolve_ready_table(conn, symbol, interval)
            if not table_name:
                return {"code": 0, "message": "无数据", "data": None}

            query = f"""
                SELECT * FROM {table_name}
                ORDER BY open_time DESC
                LIMIT :limit
            """
            rows = await conn.fetch_all(query, {"limit": period})

            if not rows:
                return {"code": 0, "message": "无数据", "data": None}

            latest_row = dict(rows[0])
            latest_open_ms = freshness.utc_ms_from_db(latest_row.get("open_time"))
            assessment = freshness.assess(
                interval, latest_open_ms, int(time.time() * 1000), _max_lag_bars()
            )
            row_error = freshness.validate_row(latest_row, interval)
            if row_error:
                assessment["fresh"] = False
                assessment["reason"] = f"invalid_row:{row_error}"
            assessment["latest_close_time"] = freshness.utc_ms_from_db(
                latest_row.get("close_time")
            )
            continuity = _window_continuity(rows, interval)
            assessment = _apply_window_integrity(assessment, continuity)
            # 06：指标计算前逐行核验窗口全行，内部异常行不得参与指标计算
            row_quality_error = _window_row_quality(rows, interval, symbol)
            if row_quality_error:
                assessment["fresh"] = False
                assessment["reason"] = f"invalid_row:{row_quality_error}"
            # 内部异常行（invalid_row:）属数据合法性问题，allow_stale=True 也无条件拒绝，
            # 不得用异常行继续计算并返回指标
            if not assessment["fresh"] and (
                not allow_stale
                or str(assessment.get("reason", "")).startswith("invalid_row:")
            ):
                logger.warning(
                    f"K 线指标行情过期或不连续拒绝返回：{symbol} {interval} "
                    f"latest={latest_open_ms} lag_bars={assessment['lag_bars']} "
                    f"reason={assessment['reason']} missing_bars={continuity['missing_bars']}"
                )
                return JSONResponse(
                    status_code=503,
                    content={
                        "code": 503,
                        "message": (
                            f"K线行情过期或不连续：{symbol} {interval} "
                            f"（{assessment['reason']}，落后 {assessment['lag_bars']} 根，"
                            f"窗口缺 {continuity['missing_bars']} 根）"
                        ),
                        "freshness": assessment,
                        "data": None,
                    },
                )

            # 转换为 KlineData 对象
            klines = []
            for row in reversed(rows):  # 按时间正序
                kline = KlineData(
                    symbol=symbol,
                    interval=interval,
                    open_time=int(row["open_time"].timestamp() * 1000),
                    open_price=float(row["open_price"]),
                    high_price=float(row["high_price"]),
                    low_price=float(row["low_price"]),
                    close_price=float(row["close_price"]),
                    volume=float(row["volume"]),
                    close_time=int(row["close_time"].timestamp() * 1000),
                    quote_volume=float(row["quote_volume"]),
                    trade_count=row["trade_count"],
                    taker_buy_volume=float(row["taker_buy_volume"]),
                    taker_buy_quote_volume=float(row["taker_buy_quote_volume"]),
                )
                klines.append(kline)

            # 计算指标
            indicators = TechnicalIndicatorCalculator.calculate_all_indicators(
                klines
            )

            if not indicators:
                return {
                    "code": 0,
                    "message": "数据不足，无法计算指标",
                    "data": None,
                }

            return {
                "code": 0,
                "message": "success",
                "fresh": assessment["fresh"],
                "contiguous": continuity["contiguous"],
                "missing_bars": continuity["missing_bars"],
                "freshness": assessment,
                "data": indicators,
            }

    except HTTPException:
        # 格式非法（注入风险）→ 400，原样上抛（不再按 detail 文案区分）
        raise
    except TableUnavailableError as e:
        # 应采集却不可用（建表失败/存在性查询异常）→ 503 + 告警（不再静默 200 空）
        logger.error(f"K 线指标不可用（应采集却缺失）：symbol={symbol} interval={interval} - {e}")
        raise HTTPException(status_code=503, detail="K线数据暂不可用") from e
    except Exception as e:
        error_msg = str(e)
        # 防御性处理：表存在检查有竞态条件时兜底
        if "does not exist" in error_msg:
            logger.warning(f"K 线表不存在（竞态），返回空数据")
            return {"code": 0, "message": "无数据", "data": None}
        logger.error(f"计算技术指标失败：{e}")
        raise HTTPException(status_code=500, detail=error_msg)


@router.post("/collect/manual")
async def manual_collect(
    symbol: str = Query(..., description="交易对"),
    interval: str = Query(..., description="时间间隔"),
    minutes: int = Query(5, ge=1, le=1440, description="采集最近 N 分钟（最大 1440 分钟=24 小时）"),
):
    """
    手动触发 K 线采集

    Args:
        symbol: 交易对
        interval: 时间间隔
        minutes: 采集最近多少分钟

    Returns:
        采集结果
    """
    try:
        if not collector:
            raise HTTPException(status_code=500, detail="采集器未初始化")

        # R01：采集入口同样先走 guard，非法 symbol/interval 拒绝，避免落到建表/查询
        table_name = _validated_table_name(symbol, interval)
        logger.info(f"手动采集 K 线：{table_name} 最近 {minutes} 分钟")

        stored = await collector.collect_recent(symbol, interval, minutes)

        return {
            "code": 0,
            "message": "success",
            "data": {
                "symbol": symbol,
                "interval": interval,
                "stored_count": stored,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"手动采集失败：{e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/collector/stats")
async def get_collector_stats():
    """
    获取采集器统计信息

    Returns:
        统计信息
    """
    try:
        if not collector:
            raise HTTPException(status_code=500, detail="采集器未初始化")

        stats = collector.get_stats()

        # 新增只读字段：采集模式与 WebSocket 连接状态（不删除/改名任何现有字段）
        stats["stream_mode"] = normalize_collection_mode(settings.KLINE_COLLECTION_MODE)
        if kline_stream is not None:
            ws_stats = kline_stream.stats()
            stats["ws_connected"] = ws_stats.get("ws_connected", 0)
            stats["ws_reconnects"] = ws_stats.get("ws_reconnects", 0)
        else:
            stats["ws_connected"] = 0
            stats["ws_reconnects"] = 0

        return {"code": 0, "message": "success", "data": stats}

    except Exception as e:
        logger.error(f"获取统计信息失败：{e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/symbols")
async def get_symbols():
    """
    获取支持的币种列表

    Returns:
        币种列表
    """
    try:
        if not collector:
            raise HTTPException(status_code=500, detail="采集器未初始化")

        return {
            "code": 0,
            "message": "success",
            "data": {"symbols": collector.symbols, "intervals": collector.intervals},
        }

    except Exception as e:
        logger.error(f"获取币种列表失败：{e}")
        raise HTTPException(status_code=500, detail=str(e))
