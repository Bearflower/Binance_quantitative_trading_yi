"""
K 线数据服务

提供币安 K 线数据采集、存储和查询服务
"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
import uvicorn
import asyncio
import asyncpg
import os
import signal
from typing import Optional

from shared.core.database import db_manager
from shared.core.config import normalize_collection_mode, settings
from shared.utils.logger import get_logger
from shared.utils.table_exists import table_exists

from core.binance_client import BinanceClient
from core.collector import KlineCollector
from core.scheduler import TaskScheduler
from core.registry import registry
from core.ws_stream import KlineStream
from api import routes
from api import registry_routes

logger = get_logger("kline_service")

# 全局对象（使用 Optional 类型提示，初始化为 None）
binance_client: Optional[BinanceClient] = None
collector: Optional[KlineCollector] = None
scheduler: Optional[TaskScheduler] = None
kline_stream: Optional[KlineStream] = None

# CORS 配置：根据环境区分允许的来源
ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:8080",
    "http://localhost:8000",
    "http://43.156.242.184",
    "http://43.156.242.184:8000",
] if settings.DEBUG else [
    "https://your-production-domain.com",
]

# ============================================
# 根本性防冲突机制 ⭐⭐⭐
# ============================================

# 启动互斥锁 ID（使用 "KLINE" 的 32 位哈希值，确保唯一性）
_STARTUP_LOCK_ID = 0x4B4C494E


async def _acquire_startup_lock():
    """
    获取启动互斥锁（PostgreSQL advisory lock）
    
    使用 pg_try_advisory_lock 确保同一时刻只有一个 kline 服务实例在运行。
    如果锁已被其他实例持有，则启动失败，避免多个实例同时写入同一数据库。
    
    注意：session 级 advisory lock 在数据库连接断开时自动释放，
    因此 kline 服务崩溃或正常关闭后锁会自动释放，不会产生死锁。
    """
    # 必须持有专用会话；Database.fetch_val 会借还连接，归还时会自动释放锁。
    conn = await asyncpg.connect(str(db_manager.database.url))
    try:
        acquired = await conn.fetchval("SELECT pg_try_advisory_lock($1)", _STARTUP_LOCK_ID)
        if not acquired:
            raise RuntimeError(
                "启动互斥锁获取失败：另一个 kline 服务实例已在运行中。\n"
                "可能原因：\n"
                "  1. 旧容器未被清理，仍在运行中\n"
                "  2. 多个 kline 服务实例连接到了同一数据库\n"
                "解决方案：\n"
                "  1. 检查并杀死旧容器：docker ps | grep kline\n"
                "  2. 确认数据库连接配置是否正确\n"
            )
        logger.info("✅ 启动互斥锁已获取")
        conn.add_termination_listener(_on_startup_lock_lost)
        return conn
    except BaseException:
        await conn.close()
        raise


def _on_startup_lock_lost(conn):
    """锁会话意外断开后停止进程，避免失去互斥的实例继续采集。"""
    logger.critical("启动锁会话已断开，停止 K 线服务以防止多个实例并行写入")
    if scheduler:
        try:
            scheduler.shutdown(wait=False)
        except Exception:
            logger.exception("锁丢失后的调度器停止失败")
    os.kill(os.getpid(), signal.SIGTERM)


async def _verify_database_identity():
    """
    验证数据库身份
    
    确认当前连接的数据库是预期中的 trading_system-postgres，
    而不是误连到了 common_service_postgres 或其他数据库。
    通过检查预期的基础表是否存在来验证。
    """
    async with db_manager.get_connection() as conn:
        # 1. 记录当前数据库名
        db_name = await conn.fetch_val("SELECT current_database()")
        logger.info(f"数据库身份验证：当前数据库 = {db_name}")

        # 2. 检查是否包含预期的核心表
        expected_tables = ["kline_btcusdt_1h", "kline_btcusdt_15m", "kline_ethusdt_1h"]
        found_tables = []
        missing_tables = []

        for table_name in expected_tables:
            try:
                exists = await table_exists(conn, table_name)
            except Exception as e:  # noqa: BLE001 - 自检失败该表按缺失处理（fail-closed 记 warning）
                logger.warning(f"启动自检表存在性查询失败：{table_name} - {e}")
                exists = False
            if exists:
                found_tables.append(table_name)
            else:
                missing_tables.append(table_name)

        if found_tables:
            logger.info(f"数据库身份验证通过：找到 {len(found_tables)} 个预期核心表")
        else:
            logger.warning(
                f"数据库身份验证：在 {db_name} 中未找到任何预期核心表 "
                f"({', '.join(expected_tables)})。\n"
                "如果这是首次部署或新数据库，可忽略此警告。\n"
                "否则，请确认 kline 服务连接的是正确的数据库（trading_system-postgres）"
            )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    global binance_client, collector, scheduler, kline_stream

    startup_lock = None
    binance_client = collector = scheduler = kline_stream = None
    try:
        # 启动时
        logger.info("K 线数据服务启动中...")

        # 初始化数据库
        try:
            await db_manager.connect()
            logger.info("数据库连接成功")
        except Exception as e:
            logger.error(f"数据库连接失败: {e}", exc_info=True)
            raise

        # 获取启动互斥锁，防止同一数据库被多个 kline 实例写入 ⭐⭐⭐
        try:
            startup_lock = await _acquire_startup_lock()
            logger.info("启动互斥锁已获取，确认无其他 kline 实例在运行")
        except RuntimeError as e:
            logger.error(f"启动互斥锁获取失败: {e}")
            raise
        except Exception as e:
            logger.error(f"启动互斥锁异常: {e}", exc_info=True)
            raise

        # 验证数据库身份，确认连接的是预期的 trading_system-postgres ⭐⭐⭐
        try:
            await _verify_database_identity()
        except Exception as e:
            logger.warning(f"数据库身份验证异常（不阻塞启动）：{e}", exc_info=True)

        # 初始化标的注册管理器
        try:
            await registry.initialize()
            logger.info("标的注册管理器已初始化")
        except Exception as e:
            logger.error(f"标的注册管理器初始化失败: {e}", exc_info=True)
            raise

        # 初始化币安客户端
        try:
            binance_client = BinanceClient()
            await binance_client.connect()
            logger.info("币安 API 客户端已连接")
        except Exception as e:
            logger.error(f"币安 API 客户端连接失败: {e}", exc_info=True)
            raise

        # 初始化采集器（固定标的）
        try:
            # 固定标的与采集周期统一来自配置（config.py），避免多处硬编码漂移
            fixed_symbols = settings.fixed_symbols_list
            collect_intervals = settings.intervals_list
            collector = KlineCollector(
                binance_client=binance_client,
                db=db_manager,
                symbols=fixed_symbols,
                intervals=collect_intervals,
            )
            logger.info("K 线采集器已初始化")
        except Exception as e:
            logger.error(f"K 线采集器初始化失败: {e}", exc_info=True)
            raise

        # 启动时清理无效注册标的
        try:
            cleaned = await collector.validate_registered_symbols()
            if cleaned > 0:
                logger.info(f"🧹 启动时清理了 {cleaned} 个无效的注册标的（已在币安下架）")
            else:
                logger.debug("启动时注册标验证通过，无需清理")
        except Exception as e:
            logger.warning(f"启动时注册标验证失败（不影响后续启动）：{e}", exc_info=True)

        # 初始化调度器
        try:
            # 采集模式：websocket（默认，实时流 + 定期抽样校验）或 rest（定时轮询）
            collection_mode = normalize_collection_mode(settings.KLINE_COLLECTION_MODE)
            stream_symbols = list(fixed_symbols)
            stream_intervals = set(collect_intervals)
            reconcile_pair_set = {
                (symbol, interval)
                for symbol in fixed_symbols
                for interval in collect_intervals
            }
            if collection_mode == "websocket":
                for config in registry.get_active_symbols():
                    if config.symbol not in stream_symbols:
                        stream_symbols.append(config.symbol)
                    stream_intervals.update(config.intervals)
                    for interval in config.intervals:
                        reconcile_pair_set.add((config.symbol, interval))
            stream_intervals = sorted(stream_intervals)
            reconcile_pairs = (
                sorted(reconcile_pair_set) if collection_mode == "websocket" else None
            )
            scheduler = TaskScheduler(
                collector,
                collection_mode=collection_mode,
                reconcile_pairs=reconcile_pairs,
            )

            if collection_mode == "websocket":
                # WebSocket 模式：定时任务只保留注册表刷新/校验、定期抽样校验与缺口对账，
                # 不启动 REST 高频轮询；收盘 K 线由 KlineStream 实时入库。
                logger.info("采集模式：websocket（实时流采集，REST 仅用于回填与抽样校验）")
                # 启动调度器（内部会装载刷新/校验任务与注册表）；_trigger_initial_collection
                # 在 WebSocket 模式下由 start() 内的首次采集承担启动回填。
                scheduler.start()

                async def _on_kline(kline):
                    await collector.store_kline_stream(kline)

                async def _gap_backfill(stream_names):
                    # 断流/重连后缺口回填：按数据库最后一根可信 K 线自动计算缺口并分页补齐
                    for name in stream_names:
                        sym_part, _, rest = name.partition("@kline_")
                        try:
                            result = await collector.backfill_gap(sym_part.upper(), rest)
                            if result.get("gap_bars", 0) > 0:
                                logger.info(
                                    f"WS 缺口回填完成：{name} 缺口 {result['gap_bars']} 根，"
                                    f"新增 {result['inserted']} 根（仅写库，不触发交易信号）"
                                )
                        except Exception as e:
                            logger.warning(f"WS 缺口回填失败：{name} - {type(e).__name__}: {e}")

                kline_stream = KlineStream(
                    symbols=stream_symbols,
                    intervals=stream_intervals,
                    on_kline=_on_kline,
                    settings=settings,
                    gap_backfill=_gap_backfill,
                )
                asyncio.create_task(kline_stream.run())
                logger.info(
                    f"K 线 WebSocket 实时流已启动（{len(stream_symbols)} 个标的 × "
                    f"{len(stream_intervals)} 个周期）"
                )

                # 启动全量缺口对账：按数据库最后一根可信 K 线补齐停机/断流期间缺失行情
                # 仅写库，不触发历史交易信号重放。
                async def _startup_reconcile():
                    try:
                        await collector.reconcile_all(reconcile_pairs)
                    except Exception as e:  # noqa: BLE001 - 对账失败不阻断服务，定时任务与健康检查兜底
                        logger.warning(f"启动 K 线缺口对账失败：{type(e).__name__}: {e}")

                asyncio.create_task(_startup_reconcile())
            else:
                # REST 模式（默认既有行为）：定时轮询采集
                # 添加固定标的的定时任务
                for symbol in fixed_symbols:
                    for interval in collect_intervals:
                        scheduler.add_job(symbol, interval)

                # 添加已注册标的的定时任务
                registered = registry.get_active_symbols()
                for config in registered:
                    for interval in config.intervals:
                        scheduler.add_job(config.symbol, interval)
                    logger.info(f"已添加注册标的 {config.symbol} 的采集任务：{config.intervals}")

                # 启动调度器
                scheduler.start()
                logger.info(f"定时任务调度器已启动 ({len(scheduler.get_tasks())} 个任务)")
        except Exception as e:
            logger.error(f"调度器初始化失败: {e}", exc_info=True)
            raise

        # 初始化 API 路由
        try:
            routes.init_globals(db_manager, binance_client, collector)
            routes.init_kline_stream(kline_stream)

            # 初始化注册管理 API 的调度器和采集器引用
            # 调度器：用于动态添加/移除采集任务
            # 采集器：用于注册后立即创建 K 线表
            registry_routes.init_scheduler(scheduler)
            registry_routes.init_collector(collector)

            logger.info("K 线数据服务启动完成")
        except Exception as e:
            logger.error(f"API 路由初始化失败: {e}", exc_info=True)
            raise

        yield
    finally:
        # 关闭时
        logger.info("K 线数据服务关闭中...")

        # 停止 K 线实时流
        if kline_stream:
            try:
                await kline_stream.close()
                logger.info("K 线 WebSocket 实时流已停止")
            except Exception as e:
                logger.error(f"K 线 WebSocket 实时流关闭失败: {e}", exc_info=True)

        # 停止调度器
        if scheduler:
            try:
                scheduler.shutdown(wait=False)
                logger.info("定时任务调度器已停止")
            except Exception as e:
                logger.error(f"调度器关闭失败: {e}", exc_info=True)

        # 关闭币安客户端
        if binance_client:
            try:
                await binance_client.disconnect()
                logger.info("币安 API 客户端已关闭")
            except Exception as e:
                logger.error(f"币安客户端关闭失败: {e}", exc_info=True)

        if startup_lock is not None:
            startup_lock.remove_termination_listener(_on_startup_lock_lost)
            await startup_lock.close()

        # 关闭数据库
        try:
            await db_manager.disconnect()
            logger.info("数据库连接已关闭")
        except Exception as e:
            logger.error(f"数据库关闭失败: {e}", exc_info=True)

        logger.info("K 线数据服务已关闭")

# 创建 FastAPI 应用
app = FastAPI(
    title="K 线数据服务",
    description="提供币安 K 线数据采集、存储和查询 API",
    version=settings.APP_VERSION,
    lifespan=lifespan,
)

# 添加 CORS 中间件（使用环境配置的允许来源）
app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 注册路由
app.include_router(routes.router, prefix=settings.API_PREFIX)
app.include_router(registry_routes.router, prefix=f"{settings.API_PREFIX}")


@app.get("/")
async def root():
    """根路径"""
    return {
        "service": "kline_data",
        "version": settings.APP_VERSION,
        "docs": "/docs",
        "health": f"{settings.API_PREFIX}/health",
        "endpoints": {
            "klines": f"{settings.API_PREFIX}/klines/latest",
            "indicators": f"{settings.API_PREFIX}/indicators",
            "collect": f"{settings.API_PREFIX}/collect/manual",
            "stats": f"{settings.API_PREFIX}/collector/stats",
            "symbols": f"{settings.API_PREFIX}/symbols",
            "register": f"{settings.API_PREFIX}/register",
            "tasks": f"{settings.API_PREFIX}/register/tasks/status",
        },
    }


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        reload=settings.DEBUG,
    )
