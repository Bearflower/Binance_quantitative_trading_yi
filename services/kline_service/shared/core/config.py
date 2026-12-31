"""
配置管理模块

统一管理应用配置，支持环境变量和配置文件
"""

from pydantic_settings import BaseSettings
from pydantic import Field
from typing import List, Optional
import os
from functools import lru_cache


class Settings(BaseSettings):
    """应用配置"""
    
    # 应用基础配置
    APP_NAME: str = "common_service"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    
    # 数据库配置
    DATABASE_URL: str = Field(
        default="postgresql://binance:secure_password_here@localhost:5432/binance_data",
        description="PostgreSQL 数据库连接 URL"
    )
    DB_POOL_SIZE: int = Field(default=20, ge=5, le=50)
    
    # Redis 配置
    REDIS_URL: str = Field(default="redis://localhost:6379", description="Redis 连接 URL")
    
    # 币安 API 配置
    BINANCE_API_URL: str = "https://fapi.binance.com"
    BINANCE_API_TIMEOUT: int = 30
    BINANCE_RATE_LIMIT: int = 1200  # 每分钟请求数限制
    
    # K 线数据服务配置
    SYMBOLS: str = Field(default="BTCUSDT,ETHUSDT,BNBUSDT")
    COLLECT_INTERVALS: str = Field(default="15m,1h,4h,1d")

    # K 线表名安全校验配置（R01：防止外部输入改变 SQL 结构）
    # 说明：正则与白名单必须来自配置，路由/注册层不得出现字面量
    TABLE_NAME_PATTERN: str = Field(
        # 允许中文：币安合约已出现中文名交易对（牛来USDT、龙虾USDT）
        default=r"^kline_[a-z0-9\u4e00-\u9fff]{3,20}_([0-9]+[mhdw]|1M)$",
        description="合法 K 线表名的严格正则（生成表名后必须整体匹配）",
    )
    SYMBOL_FORMAT_PATTERN: str = Field(
        # 允许中文：币安合约已出现中文名交易对（牛来USDT、龙虾USDT）
        default=r"^[A-Z0-9\u4e00-\u9fff]{3,20}$",
        description="交易对格式正则（大写字母/数字/中文，格式层校验）",
    )
    FIXED_SYMBOLS: str = Field(
        # 覆盖 HRS 候选池高频标的 + 币安中文名合约
        # XAUUSDT：MTCPS 黄金影子策略依赖，registry 30 天 TTL 到期被 cleanup_expired
        # 清理后对账报「symbol 不在白名单」并停更（2026-12-31 生产事故），
        # 故纳入固定白名单使其长期不失效，覆盖 15m/1h/4h/1d（表在 btc_eth schema）。
        default="BTCUSDT,ETHUSDT,BNBUSDT,SOLUSDT,XRPUSDT,TRXUSDT,XAUUSDT,"
                "牛来USDT,龙虾USDT,"
                "ADAUSDT,LINKUSDT,DOTUSDT,AVAXUSDT,DOGEUSDT,"
                "UNIUSDT,ARBUSDT,OPUSDT,LTCUSDT,BCHUSDT,XLMUSDT,"
                "ATOMUSDT,ETCUSDT,NEARUSDT,AAVEUSDT,INJUSDT,SUIUSDT,"
                "SEIUSDT,TIAUSDT,ONDOUSDT",
        description="固定标的白名单（逗号分隔），作为 symbol 白名单静态兜底",
    )
    # 接口鉴权（本轮预留不启用，见需求文档 Q1；仅预留配置位，不改动路由行为）
    KLINE_API_AUTH_ENABLED: bool = Field(default=False, description="K 线接口 Token 鉴权开关（预留）")
    KLINE_API_TOKEN: str = Field(default="", description="K 线接口 Token（预留）")

    # 读路径「表已存在即放行」（P0-2，见 fix-2026-09-30 架构 §4.3）
    # 说明：仅对读路径（/klines/latest、/indicators）生效；写路径与白名单语义保持不变
    ALLOW_EXISTING_TABLE_SYMBOLS: bool = Field(
        default=True,
        description="读路径是否允许「表存在且格式合法」的标的绕过白名单",
    )
    EXISTING_TABLE_CHECK_CACHE_TTL_SECONDS: int = Field(
        default=0,
        ge=0,
        description="表存在性检查结果缓存有效期（秒）；0 = 实时查询不缓存",
    )
    # 注册表内存缓存周期性重载（P0-1，见 fix-2026-09-30 架构 §3.3）
    REGISTRY_CACHE_REFRESH_SECONDS: int = Field(
        default=300,
        ge=0,
        description="注册表内存缓存周期性重载间隔（秒）；0 = 禁用（保持现状）",
    )

    # 首次采集最小窗口（分钟），确保足够数据用于 ATR 计算
    MIN_INITIAL_COLLECT_MINUTES: int = Field(default=1000, ge=60, le=10080, description="首次采集最小窗口（分钟）")

    # ===== K 线采集方式：WebSocket 实时流 vs REST 定时轮询 =====
    # websocket：以合约合并流实时采集已收盘 K 线；rest：沿用既有 REST 定时轮询
    KLINE_COLLECTION_MODE: str = Field(
        default="websocket",
        description="K 线采集模式：websocket（默认，实时流）或 rest（定时轮询）",
    )
    # WebSocket 流配置（env 驱动，均带默认值）
    WS_BASE_URL: str = Field(default="wss://fstream.binance.com", description="合约 WebSocket 基础端点")
    # 币安已迁移至 /market/stream；旧 /stream 仍可握手但静默不推送行情（2026-12-30 生产故障根因）
    WS_STREAM_PATH: str = Field(
        default="/market/stream",
        description="合约合并流路径（默认 /market/stream）",
    )
    WS_HEARTBEAT_SECONDS: int = Field(default=30, ge=5, le=300, description="WebSocket 心跳间隔（秒）")
    WS_MESSAGE_TIMEOUT_SECONDS: float = Field(
        default=60.0, ge=5, le=600,
        description="单条 WebSocket 连接有效 K 线消息看门狗超时（秒）；超时强制重连并回填",
    )
    WS_RECONNECT_INITIAL_SECONDS: float = Field(
        default=1.0, gt=0, le=60, description="WebSocket 重连指数退避起点（秒）"
    )
    WS_RECONNECT_MAX_SECONDS: float = Field(
        default=60.0, gt=0, le=600, description="WebSocket 重连指数退避封顶（秒）"
    )
    WS_MAX_STREAMS_PER_CONN: int = Field(
        default=50, ge=1, le=1024, description="单条 WebSocket 连接最大订阅流数（按此分批）"
    )
    WS_GAP_BACKFILL_MINUTES: int = Field(
        default=60, ge=1, le=1440, description="空表首次回填窗口（分钟）；有历史数据时按最后一根可信 K 线自动计算缺口"
    )
    WS_SAMPLE_VALIDATE_MINUTES: int = Field(
        default=5, ge=1, le=1440, description="WebSocket 模式下定期抽样校验周期（分钟）"
    )
    WS_RECONCILE_MINUTES: int = Field(
        default=5, ge=0, le=60,
        description="WebSocket 模式下按数据库最后可信 K 线对账补齐缺口的周期（分钟）；0=禁用",
    )
    KLINE_BACKFILL_MAX_PAGES: int = Field(
        default=2000, ge=1, le=100000, description="单次历史缺口分页回补的最大页数护栏",
    )
    KLINE_INTEGRITY_SCAN_HOURS: int = Field(
        default=168, ge=1, le=720,
        description="内部历史缺口连续性扫描窗口（小时，默认 7 天）",
    )
    # 行情新鲜度：允许落后的最新已收盘 K 线根数（0 = 必须包含最新一根）
    KLINE_FRESHNESS_MAX_LAG_BARS: int = Field(
        default=0, ge=0, le=10, description="允许缺失的最新已收盘 K 线根数；0 表示必须包含最新一根",
    )
    # 健康检查覆盖的核心标的与周期（逗号分隔）
    HEALTH_FRESHNESS_SYMBOLS: str = Field(
        default="BTCUSDT,ETHUSDT,BNBUSDT,SOLUSDT,XRPUSDT",
        description="健康检查行情新鲜度覆盖的交易对（逗号分隔）",
    )
    HEALTH_FRESHNESS_INTERVALS: str = Field(
        default="15m,1h,4h",
        description="健康检查行情新鲜度覆盖的周期（逗号分隔）",
    )

    # 通知服务配置
    BTC_ETH_WEBHOOK: Optional[str] = None
    NEW_COIN_WEBHOOK: Optional[str] = None
    GRID_WEBHOOK: Optional[str] = None
    INSPECTION_WEBHOOK: Optional[str] = None
    STOCK_WEBHOOK: Optional[str] = None
    WORKER_COUNT: int = Field(default=3, ge=1, le=10)
    RATE_LIMIT_PER_MINUTE: int = Field(default=60, ge=10, le=1000)
    
    # 日志配置
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    
    # API 配置
    API_PREFIX: str = "/api/v1"
    CORS_ORIGINS: str = Field(default="*", description="允许的 CORS 源，逗号分隔")
    
    @property
    def symbols_list(self) -> List[str]:
        """获取币种列表"""
        return [s.strip() for s in self.SYMBOLS.split(",") if s.strip()]
    
    @property
    def intervals_list(self) -> List[str]:
        """获取周期列表"""
        return [i.strip() for i in self.COLLECT_INTERVALS.split(",") if i.strip()]
    
    @property
    def fixed_symbols_list(self) -> List[str]:
        """获取固定标的白名单列表（统一大写）"""
        return [s.strip().upper() for s in self.FIXED_SYMBOLS.split(",") if s.strip()]
    
    @property
    def cors_origins_list(self) -> List[str]:
        """获取 CORS 源列表"""
        if self.CORS_ORIGINS == "*":
            return ["*"]
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]
    
    @property
    def all_webhooks(self) -> dict:
        """获取所有 Webhook 配置"""
        return {
            "btc_eth": self.BTC_ETH_WEBHOOK,
            "new_coin": self.NEW_COIN_WEBHOOK,
            "grid": self.GRID_WEBHOOK,
            "inspection": self.INSPECTION_WEBHOOK,
            "stock": self.STOCK_WEBHOOK,
        }
    
    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = True
        extra = "ignore"  # 忽略额外的环境变量


@lru_cache()
def get_settings() -> Settings:
    """获取配置单例"""
    return Settings()


# 全局配置实例
settings = get_settings()


# K 线采集模式合法取值与统一兜底（websocket / rest）
COLLECTION_MODES = ("websocket", "rest")
COLLECTION_MODE_DEFAULT = "websocket"


def normalize_collection_mode(value: Optional[str]) -> str:
    """归一化 K 线采集模式：strip + lower；空值统一兜底为 websocket。

    调用方（src/main.py、api/routes.py、core/scheduler.py）统一使用本函数，
    避免各处重复归一化且兜底值不一致（历史 routes.py 兜底 rest 曾造成漂移）。
    非 websocket 的取值一律回落为默认值，保持二分语义（websocket / 其余=rest）。
    """
    mode = (value or COLLECTION_MODE_DEFAULT).strip().lower()
    return mode if mode in COLLECTION_MODES else COLLECTION_MODE_DEFAULT
