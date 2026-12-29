"""K 线数据采集器"""

import asyncio
from typing import List, Dict, Optional
from datetime import datetime, timedelta
import traceback

from shared.core.database import DatabaseManager
from shared.utils.logger import get_logger
from shared.utils.table_exists import table_exists
from . import hourly_gap
from .binance_client import BinanceClient
from .registry import registry
from .table_name_guard import build_kline_table_name
from models.kline import KlineData

logger = get_logger(__name__)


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

        self.running = False
        self.stats = {
            "total_collected": 0,
            "total_stored": 0,
            "total_corrected": 0,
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
        *, history=None,
    ) -> List[KlineData]:
        """
        采集单个交易对的 K 线数据

        Args:
            symbol: 交易对
            interval: 时间间隔
            start_time: 开始时间（毫秒）
            end_time: 结束时间（毫秒）
            limit: 每次请求数量

        Returns:
            KlineData 列表
        """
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
                if self.strict_errors:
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
                    if self.strict_errors:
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
            if self.strict_errors:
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

        Args:
            kline: WebSocket 解析出的已收盘 K 线

        Returns:
            实际新增条数（终值修正计入 total_corrected，不计入返回值）
        """
        return await self.store_klines([kline])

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
