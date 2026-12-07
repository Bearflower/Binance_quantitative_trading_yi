"""
混合反转策略 HRS 主类
继承 BaseStrategy，实现做空和做多双向反转交易逻辑
"""
import asyncio
import copy
import hashlib
import json
import math
import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, Any, Optional, List, Set, Tuple

import structlog

from shared.entry_risk_policy import RiskPolicyStore, entry_allowed
from shared.base_strategy import BaseStrategy
from shared.capital_manager import CapitalManager
from shared.circuit_breaker import (
    CircuitBreaker,
    floor_index_hour,
    load_circuit_breaker_config,
)
from shared.database import DatabaseManager
from shared.notification import NotificationClient
from shared.strategy_state import save_strategy_state, sync_open_positions
from shared.trade_logger import TradeLogger
from shared.position_baseline import calc_occupied_margin, calc_position_margin
from shared.position_ownership import release_claim, try_claim_symbol
from ai_tuner.snapshots.repository import SnapshotRepository

from .candidate_pool import CandidatePool
from .executor import TradingExecutor, OpenResult, CloseOutcome
from .position_exit_plan import validate_exit_plan
from .decision_context import (capture_scan_financial_context, CLAIM_EVIDENCE_SELECT, decode_claim_evidence,
                               ScanContextUnavailable, cycle_failure_diagnostics)
from .market_data import MarketDataProvider
from .pattern import PatternRecognizer
from .position_manager import PositionManager
from .risk_manager import RiskManager
from .risk_budget import RiskDecision, assess_entry, calculate_open_position_risk
from .scoring_engine import ScoringEngine, ScoringResult
from .decision_capture import DecisionRecorder, capture_analysis, capture_cycle, capture_signal, safe_record, record_stage, record_reservation_inventory
from .core_decision import analyze_standard, analyze_lv_rm, is_shadow_entry_mode
from .kline_repair import KlineHistoryUnavailable


class DecimalEncoder(json.JSONEncoder):
    """自定义 JSON 编码器，处理 Decimal 类型"""

    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super().default(obj)


logger = structlog.get_logger()

# K线间隔到毫秒的映射
KLINE_INTERVAL_MS = {
    "1h": 3600000,
    "4h": 14400000,
    "1d": 86400000,
}

# B1 (D1): 24h 价格涨跌幅的观测窗口——由指标定义决定，非可调阈值
# 所需 K 线根数 = round(WINDOW_MS / interval_ms) + 1（首根为基准、末根为当前）
_PRICE_CHANGE_WINDOW_MS = 24 * 3600 * 1000

# B1/B2: 受 execution_mode 影子开关约束的延伸入场模式（标准模式不在此列）
SHADOW_CAPABLE_ENTRY_MODES = ("emm", "semi_emm", "lv_rm")

# B5: hrs_positions 生命周期元数据列（建表与幂等迁移共用同一份定义，避免两处漂移）
_POSITION_LIFECYCLE_COLUMNS = {
    "position_id": "TEXT",            # 确定性持仓生命周期身份
    "opened_at": "BIGINT",            # 不可变真实开仓时刻（毫秒）
    "next_review_at": "BIGINT",       # 可变下次时间止损复核时刻（毫秒）
    "entry_mode": "TEXT",             # 入场模式（含 unknown 哨兵）
    "entry_config_hash": "TEXT",      # 入场期配置指纹
    "opening_time_uncertain": "BOOLEAN",  # 开仓时刻不可信（仅恢复出被重置的旧时间）
    "entry_mode_unknown": "BOOLEAN",      # 入场模式缺失（存量仓）
    "risk_stop_price": "DOUBLE PRECISION",  # 入场时的止损风险预算依据
    "exit_ratios": "JSONB",  # 小仓位精度自适应出场比例，重启后必须原样恢复
}


def _ms_to_datetime(value: Any) -> Optional[datetime]:
    """毫秒时间戳 → tz-aware UTC datetime；非正整数或类型不符返回 None。"""
    if isinstance(value, int) and value > 0:
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    return None


def _datetime_to_ms(value: Any) -> Optional[int]:
    """tz-aware datetime 或 ISO 字符串 → 毫秒时间戳；无法解析返回 None。"""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    return None


class HRSStrategy(BaseStrategy):
    """混合反转策略 (HRS)

    核心逻辑：
    1. 每日 8:05 扫描候选池（做空/做多双向）
    2. 每小时K线收盘后对候选币种进行评分
    3. 满足开仓条件时执行市价开仓
    4. 监控持仓：分批止盈、移动止盈、时间止损
    5. 严格风控：连续亏损暂停、回撤熔断、黑名单
    """

    def __init__(self, config: Dict[str, Any]):
        """
        初始化策略

        Args:
            config: 策略配置字典
        """
        super().__init__(config)

        self.strategy_name = config.get("strategy", {}).get("name", "hrs")

        # 各模块（延迟初始化）
        self.market_data: Optional[MarketDataProvider] = None
        self.candidate_pool: Optional[CandidatePool] = None
        self.scoring_engine: Optional[ScoringEngine] = None
        self.pattern_recognizer: Optional[PatternRecognizer] = None
        self.trading_executor: Optional[TradingExecutor] = None
        self.position_manager: Optional[PositionManager] = None
        self.risk_manager: Optional[RiskManager] = None
        self.snapshot_repository = None

        # K线缓存（用于1h K线和4h合成）
        self._klines_cache: Dict[str, List[Dict]] = {}
        # 4h K线缓存（由1h K线合成，用于EMA20计算和状态持久化）
        self._klines_4h_cache: Dict[str, List[Dict]] = {}

        # 已注册到K线服务的币种
        self._registered_symbols: Set[str] = set()

        # 累计盈亏（用于回撤熔断检查）
        self._total_pnl: float = 0.0
        self._accounted_close_pnl: Dict[str, float] = {}
        self._pending_close_pnl: Set[str] = set()

        # K线配置
        kline_config = config.get("kline", {})
        self.kline_interval = kline_config.get("interval", "1h")
        self.min_klines = kline_config.get("min_klines_for_analysis", 24)
        self.keep_count = kline_config.get("keep_count", 168)
        self.max_api_limit = kline_config.get("max_api_limit", 100)

        # 检查间隔（从配置读取）
        cycle_config = config.get("cycle", {})
        self.check_interval = cycle_config.get("check_interval_seconds", 3600)
        self.align_minute = cycle_config.get("align_minute", 21)
        self.retry_delay = cycle_config.get("retry_delay_seconds", 60)
        # 每日扫描间隔（秒），默认24小时
        self.rescan_interval_seconds = cycle_config.get("rescan_interval_seconds", 86400)

        # K线预热等待配置（P0-2）
        warmup_config = kline_config.get("warmup", {})
        self.warmup_min_bars = warmup_config.get("min_bars", 24)
        self.warmup_max_wait_seconds = warmup_config.get("max_wait_seconds", 300)
        self.warmup_check_interval_seconds = warmup_config.get("check_interval_seconds", 30)

        # 形态失效放弃配置（P0-3）
        abandon_config = config.get("trading", {}).get("abandon", {})
        self.abandon_extreme_lookback = abandon_config.get("extreme_lookback", 20)

        # P1-1: 信号超时放弃配置
        self.abandon_timeout_bars = abandon_config.get("timeout_bars", 6)
        # P1-1: 信号首次触发时间跟踪 {symbol: {direction: first_trigger_time}}
        self._signal_timestamps: Dict[str, Dict[str, str]] = {}

        # P1-3: 资金费率逆转阈值
        self.abandon_funding_rate_reversal_threshold = abandon_config.get(
            "funding_rate_reversal_threshold", 0
        )

        # P1-10: 候选池扫描定时器
        self._candidate_scan_task: Optional[asyncio.Task] = None  # 候选池扫描定时器任务

        # P2-3: 加仓配置
        add_pos_config = config.get("trading", {}).get("add_position", {})
        self.add_position_enabled = False  # 加仓尚无合并仓位预算，禁止绕过新仓限制
        self.add_position_profit_threshold = add_pos_config.get("profit_threshold", 0.05)
        self.add_position_size_ratio = add_pos_config.get("size_ratio", 0.5)
        self.add_position_max_times = add_pos_config.get("max_times", 1)

        # P2-3: 加仓计数 {symbol: {direction: count}}
        self._add_position_count: Dict[str, Dict[str, int]] = {}

        # P2-4: 通知事件配置
        notif_config = config.get("notification", {})
        self._notif_events = notif_config.get("events", {})
        self._notif_enabled = notif_config.get("enabled", True)

        # FR-03/FR-04: 保护单管理相关开关（从配置读取，禁止硬编码）
        hrs_trading_config = config.get("trading", {})
        entry_switch_config = hrs_trading_config.get("entry", {})
        self._reject_on_exchange_position = entry_switch_config.get(
            "reject_on_exchange_position", True
        )
        # 2026-08-20：HRS 与其他策略共用账户，对非本策略持仓一律仅告警、不接管（无配置开关）

        # 持仓检测阈值（从配置读取，禁止硬编码）
        position_detection_config = hrs_trading_config.get("position_detection", {})
        self._zero_qty_threshold = position_detection_config.get("zero_qty_threshold", 0.0001)
        self._tp1_filled_ratio = position_detection_config.get("tp1_filled_ratio", 0.9)
        # 交易所持仓量查询的轻量重试（从配置读取，禁止硬编码）：
        # 瞬时取数失败时重试，避免因一次抖动就跳过整轮监控/补单
        self._position_query_max_retries = position_detection_config.get("query_max_retries", 1)
        self._position_query_retry_delay = position_detection_config.get("query_retry_delay_seconds", 1.0)

        # ATR 配置：重新计算所需最少 K 线数（从配置读取，禁止硬编码）
        self._atr_min_recalc_klines = config.get("atr", {}).get("min_recalc_klines", 15)

        # P2-5: 策略启停控制
        self._paused: bool = False

        # 资金分配管理器（方案 D：运行时读 DB 为主来源，config 为兜底；保证金口径）
        # 注意：self.db 由 set_database 在 __init__ 之后注入，故此处仅传 strategy_id，
        # DB 在 initialize() 中通过 bind_database 延迟绑定
        config_dir = os.path.dirname(os.path.abspath(__file__))
        self.capital_mgr = CapitalManager(
            os.path.join(config_dir, "config.yaml"),
            strategy_id=self.strategy_name,
            require_current_allocation=True,
        )

        # 候选池为空时休眠配置
        pool_config = config.get("candidate_pool", {})
        sleep_config = pool_config.get("sleep_on_empty", {})
        self._sleep_on_empty_enabled = sleep_config.get("enabled", True)

        # 定期清理残留订单跟踪（Fix #2）
        self._last_orphan_cleanup: Optional[datetime] = None
        # 孤儿订单清理间隔（秒），从配置读取，默认3600（1小时）
        self._orphan_cleanup_interval_seconds = config.get("cycle", {}).get("orphan_cleanup_interval_seconds", 3600)

        # K线缓存清理跟踪（Fix #7）
        self._last_klines_trim: Optional[datetime] = None
        # K线缓存清理间隔（秒），默认3600（1小时）
        self._klines_trim_interval_seconds = config.get("cycle", {}).get("klines_trim_interval_seconds", 3600)

        # 时间止损重新分析配置（V2.8）
        time_stop_config = config.get("trading", {}).get("time_stop", {})
        reanalyze_config = time_stop_config.get("reanalyze", {})
        self._time_stop_reanalyze_enabled = reanalyze_config.get("enabled", True)
        self._time_stop_hold_threshold = reanalyze_config.get("hold_threshold", 4.0)
        self._time_stop_extend_hours = reanalyze_config.get("extend_hours", 24)

        logger.info(
            "HRS策略初始化",
            strategy_name=self.strategy_name,
            check_interval=self.check_interval,
        )

    async def initialize(self) -> None:
        """初始化策略资源"""
        logger.info("开始初始化HRS策略资源")

        if not self.binance_client:
            raise ValueError("币安客户端未设置")
        if not self.kline_service:
            raise ValueError("K线服务未设置")
        if not self.notification_client:
            raise ValueError("通知客户端未设置")
        if not self.db:
            raise ValueError("数据库管理器未设置")

        # 快照写入必须由 main 注入独立最小权限连接；未配置时宁可停采，
        # 不得回退到持有交易库超级权限的主连接。

        # 延迟绑定 DB 到资金分配管理器（方案 D：DB 为月度分配额主来源）
        self.capital_mgr.bind_database(self.db, self.strategy_name)

        # 组合级熔断器（池=hrs 候选池；enabled=false 时置 None，不拦截任何开仓）
        cb_cfg = load_circuit_breaker_config()
        self._market_guard_config = cb_cfg if cb_cfg.get('enabled') else None
        if cb_cfg.get("enabled"):
            self.circuit_breaker = CircuitBreaker(cb_cfg, self.db, pool="hrs")
        else:
            self.circuit_breaker = None

        # 初始化各模块
        self.market_data = MarketDataProvider(self.binance_client, self.kline_service, self.config)
        if os.getenv('HRS_EVIDENCE_CAPTURE_ENABLED') == '1':
            repository = getattr(self, 'snapshot_repository', None)
            if repository is None:
                raise RuntimeError('HRS evidence requires independent snapshot writer credentials')
            await repository.db.fetch_all('SELECT evidence_id FROM hrs.hrs_decision_evidence LIMIT 0')
            self.decision_recorder = DecisionRecorder(repository.db)
            self.decision_recorder.attach_public_transport(self.binance_client)
            self.decision_recorder.attach_market_provider(self.market_data)
        self.candidate_pool = CandidatePool(self.config, self.market_data, self.db)
        self.scoring_engine = ScoringEngine(self.config)
        self.pattern_recognizer = PatternRecognizer(self.config)
        self.position_manager = PositionManager(self.config, self.binance_client, db=self.db)
        self.trading_executor = TradingExecutor(
            self.config, self.binance_client, self.db, self.notification_client,
            self.position_manager,
            should_notify_callback=self._should_notify,
        )
        self.trading_executor.persist_fill = self._persist_entry_before_protection
        self.trading_executor.decision_recorder = getattr(self, 'decision_recorder', None)
        if getattr(self, 'decision_recorder', None) is not None:
            self.decision_recorder.context_provider = lambda: capture_scan_financial_context(self)
        # P1-8: 传入通知回调，使风控模块能在暂停/熔断时发送通知
        self.risk_manager = RiskManager(
            self.config,
            notification_callback=self._send_risk_notification,
            should_notify_callback=self._should_notify,
        )

        # 初始化数据库表
        await self._ensure_db_schema()

        # 恢复状态
        await self._restore_state()

        # P1-4: 启动时恢复未触发订单
        await self._restore_orders()

        # 启动后补单：为所有持仓补充缺失的止损止盈条件单
        await self._replenish_all_positions()

        # P1-10: 启动候选池扫描定时器（asyncio 版本）
        self._start_candidate_scan_timer()

        logger.info("HRS策略资源初始化完成")

    # ------------------------------------------------------------------
    # B4 (D4/D5): 市值来源感知的公共获取方法（开仓侧 vs 退出侧分口径）
    # ------------------------------------------------------------------

    async def _fetch_market_cap_ratio(
        self,
        symbol: str,
        oi_usd: float,
        volume_24h_usd: float,
        require_true_for_entry: bool,
    ) -> Tuple[float, bool, str, float]:
        """
        B4 公共方法：获取 OI/市值比 + 来源信息，消除三处同构代码。

        Args:
            symbol: 交易对
            oi_usd: OI 美元价值
            volume_24h_usd: 24h 成交额（兼容接口保留）
            require_true_for_entry: True=开仓侧（D4），只接受真实市值；
                                    False=退出侧（D5），代理/缺失不阻断
        Returns:
            (oi_market_cap_ratio, has_market_cap_for_scoring, source, market_cap_value)
            - oi_market_cap_ratio: 代理/缺失时为 0.0（开仓侧）或真实代理值（退出侧）
            - has_market_cap_for_scoring: 传给 scoring_engine 的 has_market_cap 参数
              （开仓侧只认真实来源；退出侧不管来源，有值就是 True）
            - source: "coingecko" / "cache_hit" / "oi_proxy" / "missing"
            - market_cap_value: 原始市值数值（代理值或真实值；供 result dict 落盘）
        """
        cap_prov = await self.market_data.get_market_cap_provenance(
            symbol, oi_usd, volume_24h_usd,
        )
        is_true = cap_prov.source in ("coingecko", "coinmarketcap", "cache_hit")

        if require_true_for_entry:
            # 开仓侧（D4）：只用真实市值
            if is_true and cap_prov.value > 0 and oi_usd > 0:
                return oi_usd / cap_prov.value, True, cap_prov.source, cap_prov.value
            # 代理/缺失 → has_market_cap=False，让 scoring_engine 走 contract fallback
            return 0.0, False, cap_prov.source, cap_prov.value

        # 退出侧（D5）：代理值也允许（has_market_cap=True），不阻断保护/减仓
        if cap_prov.value > 0 and oi_usd > 0:
            return oi_usd / cap_prov.value, True, cap_prov.source, cap_prov.value
        return 0.0, False, cap_prov.source, cap_prov.value

    # ------------------------------------------------------------------
    # B1 (D1): 24h / 1h 价格变化计算（公共 helper，禁止各处重复实现）
    # ------------------------------------------------------------------

    def _calc_price_change_24h(
        self,
        klines: List[Dict[str, Any]],
        decision_time_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        B1 (D1): 计算 24h 价格涨跌幅（百分比数值，20 表示 20%）

        口径（D1 已拍板）：基于整点已收盘 K 线（间隔由 self.kline_interval 决定），
            value = (close(t) / close(t-24h) - 1) * 100
        所需根数 = round(24h / interval) + 1（首根为基准、末根为当前；
            1h→25、4h→7、1d→2）。不足、缺口、基准价异常、末根未收盘一律判不可用。

        Args:
            klines: K 线列表（按时间升序，含 open_time / close）
            decision_time_ms: 决策时刻（毫秒）；None 时取当前时刻

        Returns:
            {
                "available": bool,      # 是否可用（True 才可判定 EMM/极端行情）
                "value": float|None,    # 百分比数值（无法计算时为 None）
                "reason": str,          # 不可用原因（available=True 时为 ""）
                "base_close": float,    # close(t-24h)
                "current_close": float, # close(t)
                "num_klines": int,      # 传入的 K 线根数
            }
        """
        result: Dict[str, Any] = {
            "available": False,
            "value": None,
            "reason": "",
            "base_close": 0.0,
            "current_close": 0.0,
            "num_klines": len(klines) if klines else 0,
        }
        if not klines:
            result["reason"] = "K线缺失"
            return result

        # 先取 interval_ms：既用于推导窗口所需根数，也用于后续连续性/末根校验
        interval_ms = KLINE_INTERVAL_MS.get(self.kline_interval, 3600000)
        if interval_ms <= 0:
            result["reason"] = (
                f"K线间隔无效（interval={self.kline_interval!r}）"
            )
            return result

        # 1) 根数门槛：所需根数 = round(24h / interval) + 1
        required = int(round(_PRICE_CHANGE_WINDOW_MS / interval_ms)) + 1
        if len(klines) < required:
            result["reason"] = (
                f"K线不足（需 {required} 根，实际 {len(klines)} 根）"
            )
            return result

        window = klines[-required:]

        # 2) 连续性：取末 required 根，逐根校验 open_time 等间隔（缺根即缺口）
        reason = self._validate_kline_continuity(window, interval_ms)
        if reason:
            result["reason"] = reason
            return result

        # 3) 末根必须已收盘：决策时刻需 ≥ 末根开盘 + 一个周期
        reason = self._validate_last_kline_closed(window, interval_ms, decision_time_ms)
        if reason:
            result["reason"] = reason
            return result

        # 4) 基准价有效性
        base_close = float(window[0].get("close", 0) or 0)
        current_close = float(window[-1].get("close", 0) or 0)
        result["base_close"] = base_close
        result["current_close"] = current_close
        if base_close <= 0:
            result["reason"] = "基准价为零/非正，无法计算涨跌幅"
            return result

        result["available"] = True
        result["value"] = (current_close / base_close - 1) * 100
        return result

    def _validate_kline_continuity(
        self, window: List[Dict[str, Any]], interval_ms: int
    ) -> Optional[str]:
        """
        B1 (D1): 校验 K 线窗口是否等间隔连续（缺根即缺口）

        Args:
            window: 待校验的 K 线窗口（按时间升序，含 open_time）
            interval_ms: 期望的 K 线间隔（毫秒）

        Returns:
            校验通过返回 None；否则返回中文原因字符串
        """
        for i in range(1, len(window)):
            prev_ot = window[i - 1].get("open_time", 0)
            cur_ot = window[i].get("open_time", 0)
            if cur_ot - prev_ot != interval_ms:
                return (
                    f"K线存在缺口/时间不连续（第 {i} 根间隔 {cur_ot - prev_ot}ms，"
                    f"期望 {interval_ms}ms）"
                )
        return None

    def _validate_last_kline_closed(
        self,
        window: List[Dict[str, Any]],
        interval_ms: int,
        decision_time_ms: Optional[int],
    ) -> Optional[str]:
        """
        B1 (D1): 校验窗口末根 K 线是否已收盘

        Args:
            window: K 线窗口（按时间升序，含 open_time）
            interval_ms: K 线间隔（毫秒）
            decision_time_ms: 决策时刻（毫秒）；None 时取当前时刻

        Returns:
            已收盘返回 None；否则返回中文原因字符串
        """
        last_open_time = window[-1].get("open_time", 0)
        now_ms = decision_time_ms if decision_time_ms is not None else int(
            datetime.now(timezone.utc).timestamp() * 1000
        )
        if now_ms < last_open_time + interval_ms:
            return "末根K线未收盘（决策时刻早于其收盘时间），拒绝使用形成中K线"
        return None

    def _calc_price_change_1h(self, klines: List[Dict[str, Any]]) -> Optional[float]:
        """
        计算最近 1 小时价格变化（小数形式，0.05 表示 +5%）

        供组合级熔断单币轨与 LV-RM 信号共用（B1/B2 抽取的公共 helper，禁止重复实现）。
        K 线不足 2 根或前一根收盘价非正时返回 None（调用方按缺失 fail-open 处理）。

        Args:
            klines: 1h K 线列表（按时间升序）

        Returns:
            小数形式的 1h 涨跌幅；不可计算时返回 None
        """
        if not klines or len(klines) < 2:
            return None
        price_1h_ago = float(klines[-2].get("close", 0) or 0)
        current_price = float(klines[-1].get("close", 0) or 0)
        if price_1h_ago <= 0:
            return None
        return (current_price - price_1h_ago) / price_1h_ago

    def _is_shadow_entry_mode(self, entry_mode: str, signal_origin: Optional[str] = None) -> bool:
        return is_shadow_entry_mode(self.config, entry_mode, signal_origin)

    async def _prepare_decision_klines(self, symbol):
        original_1h = copy.deepcopy(self._klines_cache.get(symbol, []))
        original_4h = copy.deepcopy(self._klines_4h_cache.get(symbol, []))
        try:
            prepared = await self.market_data.prepare_decision_klines(
                symbol, original_1h, original_4h, decision_at=datetime.now(timezone.utc))
        except KlineHistoryUnavailable as exc:
            await record_stage(self, 'kline_repair', {'receipt': exc.receipt,
                'input_klines_1h': original_1h, 'input_klines_4h': original_4h}, symbol=symbol)
            raise
        await record_stage(self, 'kline_repair', {'receipt': prepared.receipt,
            'input_klines_1h': original_1h, 'input_klines_4h': original_4h}, symbol=symbol)
        # The scoring view is separate from caches updated by background work.
        self._klines_cache[symbol] = copy.deepcopy(prepared.klines_1h)
        self._klines_4h_cache[symbol] = copy.deepcopy(prepared.klines_4h)
        return prepared.klines_1h, prepared.klines_4h

    @capture_analysis
    async def analyze(self, symbol: str) -> Dict[str, Any]:
        """
        分析单个币种的做空和做多机会

        Args:
            symbol: 交易对

        Returns:
            分析结果
        """
        result = {"symbol": symbol, "short": None, "long": None}
        audit_inputs = None

        try:
            klines, klines_4h = await self._prepare_decision_klines(symbol)
            audit_inputs = {'klines_1h': klines, 'klines_4h': klines_4h}

            current_close = float(klines[-1].get("close", 0))
            # P0-4: 资金费率时间对齐，使用K线收盘时间（open_time + 1h）而非开盘时间
            current_open_time = klines[-1].get("open_time", 0)
            # K线收盘时间（毫秒）
            kline_interval_ms = KLINE_INTERVAL_MS.get(self.kline_interval, 3600000)
            current_close_time = current_open_time + kline_interval_ms

            # B1 (D1): 24h 涨跌幅（百分比数值，20 表示 20%），供 EMM/半EMM 判定
            # 与极端行情加分使用；不可用时传 None，EMM 不触发（fail-closed）
            pc24_result = self._calc_price_change_24h(klines)
            price_change_24h = pc24_result["value"] if pc24_result["available"] else None
            if not pc24_result["available"]:
                logger.debug(
                    "price_change_24h 不可用，EMM/极端行情加法不触发",
                    symbol=symbol,
                    reason=pc24_result["reason"],
                )

            # 获取OI和资金费率
            oi_usd = await self.market_data.get_oi_usd(symbol)
            # P0-4: 传入K线收盘时间，确保与资金费率结算周期对齐
            funding_rate = await self.market_data.get_funding_rate(symbol, at_time=current_close_time)
            volume_24h = await self.market_data.get_24h_volume(symbol)

            # B4 (D4): 开仓侧只用真实市值（require_true_for_entry=True）
            # 代理/缺失时 has_market_cap=False，scoring_engine 走 contract fallback，
            # 其他因子（资金费率/形态/EMA20）仍可触发入场
            (
                oi_market_cap_ratio,
                has_market_cap,
                _mc_source,
                market_cap,
            ) = await self._fetch_market_cap_ratio(
                symbol, oi_usd, volume_24h, require_true_for_entry=True,
            )
            if _mc_source in ("oi_proxy", "missing"):
                logger.debug(
                    "开仓侧市值来源不合格，contract 因子走 fallback",
                    symbol=symbol, source=_mc_source,
                )

            directions = []
            if symbol in self.candidate_pool.get_short_candidates():
                directions.append('short')
            if symbol in self.candidate_pool.get_long_candidates():
                directions.append('long')
            analysis_config = dict(self.config)
            analysis_config['kline'] = dict(self.config.get('kline', {}), min_klines_for_analysis=self.min_klines)
            result = analyze_standard(
                symbol=symbol, klines_1h=klines, klines_4h=klines_4h,
                oi_market_cap_ratio=oi_market_cap_ratio, funding_rate=funding_rate,
                has_market_cap=has_market_cap, directions=directions,
                decision_at=datetime.now(timezone.utc), config=analysis_config,
                scoring_engine=self.scoring_engine, pattern_recognizer=self.pattern_recognizer,
            )
            for direction in directions:
                result[direction].update(oi_usd=oi_usd, market_cap=market_cap)
            result['_audit_market'] = dict(oi_usd=oi_usd, funding_rate=funding_rate,
                volume_24h=volume_24h, market_cap=market_cap, market_cap_source=_mc_source,
                has_market_cap=has_market_cap)

            return result

        except KlineHistoryUnavailable as exc:
            logger.warning('HRS 分析数据未就绪', symbol=symbol, reason=exc.reason)
            result.update(skip=True, reason=exc.reason)
            return result
        except Exception as e:
            logger.error("分析失败", symbol=symbol, error=str(e))
            result["error"] = str(e)
            return result
        finally:
            if audit_inputs is not None:
                result["_audit_input_klines"] = audit_inputs

    def _calc_current_total_margin(self) -> float:
        """
        统计 HRS 策略当前全部持仓的占用保证金（统一保证金口径，R3）

        单仓保证金 = |数量| × 入场价 × contractSize / 杠杆（杠杆从 executor 配置读取，禁止硬编码）。
        USDT 本位永续合约 contractSize=1；多空仓位统一取绝对值，避免多空相互抵消导致占用被低估。
        口径由 shared.position_baseline.calc_occupied_margin 唯一实现。

        Returns:
            float: 当前总占用保证金（USDT）
        """
        leverage = self.trading_executor.leverage
        records = []
        for _, pos_data in self.position_manager.get_all_positions().items():
            pos_qty = abs(float(pos_data.get("remaining_quantity", pos_data.get("entry_quantity", pos_data.get("quantity", 0))) or 0))
            pos_price = float(pos_data.get("entry_price", 0) or 0)
            if pos_qty <= 0 or pos_price <= 0:
                continue
            # contractSize=1：USDT 本位永续合约
            records.append({"positionAmt": pos_qty, "markPrice": pos_price, "contractSize": 1.0})
        return calc_occupied_margin(records, leverage)

    @capture_signal
    async def execute_signal(self, signal: Dict[str, Any]) -> bool:
        """
        执行交易信号

        在进场前执行以下检查：
        - P1-2: 流动性降级检查（OI二次确认）
        - P1-3: 资金费率逆转检查

        Args:
            signal: 交易信号

        Returns:
            是否执行成功
        """
        try:
            signal['_audit_stage'] = 'evidence_precheck'
            recorder = getattr(self, 'decision_recorder', None)
            if recorder is not None and recorder.failed:
                logger.warning('HRS 决策证据未完整保存，拒绝新增风险')
                return False
            symbol = signal.get("symbol")
            direction = signal.get("direction")
            score = signal.get("score", 0)
            current_price = signal.get("current_price", 0)
            klines = signal.get("klines", [])
            # V2.4: 获取入场模式
            entry_mode = signal.get("entry_mode", "standard")

            # 刷新当前价格：使用实时 ticker 价格替代 K线收盘价，避免限价单因价格过时无法成交
            try:
                ticker = await self.binance_client.get_ticker(symbol)
                live_price = float(ticker.get("lastPrice", 0))
                if live_price > 0:
                    current_price = live_price
            except Exception as e:
                logger.warning("获取实时价格失败，使用K线收盘价", symbol=symbol, error=str(e))

            if not symbol or not direction:
                return False

            # ===== R1: 执行模式影子闸门（前置入口版）=====
            # 影子判定在任何风控/熔断/加仓/下单之前完成，彻底阻断：
            # - 绝不让 shadow 信号误触发 _handle_add_position 真实加仓
            # - 绝不让 shadow 信号计算仓位/资金/下单（省资源 + 防幻觉）
            # 闸门仅标记 shadow_blocked=True + return True，不落单。
            # R1: 补 signal_origin 入参，让 lv_rm 正确区分 empty_pool vs nonempty_pool
            if self._is_shadow_entry_mode(entry_mode, signal.get("signal_origin")):
                logger.info(
                    "影子模式：入口处短路，不下单不加仓",
                    symbol=symbol,
                    direction=direction,
                    entry_mode=entry_mode,
                    reason="execution_mode=shadow",
                )
                signal["shadow_blocked"] = True
                return True

            if getattr(self, "_pending_close_pnl", set()):
                signal['skip_reason'] = '平仓盈亏待确认，暂缓新增风险'
                return False
            if not await entry_allowed(self, 'hrs', stage='analysis'):
                signal['skip_reason'] = 'HRS entry risk policy blocks new positions'
                return False

            # 组合级熔断闸门：开仓决策前统一否决性拦截（含 LV-RM 等所有信号来源）
            # 组合级独立生效（与单币涨幅无关）；单币涨幅缺失时仅单币级 fail-open（guard 内处理）
            # HRS 整点执行时 T 时刻指数尚未生成（03 分才写），与预过滤一致读 T-1 指数
            if self.circuit_breaker is not None:
                index_hour = floor_index_hour() - timedelta(hours=1)
                pool_index = await self.circuit_breaker.load_index(index_hour)
                pool_index_12h = await self.circuit_breaker.load_index_12h(index_hour)
                await record_stage(self, 'entry_stage_inputs', {
                    'stage': 'pool_circuit', 'index_hour': index_hour,
                    'pool_index': pool_index, 'pool_index_12h': pool_index_12h,
                }, symbol=symbol)
                allow, level = self.circuit_breaker.guard(
                    direction, symbol, signal.get("price_change_1h"), pool_index, pool_index_12h
                )
                if not allow:
                    logger.info(
                        "组合级熔断拦截开仓",
                        symbol=symbol,
                        direction=direction,
                        level=level,
                        pool_index=pool_index,
                        pool_index_12h=pool_index_12h,
                    )
                    return False

            if await self.trading_executor.timeout_recovery.pending():
                logger.warning("存在待核对的超时开仓，暂缓新增风险")
                return False

            signal['_audit_stage'] = 'legacy_risk_gate'
            # 风控检查
            if not self.risk_manager.can_open_position(direction):
                return False

            if self.risk_manager.is_blacklisted(symbol):
                return False

            # 检查是否已有同币种持仓
            if self.position_manager.has_position(symbol):
                # P2-3: 已有持仓，检查是否满足加仓条件
                if self.add_position_enabled:
                    add_result = await self._handle_add_position(
                        symbol, direction, score, current_price, klines
                    )
                    if add_result:
                        return True
                logger.info("该币种已有持仓，跳过", symbol=symbol)
                return False

            # FR-03: 开仓前核对交易所实际持仓（受 reject_on_exchange_position 开关控制）
            if self._reject_on_exchange_position and not await self._check_exchange_position_allows_entry(
                symbol, direction
            ):
                return False

            signal['_audit_stage'] = 'pre_entry_oi'
            # P1-2: 进场前OI二次确认（流动性降级放弃）
            if not await self._check_oi_before_entry(symbol, direction):
                return False

            signal['_audit_stage'] = 'pre_entry_funding'
            # P1-3: 进场前资金费率方向检查（费率逆转放弃）
            if not await self._check_funding_rate_before_entry(symbol, direction):
                return False

            # 计算ATR
            atr = await self.trading_executor.calculate_atr(symbol, klines)

            # 获取账户余额
            account_info = await self.binance_client.get_account_info()
            balance = float(account_info.get("totalMarginBalance", 0))

            # 使用与实际保护单相同的模式参数计算预设止损。
            tick_size, _ = await self.trading_executor._get_symbol_precision(symbol)
            params = self.trading_executor._get_lv_rm_params(entry_mode)
            stop_loss_price = self.trading_executor._calc_sl_price(
                direction, current_price, atr, tick_size, params
            )
            tp_prices = tuple(self.trading_executor._calc_tp_price(
                direction, role, current_price, atr, tick_size, params
            ) for role in ('tp1', 'tp2'))
            current_total_margin = self._calc_current_total_margin()
            signal['_audit_stage'] = 'entry_risk_budget'
            risk_decision = await self._size_entry_with_hrs_budget(
                symbol=symbol, direction=direction, entry_price=current_price,
                stop_price=stop_loss_price, occupied_margin=current_total_margin,
                take_profit_ratios=(
                    params["target1_close_percent"], params["target2_close_percent"]
                ),
                take_profit_prices=tp_prices,
                account_equity=balance,
            )
            await record_stage(self, 'entry_budget_assessment', {
                'decision': risk_decision, 'entry_price': current_price, 'stop_price': stop_loss_price,
                'take_profit_prices': tp_prices, 'account_equity': balance,
                'occupied_margin': current_total_margin, 'entry_mode': entry_mode,
            }, symbol=symbol)
            if not risk_decision.allowed:
                signal['_audit_denial'] = risk_decision.reason
                logger.warning("HRS 单笔风险预算拒绝开仓", symbol=symbol,
                               reason=risk_decision.reason,
                               risk_limit=str(risk_decision.risk_limit))
                return False
            quantity = float(risk_decision.quantity)

            # 开仓前检查：总持仓保证金不超过生效限额
            # 口径统一为保证金（R3）：允许开仓 ⟺ 当前占用 + 新开仓保证金 ≤ 生效限额
            # 生效限额由 CapitalManager 统一解析（DB 月度分配额 → config → 静态兜底）
            # contractSize=1：USDT 本位永续合约，统一走 calc_position_margin
            new_margin = calc_position_margin(
                quantity, current_price, 1.0, self.trading_executor.leverage
            )
            allowed, reject_reason = await self.capital_mgr.can_open_within_limit(
                current_total_margin, new_margin
            )
            if not allowed:
                logger.warning(
                    "总持仓保证金超限，跳过开仓",
                    symbol=symbol,
                    current_margin=round(current_total_margin, 2),
                    new_margin=round(new_margin, 2),
                    reason=reject_reason,
                )
                return False

            # V2.8-FIX3: 总持仓保证金比例上限检查（从文件动态读取，支持月度资金分配自动更新）
            # 直接从 config.yaml 读取最新值，确保每月分配更新后立即生效
            _total_ratio_cap = None
            try:
                _config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.yaml")
                import yaml
                with open(_config_path, "r") as _f:
                    _file_config = yaml.safe_load(_f)
                _total_ratio_cap = _file_config.get("position_sizing", {}).get("total", {}).get("account_ratio_cap")
            except Exception:
                _total_ratio_cap = self.config.get("position_sizing", {}).get("total", {}).get("account_ratio_cap")
            if _total_ratio_cap is not None:
                max_total_margin = balance * _total_ratio_cap
                if current_total_margin + new_margin > max_total_margin + 0.001:  # 浮点容差
                    logger.warning(
                        "总持仓保证金超限，跳过开仓",
                        symbol=symbol,
                        current_margin=round(current_total_margin, 2),
                        new_margin=round(new_margin, 2),
                        total_margin=round(current_total_margin + new_margin, 2),
                        max_total_margin=round(max_total_margin, 2),
                        ratio=_total_ratio_cap,
                    )
                    return False

            # 影子闸门已在 execute_signal 入口处前置（L747-762），此处不再重复判定。

            risk_decision = await self._reserve_hrs_entry(
                signal, risk_decision, current_price, balance)
            if risk_decision is None:
                return False
            signal['_risk_client_order_id'] = risk_decision.client_order_id
            await record_stage(self, 'entry_budget_reserved', {
                'decision': risk_decision, 'entry_price': current_price, 'stop_price': stop_loss_price,
                'take_profit_prices': tp_prices, 'account_equity': balance,
                'occupied_margin': current_total_margin, 'entry_mode': entry_mode,
            }, symbol=symbol)

            # 执行开仓（FR-01: 返回 OpenResult，分离「成交」与「保护单完整性」信号）
            result: Optional[OpenResult] = None
            if direction == "short":
                result = await self.trading_executor.execute_short(
                    symbol=symbol,
                    entry_price=current_price,
                    atr=atr,
                    quantity=risk_decision.quantity,
                    score=score,
                    entry_mode=entry_mode,
                    risk_decision=risk_decision,
                )
            else:
                result = await self.trading_executor.execute_long(
                    symbol=symbol,
                    entry_price=current_price,
                    atr=atr,
                    quantity=risk_decision.quantity,
                    score=score,
                    entry_mode=entry_mode,
                    risk_decision=risk_decision,
                )

            if result.order_filled:
                # B6a: 零成交不建档，杜绝幽灵持仓
                if result.filled_quantity <= 0:
                    logger.warning(
                        "开仓标记为已成交但实际成交量为零，跳过建档",
                        symbol=symbol, direction=direction,
                    )
                    return False

                # B6a: entry_price 优先用真实成交均价；None 时回退信号价并告警
                actual_entry_price: float
                if result.avg_fill_price is not None and result.avg_fill_price > 0:
                    actual_entry_price = result.avg_fill_price
                else:
                    actual_entry_price = current_price
                    logger.warning(
                        "成交均价未知，暂以信号价登记（非真实成交均价）",
                        symbol=symbol, direction=direction,
                        fallback_price=current_price,
                        filled_quantity=result.filled_quantity,
                    )

                # 记录持仓（B5：带上入场模式，供时间止损按模式选择持仓时限；
                # B6a：quantity 用真实成交量，entry_price 用真实成交均价）
                position = self.position_manager.get_position(symbol)
                if not position:
                    await self._persist_entry_before_protection(
                        symbol, direction, actual_entry_price, result.filled_quantity, atr,
                        entry_mode, stop_loss_price, f"hrs:{symbol}:{result.order['orderId']}", risk_decision.exit_ratios,
                        exit_plan={'version': 1, 'reference_price': current_price, 'atr': atr, 'params': params})
                    position = self.position_manager.get_position(symbol)
                if result.order.get("recovery_key") and result.protection_complete:
                    await self._persist_position_row(symbol, position, int(datetime.now(timezone.utc).timestamp() * 1000))
                    await self.trading_executor.timeout_recovery.finish(result.order["recovery_key"])

                # 记录风控
                self.risk_manager.record_open(direction)

                # 保存状态
                await self._save_state()

                # FR-01: 保护单不完整 → 立即补单并异常告警
                if not result.protection_complete:
                    await self._replenish_single_position(symbol)
                    await self._send_anomaly_alert(
                        f"HRS开仓保护单不完整：{symbol} {direction} 失败角色={result.failed_roles}"
                    )

                logger.info("开仓成功", symbol=symbol, direction=direction)
                return True

            return False

        except Exception as e:
            logger.error("执行信号失败", error=str(e))
            return False

    async def _reserve_hrs_entry(
        self, signal: Dict[str, Any], decision: RiskDecision,
        entry_price: float, equity: float,
    ) -> Optional[RiskDecision]:
        """Bind one HRS order to a durable risk reservation and symbol claim."""
        from shared.entry_risk_policy import RiskPolicyStore, SizedEntry, ScopedRiskSnapshot, EntryDenied
        from .entry_occupancy import SLOT_SCOPE, capture_hrs_slot_inputs
        symbol = signal.get('symbol')
        identity = signal.get('signal_id')
        if not isinstance(identity, int) or identity <= 0 or not symbol:
            logger.warning('HRS 信号缺持久身份，拒绝下单', symbol=symbol)
            return None
        recorder = getattr(self, 'decision_recorder', None)
        if recorder is not None and recorder.failed:
            signal['_audit_denial'] = 'decision_evidence_incomplete'
            return None
        from .entry_capture import VERSION
        slot = getattr(self.binance_client, 'entry_capture_slot', None)
        if not isinstance(slot, str) or not slot.strip() or signal.get('direction') not in ('long', 'short'):
            logger.warning('HRS entry protocol identity missing', symbol=symbol)
            return None
        store = RiskPolicyStore(self.db)
        try:
            await store.reconcile('hrs', self.binance_client)
            from .risk_budget import FLOOR
            from .margin_budget import ALL_ACCOUNT,HRS_OWNED,policy_margin_scope,account_cash_fields,validate_cash_fields,validate_cash_observation,exact
            margin_scope=policy_margin_scope(await store.policy('hrs')) if decision.budget_version==FLOOR else ALL_ACCOUNT
            raw_claims = decode_claim_evidence(await self.db.fetch_all(
                CLAIM_EVIDENCE_SELECT + ' WHERE c.symbol=$1', symbol))
            await record_stage(self, 'entry_stage_inputs', {'stage': 'claims', 'claims': raw_claims, 'claim_source_format': 'postgresql_to_jsonb_v1'}, symbol=symbol)
            claim = await try_claim_symbol(self.db, symbol, 'hrs',
                                           intent_id=f'hrs:{identity}')
            if not claim.get('claimed') or not claim.get('claim_id'):
                logger.warning('HRS 互斥占位失败，拒绝下单', symbol=symbol)
                return None
            reserved = False
            try:
                price = Decimal(str(entry_price))
                leverage = Decimal(str(self.trading_executor.leverage))
                quantity = decision.quantity
                sized = SizedEntry(quantity, quantity, price, leverage,
                                   quantity * price / leverage,
                                   decision.worst_loss, decision.worst_loss,
                                   decision.exit_ratios)
                async def snapshot():
                    # Fresh actual account GET is part of the independent receipt;
                    # the earlier planning equity never supplies free margin.
                    cash_observed_at=datetime.now(timezone.utc) if margin_scope==HRS_OWNED else None
                    account = await self.binance_client.get_account_info() if margin_scope==HRS_OWNED else None
                    snapshot_equity=exact(account.get('totalMarginBalance')) if margin_scope==HRS_OWNED else Decimal(str(equity))
                    positions = await self.binance_client.get_position()
                    if not isinstance(positions, list):
                        raise ValueError('exchange position inventory unavailable')
                    independent = await self.binance_client.get_um_account_positions()
                    local = self.position_manager.get_all_positions()
                    slot_inputs = capture_hrs_slot_inputs(inventory=positions, independent=independent,
                        local=local, observed_at=datetime.now(timezone.utc))
                    inventory_payload = dict(stage='reservation_inventory', exchange_positions=positions,
                        slot_scope=SLOT_SCOPE, slot_inputs=slot_inputs)
                    from .risk_budget import FLOOR
                    financial_receipt = None
                    if decision.budget_version == FLOOR:
                        inventory_payload.update(account_id=store.account,signal_id=str(identity),
                            account_equity=snapshot_equity,effective_allocation=decision.effective_allocation)
                        if margin_scope==HRS_OWNED:
                            inventory_payload.update(hrs_margin_scope=margin_scope,account_cash_observed_at=cash_observed_at,
                                **account_cash_fields(account,getattr(self.binance_client,'use_unified_account',False)))
                            validate_cash_fields(inventory_payload)
                            validate_cash_observation(inventory_payload,checked_at=datetime.now(timezone.utc),
                                observed_at=slot_inputs['observed_at'])
                        financial_receipt = await record_reservation_inventory(self,inventory_payload,symbol=symbol)
                    else:
                        await record_stage(self,'entry_stage_inputs',inventory_payload,symbol=symbol)
                    holdings = Decimal(0)
                    for pos in positions:
                        amount = Decimal(str(pos['positionAmt']))
                        if amount == 0:
                            continue
                        mark = Decimal(str(pos['markPrice']))
                        lev = Decimal(str(pos['leverage']))
                        if not all(x.is_finite() and x > 0 for x in (abs(amount), mark, lev)):
                            raise ValueError('exchange position exposure invalid')
                        holdings += abs(amount) * mark / lev
                    return ScopedRiskSnapshot(account_margin=holdings, equity=snapshot_equity,
                        allocation=decision.effective_allocation,
                        max_slots=self.config.get('trading', {}).get('max_positions', 3),
                        slot_scope=SLOT_SCOPE, slot_evidence=slot_inputs, financial_receipt=financial_receipt)
                geometry = {'signal_id': identity,
                            'entry_side': 'BUY' if signal['direction'] == 'long' else 'SELL',
                            'entry_protocol_slot': slot, 'entry_protocol_version': VERSION,
                            'exit_ratios': [str(x) for x in decision.exit_ratios],
                            'entry_price': str(price), 'quantity': str(quantity)}
                from .risk_budget import FLOOR
                if margin_scope==HRS_OWNED:geometry['hrs_margin_scope']=margin_scope
                geometry.update(hrs_risk_budget_version=decision.budget_version,
                    hrs_budget_inputs=dict(decision.budget_inputs),
                    hrs_budget_decision=decision, hrs_budget_source='hrs_live_assessor_v1')
                client_id = await store.reserve('hrs', symbol, str(identity), sized,
                                                decision.policy_revision, snapshot,
                                                geometry=geometry)
                reserved = True
                audit = getattr(store, 'reservation_audit', None)
                if not isinstance(audit, dict) or audit.get('client_order_id') != client_id:
                    raise ValueError('reservation_audit_missing')
                await record_stage(self, 'entry_stage_inputs',
                    dict(stage='reservation_success', **audit), symbol=symbol)
                committed = audit.get('risk_decision') if decision.budget_version == FLOOR else decision
                if decision.budget_version == FLOOR and not isinstance(committed, RiskDecision):
                    raise ValueError('reservation_budget_decision_missing')
                return replace(committed, client_order_id=client_id)
            finally:
                if not reserved:
                    await release_claim(self.db, symbol, 'hrs', reason='reservation_failed')
        except EntryDenied as exc:
            await record_stage(self, 'entry_stage_inputs', {
                'stage': 'reservation_denial', 'reason_code': exc.reason_code,
                'reason': str(exc), 'risk_context': exc.context,
            }, symbol=symbol)
            signal['_audit_denial'] = exc.reason_code
            logger.info('HRS 风控拒绝开仓', symbol=symbol, reason=str(exc),
                        reason_code=exc.reason_code, risk_context=exc.context)
            return None
        except Exception as exc:
            logger.warning('HRS 风险预留失败，拒绝下单', symbol=symbol, error=str(exc))
            return None

    async def _size_entry_with_hrs_budget(
        self, *, symbol: str, direction: str, entry_price: float,
        stop_price: float, occupied_margin: float,
        take_profit_ratios: tuple = (0.30, 0.40),
        take_profit_prices: Optional[tuple] = None,
        account_equity: Optional[float] = None,
    ) -> RiskDecision:
        """Size a new entry from current HRS allocation and live symbol filters."""
        allocation, _ = await self.capital_mgr.get_effective_margin_limit()
        if allocation is None:
            return RiskDecision(False, "invalid_allocation")
        try:
            from shared.entry_risk_policy import RiskPolicyStore
            policy = await RiskPolicyStore(self.db).policy('hrs')
            from .risk_budget import policy_budget_version
            budget_version = policy_budget_version(policy)
            from .margin_budget import policy_margin_scope
            policy_margin_scope(policy)
            if policy['mode'] != 'reduced' or policy['allow_add']:
                return RiskDecision(False, 'risk_policy_not_reduced')
            equity = Decimal(str(account_equity))
            effective_allocation = min(
                Decimal(str(allocation)) * Decimal(str(policy['multiplier'])),
                equity * Decimal(str(policy['ratio_cap'])),
                Decimal(str(policy['entry_ceiling'])),
            )
            info = await self.binance_client.get_symbol_info(symbol)
            required = ("stepSize", "minQty", "minNotional")
            if any(info.get(key) is None for key in required):
                return RiskDecision(False, "exchange_filters_unavailable")
            risk_cfg = getattr(self, "config", {}).get("trading", {}).get("risk_budget", {})
            fee_rate = max(
                Decimal(str(getattr(self, "config", {}).get("trading", {}).get("fee_rate", 0))),
                Decimal(str(risk_cfg.get("fee_rate_pressure", "0.0005"))),
            )
            pressure_slippage = max(
                Decimal("0.02"),
                Decimal(str(risk_cfg.get("slippage_pressure", "0.02"))),
            )
            position_manager = getattr(self, "position_manager", None)
            if position_manager is None:
                return RiskDecision(False, "open_position_risk_unknown")
            existing_open_risk = calculate_open_position_risk(
                position_manager.get_all_positions(), fee_rate=fee_rate,
                pressure_slippage=pressure_slippage,
            )
            if existing_open_risk is None:
                return RiskDecision(False, "open_position_risk_unknown")
            drawdown = await RiskPolicyStore(self.db).hrs_drawdown_budget(
                fee_rate=fee_rate, pressure_slippage=pressure_slippage)
            decision = assess_entry(
                drawdown_risk_limit=Decimal(drawdown['risk_limit']),
                budget_version=budget_version,
                allocation=Decimal(str(allocation)),
                entry_price=Decimal(str(entry_price)), stop_price=Decimal(str(stop_price)),
                direction=direction, existing_open_risk=existing_open_risk,
                leverage=Decimal(str(self.trading_executor.leverage)),
                remaining_margin=effective_allocation - Decimal(str(occupied_margin)),
                qty_step=Decimal(str(info["stepSize"])),
                min_qty=Decimal(str(info["minQty"])),
                min_notional=Decimal(str(info["minNotional"])),
                fee_rate=fee_rate,
                pressure_slippage=pressure_slippage,
                single_risk_ratio=min(
                    Decimal("0.01"),
                    Decimal(str(risk_cfg.get("single_loss_ratio", "0.01"))),
                ),
                portfolio_risk_ratio=min(
                    Decimal("0.03"),
                    Decimal(str(risk_cfg.get("portfolio_loss_ratio", "0.03"))),
                ),
                take_profit_ratios=tuple(Decimal(str(ratio)) for ratio in take_profit_ratios),
                take_profit_prices=(tuple(Decimal(str(price)) for price in take_profit_prices)
                                    if take_profit_prices is not None else None),
            )
            return replace(decision, policy_revision=int(policy['revision']),
                           effective_allocation=effective_allocation)
        except (ValueError, TypeError, ArithmeticError) as exc:
            logger.warning("HRS 风险预算输入无效", symbol=symbol, error=str(exc))
            return RiskDecision(False, "invalid_risk_inputs")

    async def _persist_entry_before_protection(self, symbol, direction, price, quantity,
                                               atr, mode, stop, identity, exit_ratios=None, exit_plan=None):
        self.position_manager.add_position(symbol, direction, price, quantity, atr,
                                           entry_mode=mode, risk_stop_price=stop, exit_ratios=exit_ratios, exit_plan=exit_plan)
        position = self.position_manager.get_position(symbol)
        position["position_id"] = identity
        await self._persist_position_row(symbol, position, int(datetime.now(timezone.utc).timestamp() * 1000))

    async def _recover_timeout_entries(self):
        recovery = self.trading_executor.timeout_recovery
        for row in await recovery.pending():
            key = row["key"]
            try:
                data = json.loads(row["value"])
                symbol = data["symbol"]
                identity = f"hrs:{symbol}:{data['order_id']}"
                pos = self.position_manager.get_position(symbol)
                if pos and pos["position_id"] != identity:
                    raise ValueError("持仓归属冲突")
                if not pos:
                    order = await recovery.reconcile(key, data)
                    if not order:
                        continue
                    price = float(order["avgPrice"])
                    if price <= 0 or data["atr"] <= 0:
                        raise ValueError("恢复保护缺少入场价或 ATR")
                    self.position_manager.add_position(symbol, data["direction"], price,
                        float(order["executedQty"]), data["atr"], entry_mode=data["entry_mode"], exit_ratios=data.get("exit_ratios"))
                    pos = self.position_manager.get_position(symbol)
                    pos["position_id"] = identity
                if not pos.get("atr"):
                    pos["atr"] = data["atr"]
                await self._persist_position_row(symbol, pos, int(datetime.now(timezone.utc).timestamp() * 1000))
                result = await self._replenish_single_position(symbol)
                if not result or not result.success or not self.position_manager.has_algo_id(symbol, "sl"):
                    raise ValueError("恢复仓位止损待确认")
                await recovery.finish(key)
            except Exception as exc:
                logger.warning("超时订单保留待核对记录", key=key, error=str(exc))

    async def _wait_with_timeout_recovery(self, seconds):
        """在等待下一次扫描时继续核对待处理订单。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while self._running:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return
            await asyncio.sleep(min(remaining, 15))
            try:
                await self._recover_timeout_entries()
            except Exception as exc:
                logger.warning("待处理订单读取失败", error=str(exc))

    async def run(self) -> None:
        """运行策略主循环"""
        logger.info("HRS策略开始运行")
        self._running = True

        try:
            await self._recover_timeout_entries()
            # 对齐到整点
            await self._align_to_hour()

            while self._running:
                try:
                    # P2-5: 暂停时只维护K线和持仓监控，不评分
                    if self._paused:
                        logger.debug("策略暂停中，仅维护K线数据和持仓监控")
                        await self._monitor_positions()
                        await self._report_positions_to_dashboard()
                        await self._wait_with_timeout_recovery(self.check_interval)
                        continue

                    # V2.5: 候选池为空时，仅跳过标准模式/EMM，LV-RM 继续运行
                    if self._is_sleep_on_empty():
                        logger.debug("候选池为空，仅执行 LV-RM 检查")
                        await self._run_lv_rm_only_cycle()
                        await self._monitor_positions()
                        await self._report_positions_to_dashboard()
                        await self._wait_with_timeout_recovery(self.check_interval)
                        continue

                    await self._execute_cycle()
                    await self._wait_with_timeout_recovery(self.check_interval)
                except ScanContextUnavailable as exc:
                    report = logger.warning if exc.expected_source_failure else logger.error
                    report("HRS 扫描数据未就绪，本轮不评分", **cycle_failure_diagnostics(exc))
                    await asyncio.sleep(self.retry_delay)
                except Exception as e:
                    logger.error("执行周期异常", **cycle_failure_diagnostics(e))
                    await asyncio.sleep(self.retry_delay)

        except Exception as e:
            logger.error("策略运行异常", **cycle_failure_diagnostics(e))
            raise

    async def stop(self) -> None:
        """停止策略"""
        logger.info("停止HRS策略")
        self._running = False

        # P1-10: 取消候选池扫描定时器
        if self._candidate_scan_task:
            self._candidate_scan_task.cancel()
            self._candidate_scan_task = None

        await self._save_state()

        if self.market_data:
            await self.market_data.close()

        await self.cleanup()
        logger.info("HRS策略已停止")

    # ==================== P2-5: 策略启停控制 ====================

    def pause(self) -> None:
        """
        P2-5: 暂停策略

        暂停评分循环，但保持K线数据接收和持仓监控。
        可在外部通过 HTTP API 或信号文件调用。
        """
        if self._paused:
            logger.info("策略已在暂停状态，忽略重复暂停请求")
            return
        self._paused = True
        logger.warning("策略已暂停，评分循环停止，K线数据和持仓监控继续运行")

    def resume(self) -> None:
        """
        P2-5: 恢复策略

        重新开始评分循环。
        """
        if not self._paused:
            logger.info("策略未在暂停状态，忽略恢复请求")
            return
        self._paused = False
        logger.info("策略已恢复，评分循环重新开始")

    def is_paused(self) -> bool:
        """
        P2-5: 查询策略是否暂停

        Returns:
            True: 暂停中；False: 运行中
        """
        return self._paused

    def _is_sleep_on_empty(self) -> bool:
        """
        检查是否应进入候选池空休眠状态

        当 sleep_on_empty 启用且候选池为空时，策略进入休眠状态。
        休眠期间不评分，仅维护持仓监控。
        每次醒来检查候选池是否已更新，若已更新则恢复正常执行。

        Returns:
            True: 应进入休眠；False: 正常运行
        """
        if not self._sleep_on_empty_enabled:
            return False
        if self.candidate_pool is None:
            return False
        # 候选池非空时不休眠
        if self.candidate_pool.has_candidates():
            return False
        # 候选池从未扫描过（尚未初始化），也不休眠
        if self.candidate_pool.get_last_scan_time() is None:
            return False
        return True

    def _check_pattern_expiry(self, symbol: str, direction: str, current_price: float, klines: List[Dict]) -> bool:
        """
        P0-3: 检查形态是否已失效

        进场前检查反向突破极值：
        - 做空方向：当前价是否 > 最近 N 根 1h K 线最高价 → 突破则放弃信号
        - 做多方向：当前价是否 < 最近 N 根 1h K 线最低价 → 突破则放弃信号

        Args:
            symbol: 交易对
            direction: 方向 ('short' 或 'long')
            current_price: 当前价格
            klines: 1h K线数据列表

        Returns:
            True: 形态已失效，应放弃信号
        """
        if not klines or len(klines) < self.abandon_extreme_lookback:
            return False

        lookback_klines = klines[-self.abandon_extreme_lookback:]

        if direction == "short":
            # 做空：当前价突破最近N根K线最高价 → 放弃
            extreme_price = max(float(k.get("high", 0)) for k in lookback_klines)
            if current_price > extreme_price:
                logger.info(
                    "形态失效：做空方向价格突破反向极值",
                    symbol=symbol,
                    current_price=current_price,
                    extreme_high=extreme_price,
                    lookback=self.abandon_extreme_lookback,
                )
                return True
        else:
            # 做多：当前价跌破最近N根K线最低价 → 放弃
            extreme_price = min(float(k.get("low", 0)) for k in lookback_klines)
            if current_price < extreme_price:
                logger.info(
                    "形态失效：做多方向价格突破反向极值",
                    symbol=symbol,
                    current_price=current_price,
                    extreme_low=extreme_price,
                    lookback=self.abandon_extreme_lookback,
                )
                return True

        return False

    @capture_cycle
    async def _execute_cycle(self) -> None:
        """
        执行一个周期

        流程：
        1. 检查是否需要更新候选池
        2. 对候选币种评分
        3. 处理开仓信号
        4. 监控持仓
        5. 定期清理残留订单（Fix #2）
        6. 定期裁剪K线缓存（Fix #7）
        """
        try:
            now = datetime.now(timezone.utc)

            # Fix #8: 资金费率结算时间安全检查
            if self._is_settlement_skip_window():
                logger.info("资金费率结算窗口，跳过本周期评分")
                await record_stage(self, 'scan_denial', {'reason': 'settlement_window'})
                return

            if getattr(self, "_pending_close_pnl", set()):
                logger.warning("平仓盈亏待确认，仅继续持仓保护和对账")
                return

            # 检查回撤熔断
            try:
                account_info = await self.binance_client.get_account_info()
                balance = float(account_info.get("totalMarginBalance", 0))
                if balance > 0 and not await self.risk_manager.check_drawdown(self._total_pnl, balance):
                    logger.warning("回撤熔断触发，跳过本周期")
                    await record_stage(self, 'scan_denial', {'reason': 'legacy_drawdown_pause'})
                    return
            except Exception as e:
                logger.warning("回撤检查失败，继续执行", error=str(e))

            # P1-8: 检查暂停状态并输出日志
            if self.risk_manager.is_paused():
                now_utc = datetime.now(timezone.utc)
                pause_info = self._get_pause_info()
                if pause_info:
                    remaining = (pause_info["until"] - now_utc).total_seconds() / 3600
                    logger.info(
                        "策略暂停中，跳过本周期",
                        reason=pause_info["reason"],
                        remaining_hours=round(remaining, 1),
                    )
                else:
                    logger.info("策略暂停中，跳过本周期")
                await record_stage(self, 'scan_denial', {'reason': 'legacy_pause', 'pause_info': pause_info})
                return

            # 检查是否需要在8:05更新候选池
            await self._check_candidate_update(now)

            # 获取活跃候选币种
            active_symbols = self.candidate_pool.get_active_symbols()
            if not active_symbols:
                logger.debug("无活跃候选币种，仅执行 LV-RM 检查")
                # B2: 空池分支只跑 LV-RM（含统一收尾链），持仓监控/上报交由 finally 统一调度
                await record_stage(self, 'scan_denial', {'reason': 'empty_standard_pool_lv_rm_delegated'})
                await self._run_lv_rm_only_cycle()
                return

            scan_symbols = await self.candidate_pool.get_lv_rm_scan_range()
            await self.market_data.preload_market_caps(sorted(set(active_symbols) | set(scan_symbols)))

            logger.info("开始评分周期", symbols=list(active_symbols)[:10])

            # 评分并处理
            short_signals = []
            long_signals = []

            await record_stage(self, 'standard_scan_scope', {'symbols': list(active_symbols)})
            for symbol in list(active_symbols):
                terminal_reason = 'analysis_error'
                try:
                    # P2-6: 检查极端行情熔断
                    if self.risk_manager.is_circuit_breaker_active(symbol):
                        terminal_reason = 'symbol_circuit_breaker'
                        cb_info = self.risk_manager.get_circuit_breaker_info(symbol)
                        logger.debug(
                            "熔断中，跳过评分",
                            symbol=symbol,
                            remaining_minutes=round(cb_info["remaining_minutes"], 1) if cb_info else 0,
                        )
                        continue

                    # P2-6: 计算1小时价格变化并检查熔断
                    klines = self._klines_cache.get(symbol, [])
                    # 组合级熔断单币轨：目标币自身 1h 涨幅（K线不足时按缺失处理，fail-open）
                    price_change_1h = self._calc_price_change_1h(klines)
                    if price_change_1h is not None:
                        if not self.risk_manager.check_price_change(symbol, price_change_1h):
                            # 触发熔断，跳过评分
                            terminal_reason = 'price_change_circuit_breaker'
                            continue

                    analysis = await self.analyze(symbol)
                    if analysis.get("skip") or analysis.get("error"):
                        terminal_reason = analysis.get('reason') or ('analysis_error' if analysis.get('error') else 'analysis_skip')
                        continue
                    terminal_reason = 'scored'

                    # 处理做空信号
                    short_data = analysis.get("short")
                    if short_data and short_data.get("should_entry"):
                        # P2-6: 已有持仓时不产生新信号（不加仓）
                        if self.position_manager.has_position(symbol):
                            logger.debug("该币种已有持仓，跳过做空信号", symbol=symbol)
                        else:
                            # P1-1: 记录信号首次触发时间
                            self._record_signal_timestamp(symbol, "short")
                            short_signals.append({
                                "symbol": symbol,
                                "direction": "short",
                                "score": short_data["score_result"]["total_score"],
                                "technical_score": short_data["score_result"].get("technical_score", 0),
                                "sentiment_score": short_data["score_result"].get("sentiment_score", 0),
                                "current_price": short_data["current_price"],
                                "price_change_1h": price_change_1h,  # 组合级熔断单币轨
                                # B1: entry_mode 随 signal 传递，供 execute_signal 影子闸门判定
                                "entry_mode": short_data["score_result"].get("entry_mode", "standard"),
                                "klines": self._klines_cache.get(symbol, []),
                            })

                    # R1: EMM / 半EMM shadow 信号也入列（影子对比用，不占仓不下单）
                    # shadow 不过 P2-6 已有持仓过滤（影子需要覆盖所有场景）
                    if short_data and short_data.get("_scoring_result"):
                        for shadow_sr in short_data["_scoring_result"].shadows:
                            if self.scoring_engine.should_entry(shadow_sr):
                                short_signals.append({
                                    "symbol": symbol,
                                    "direction": "short",
                                    "score": shadow_sr.total_score,
                                    "technical_score": shadow_sr.technical_score,
                                    "sentiment_score": shadow_sr.sentiment_score,
                                    "current_price": short_data["current_price"],
                                    "price_change_1h": price_change_1h,
                                    "entry_mode": shadow_sr.entry_mode,
                                    "signal_origin": "shadow_scoring",  # R1: 标记来源，_is_shadow_entry_mode 判定用
                                    "klines": self._klines_cache.get(symbol, []),
                                })
                                logger.info(
                                    "R1 shadow 做空信号入列",
                                    symbol=symbol, entry_mode=shadow_sr.entry_mode,
                                    score=round(shadow_sr.total_score, 2),
                                )
                    elif short_data and short_data.get("should_entry"):
                        # 影子没出来但 primary 出来了（price_change_24h 缺失场景），不报错正常跳过
                        pass
                    elif short_data is None:
                        pass  # 该 symbol 不在候选池

                    if short_data:
                        # 信号消失，清理时间戳
                        if not short_data.get("should_entry"):
                            self._clear_signal_timestamp(symbol, "short")

                    # 处理做多信号
                    long_data = analysis.get("long")
                    if long_data and long_data.get("should_entry"):
                        # P2-6: 已有持仓时不产生新信号（不加仓）
                        if self.position_manager.has_position(symbol):
                            logger.debug("该币种已有持仓，跳过做多信号", symbol=symbol)
                        else:
                            # P1-1: 记录信号首次触发时间
                            self._record_signal_timestamp(symbol, "long")
                            long_signals.append({
                                "symbol": symbol,
                                "direction": "long",
                                "score": long_data["score_result"]["total_score"],
                                "technical_score": long_data["score_result"].get("technical_score", 0),
                                "sentiment_score": long_data["score_result"].get("sentiment_score", 0),
                                "current_price": long_data["current_price"],
                                "price_change_1h": price_change_1h,  # 组合级熔断单币轨
                                # B1: entry_mode 传递（同上）
                                "entry_mode": long_data["score_result"].get("entry_mode", "standard"),
                                "klines": self._klines_cache.get(symbol, []),
                            })

                    # R1: EMM / 半EMM shadow 信号也入列（影子对比用，不占仓不下单）
                    # shadow 不过 P2-6 已有持仓过滤（影子需要覆盖所有场景）
                    if long_data and long_data.get("_scoring_result"):
                        for shadow_sr in long_data["_scoring_result"].shadows:
                            if self.scoring_engine.should_entry(shadow_sr):
                                long_signals.append({
                                    "symbol": symbol,
                                    "direction": "long",
                                    "score": shadow_sr.total_score,
                                    "technical_score": shadow_sr.technical_score,
                                    "sentiment_score": shadow_sr.sentiment_score,
                                    "current_price": long_data["current_price"],
                                    "price_change_1h": price_change_1h,
                                    "entry_mode": shadow_sr.entry_mode,
                                    "signal_origin": "shadow_scoring",  # R1: 标记来源，_is_shadow_entry_mode 判定用
                                    "klines": self._klines_cache.get(symbol, []),
                                })
                                logger.info(
                                    "R1 shadow 做多信号入列",
                                    symbol=symbol, entry_mode=shadow_sr.entry_mode,
                                    score=round(shadow_sr.total_score, 2),
                                )

                    if long_data:
                        # 信号消失，清理时间戳
                        if not long_data.get("should_entry"):
                            self._clear_signal_timestamp(symbol, "long")

                except Exception as e:
                    logger.error("分析失败", symbol=symbol, error=str(e))
                finally:
                    await record_stage(self, 'standard_candidate_outcome', {
                        'reason': terminal_reason, 'klines_1h': self._klines_cache.get(symbol, []),
                        'klines_4h': self._klines_4h_cache.get(symbol, []),
                    }, symbol=symbol)

            # B2: 统一收尾链（超时过滤 → 落库 → LV-RM 追加 → 组合级熔断预过滤 →
            # 冲突解析 → 周期汇总）；空池路径复用同一收尾链，禁止各自复制一份。
            await self._finalize_and_execute_signals(
                short_signals,
                long_signals,
                source_symbols=list(active_symbols),
                include_lv_rm_append=True,
            )

        finally:
            # B2: 所有早退路径（结算窗口 / 回撤熔断 / 暂停 / 候选池空）都统一走这里，
            # 确保持仓监控与看板上报每周期恰好执行一次；各步独立 try 避免相互覆盖异常。
            try:
                self._trim_klines_cache()
            except Exception as e:
                logger.warning("K线缓存裁剪失败", error=str(e))
            try:
                await self._cleanup_orphan_orders()
            except Exception as e:
                logger.warning("清理残留订单失败", error=str(e))
            try:
                await self._monitor_positions()
            except Exception as e:
                logger.warning("持仓监控失败", error=str(e))
            try:
                await self._report_positions_to_dashboard()
            except Exception as e:
                logger.warning("持仓上报失败", error=str(e))

    async def _finalize_and_execute_signals(
        self,
        short_signals: List[Dict],
        long_signals: List[Dict],
        source_symbols: List[str],
        include_lv_rm_append: bool = False,
    ) -> None:
        """
        B2: 统一信号收尾链（所有信号来源共用：标准 / EMM / 半EMM / LV-RM）

        收尾顺序（空池与非空池两条路径统一，禁止因入口不同绕过风险闸门）：
          0. LV-RM 追加扫描（include_lv_rm_append=True 时；空池路径已在调用方完成扫描）
          1. P1-1 超时信号过滤
          2. P2-1 信号落库到独立表
          3. 组合级熔断信号预过滤（读 HRS 池 T-1 指数）
          4. 双向冲突解析 + 逐条 execute_signal（影子闸门在 execute_signal 内部兜底）
          5. 周期汇总通知

        Args:
            short_signals: 做空信号列表
            long_signals: 做多信号列表
            source_symbols: 本周期参与评分的活跃候选币种（仅用于汇总通知展示）
            include_lv_rm_append: 是否在本链内追加 LV-RM 扫描（主循环非空池路径使用）
        """
        # 0. LV-RM 追加扫描（必须在超时过滤/落库之前执行；空池路径在调用方已完成扫描）
        #    两条路径由此统一走同一套风险闸门，禁止因入口不同绕过超时/落库。
        if include_lv_rm_append:
            lv_rm_config = self.config.get("lv_rm", {})
            if lv_rm_config.get("enabled", True):
                try:
                    low_vol_symbols = await self.candidate_pool.get_low_volatility_candidates()
                    if low_vol_symbols:
                        await self._check_lv_rm_entries(
                            low_vol_symbols, short_signals, long_signals,
                            signal_origin="nonempty_pool",  # R1: 非空池 → 保持原政策
                        )
                except Exception as e:
                    logger.error("LV-RM检查失败", error=str(e))

        # R9 关键调整：先落库拿到 signal_id，再超时过滤
        # 原顺序「先过滤后落库」导致超时信号未落库、无 signal_id；
        # 对调后：落库回填 id，再按 id 精准标记 timeout。

        # 1. P2-1: 先记录信号日志到独立表（回填 signal_id 到同一 dict 引用）
        for sig in short_signals + long_signals:
            await self._log_signal_to_db(sig["symbol"], sig["direction"], sig)

        # 2. P1-1: 再过滤超时信号（此时信号 dict 已有 signal_id，可精准标记 timeout）
        short_signals = await self._filter_timeout_signals(short_signals, "short")
        long_signals = await self._filter_timeout_signals(long_signals, "long")

        # 3. 组合级熔断：信号级组合预过滤（读 HRS 池 T-1 指数）
        # 覆盖标准 + EMM + LV-RM 全部信号来源；单币级判定由 execute_signal 闸门兜底
        circuit_breaker = getattr(self, "circuit_breaker", None)
        if circuit_breaker is not None:
            # HRS 整点执行，读上一整点（T-1）指数
            index_hour = floor_index_hour() - timedelta(hours=1)
            pool_index = await circuit_breaker.load_index(index_hour)
            pool_index_12h = await circuit_breaker.load_index_12h(index_hour)
            if pool_index is not None:
                passing = {"short": short_signals, "long": long_signals}
                for direction, signals in passing.items():
                    if not signals or not circuit_breaker.combined_blocked(direction, pool_index, pool_index_12h):
                        continue
                    for signal in signals:
                        entry_mode = signal.get("entry_mode", "standard")
                        origin = signal.get("signal_origin")
                        proof = dict(
                            signal_id=signal.get("signal_id"), direction=direction,
                            entry_mode=entry_mode, signal_origin=origin,
                            is_shadow=self._is_shadow_entry_mode(entry_mode, origin),
                            reason="pool_circuit_breaker", index_hour=index_hour,
                            pool_index=pool_index, pool_index_12h=pool_index_12h,
                        )
                        await record_stage(self, 'pool_circuit_preflight_denial', proof, symbol=signal["symbol"])
                        await self._update_signal_resolution(proof["signal_id"], proof["reason"])
                        logger.info("HRS 信号在预留前被组合熔断拦截", symbol=signal["symbol"], **proof)
                    passing[direction] = []
                short_signals, long_signals = passing["short"], passing["long"]

        # ===== R1+R9: 单次遍历分桶 production / shadow，方向分离 =====
        # 只产出 prod_short/prod_long/shadow_short/shadow_long 四个列表，
        # 供后续冲突消解与影子执行分别消费（一次遍历 O(n)，禁止两轮分桶重复）。
        shadow_short, shadow_long = [], []
        prod_short, prod_long = [], []
        for s in short_signals:
            if self._is_shadow_entry_mode(
                s.get("entry_mode", "standard"), s.get("signal_origin")):
                shadow_short.append(s)
            else:
                prod_short.append(s)
        for s in long_signals:
            if self._is_shadow_entry_mode(
                s.get("entry_mode", "standard"), s.get("signal_origin")):
                shadow_long.append(s)
            else:
                prod_long.append(s)

        # 4. production 走冲突消解（只影响生产信号，shadow 不抢占 slot）
        await self._resolve_conflicts(prod_short, prod_long)

        # R1: shadow 信号分桶执行（不参与冲突消解，逐条走 execute_signal）
        # RK3: 门控与消费列表同源（shadow_short / shadow_long），禁止引用死变量
        if shadow_short or shadow_long:
            await self._execute_shadow_signals(shadow_short, shadow_long)

        # 5. 发送周期汇总通知（用完整列表，包括 shadow 已标记的）
        all_production = prod_short + prod_long
        all_shadow = shadow_short + shadow_long
        all_signals = all_production + all_shadow
        short_for_summary = [s for s in all_signals if s.get("direction") == "short"]
        long_for_summary = [s for s in all_signals if s.get("direction") == "long"]
        await self._send_cycle_summary(
            short_for_summary,
            long_for_summary,
            source_symbols,
            list(self.candidate_pool.get_short_candidates()),
            list(self.candidate_pool.get_long_candidates()),
        )

    async def _attempt_close_reconciliation(self, store, symbol: str, trigger: str) -> str:
        try:
            outcome = await store.reconcile_hrs_flat(symbol, self.binance_client)
        except Exception as exc:
            outcome = "reconciliation_failed"
            logger.warning("hrs_close_reconciliation", symbol=symbol, trigger=trigger,
                           outcome=outcome, error_type=type(exc).__name__)
            return outcome
        if outcome != "no_reservation":
            log = logger.info if outcome == "released" else logger.warning
            log("hrs_close_reconciliation", symbol=symbol, trigger=trigger, outcome=outcome)
        return outcome

    async def _reconcile_closed_position(self, symbol: str, trigger: str = "full_close") -> None:
        db = getattr(self, "db", None)
        strategy = getattr(self, "strategy_name", "hrs")
        if db is None:
            await release_claim(db, symbol, strategy, reason="position_closed")
            return
        try:
            store = RiskPolicyStore(db)
        except Exception as exc:
            outcome = "reconciliation_failed"
            logger.warning("hrs_close_reconciliation", symbol=symbol, trigger=trigger,
                           outcome=outcome, error_type=type(exc).__name__)
        else:
            outcome = await self._attempt_close_reconciliation(store, symbol, trigger)
        # Preserve trade-record terminalization for all closes. For a durable
        # reservation, the exact claim is released only by the account transaction.
        kwargs = {} if outcome == "no_reservation" else {"release_occupancy": False}
        await release_claim(db, symbol, strategy, reason="position_closed", **kwargs)

    async def _retry_closed_reservations(self, tracked_symbols) -> None:
        db = getattr(self, "db", None)
        if db is None:
            return
        try:
            store = RiskPolicyStore(db)
            pending = await store.pending_hrs_symbols()
        except Exception as exc:
            logger.warning("hrs_close_reconciliation", symbol="*", trigger="position_sync",
                           outcome="reservation_scan_failed", error_type=type(exc).__name__)
            return
        for symbol in pending:
            if symbol not in tracked_symbols:
                await self._attempt_close_reconciliation(store, symbol, "position_sync")

    async def _report_positions_to_dashboard(self) -> None:
        """上报当前持仓与策略状态到看板聚合表（strategy_states / strategy_open_positions）

        原逻辑仅位于 _execute_cycle 正常分支末尾；当 HRS 候选池为空进入空休眠
        （sleep_on_empty）时，主循环只跑 _run_lv_rm_only_cycle + _monitor_positions，
        从不执行 _execute_cycle，导致 strategy_open_positions 永久停更。故封装为独立
        方法，供主循环各分支（正常 / 暂停 / 候选池空休眠）统一调用，保证持仓持续上报。

        口径：margin = 剩余数量 × 入场价 / 杠杆（杠杆自配置 trading.leverage 读取）。
        """
        positions = {}
        margin_dict = {}
        qty_dict = {}
        leverage = float(self.config.get('trading', {}).get('leverage', 1) or 1)
        for symbol, pos in self.position_manager.get_all_positions().items():
            positions[symbol] = {
                "direction": pos.get("direction"),
                "entry_price": pos.get("entry_price"),
                "quantity": pos.get("entry_quantity"),
                "remaining_quantity": pos.get("remaining_quantity"),
                "opened_at": str(pos.get("opened_at", "")),
                "entry_mode": pos.get("entry_mode"),
                "algo_ids": pos.get("algo_ids", {}),
            }
            entry_qty = float(pos.get("entry_quantity", 0) or 0)
            remain_qty = float(pos.get("remaining_quantity", entry_qty) or 0)
            entry_price = float(pos.get("entry_price", 0) or 0)
            qty_dict[symbol] = remain_qty
            if remain_qty > 0 and entry_price > 0 and leverage > 0:
                margin_dict[symbol] = remain_qty * entry_price / leverage
        await save_strategy_state(self.db, "hrs", positions)
        # 同步当前持仓到看板聚合表（口径由策略侧计算，工具内部容错）
        await sync_open_positions(self.db, "hrs", margin_dict, qty_dict)
        await self._retry_closed_reservations(positions)

    async def _check_candidate_update(self, now: datetime) -> None:
        """
        P1-10: 检查是否需要更新候选池

        使用双重保障机制：
        - 主定时器：asyncio 定时器在指定时间精确触发
        - 主循环兜底：每日扫描时间（UTC+8）后第一次检查时，若今天还没扫描过则触发
          解决旧版 threading.Timer 回调静默失败导致候选池永不更新的问题
        支持多个扫描时间（scan_times 列表）
        """
        pool_config = self.config.get("candidate_pool", {})
        # 优先使用 scan_times 列表，向后兼容单值 scan_time
        scan_times_str = pool_config.get("scan_times", [pool_config.get("scan_time", "08:05")])
        if isinstance(scan_times_str, str):
            scan_times_str = [scan_times_str]

        last_scan = self.candidate_pool.get_last_scan_time()

        for scan_time_str in scan_times_str:
            scan_hour, scan_minute = map(int, scan_time_str.split(":"))
            # UTC+8 转 UTC
            utc_scan_hour = (scan_hour - 8) % 24
            utc_scan_minute = scan_minute

            # 构建今天的扫描目标时间（UTC）
            today_target = now.replace(hour=utc_scan_hour, minute=utc_scan_minute, second=0, microsecond=0)

            # 如果当前时间还没到今天的扫描时间，跳过
            if now < today_target:
                continue

            # 检查是否今天已经扫描过该时间点：last_scan >= today_target 说明已扫描
            if last_scan is not None and last_scan >= today_target:
                continue

            # 找到第一个需要扫描的时间点
            await self._perform_candidate_scan(scan_time_str)
            return

    async def _persist_universe_snapshot(self, observed_at: datetime) -> None:
        """旁路保存候选池历史；失败只告警，绝不影响交易流程。"""
        if self.snapshot_repository is None:
            return
        try:
            config_hash = hashlib.sha256(
                json.dumps(self.config, sort_keys=True, default=str).encode()
            ).hexdigest()
            await self.snapshot_repository.store_universe(
                strategy_id="hrs",
                observed_at=observed_at,
                short_symbols=self.candidate_pool.get_short_candidates(),
                long_symbols=self.candidate_pool.get_long_candidates(),
                source_run_id=f"hrs:{observed_at.isoformat()}",
                config_hash=config_hash,
            )
        except Exception as exc:
            logger.warning("HRS候选池历史快照写入失败", error=str(exc))

    async def _perform_candidate_scan(self, scan_time_str: str) -> None:
        """
        执行候选池扫描的内部逻辑

        Args:
            scan_time_str: 扫描时间字符串（用于日志）
        """
        logger.info("触发每日候选池更新", scan_time=scan_time_str)
        result = await self.candidate_pool.scan_and_update()

        # 组合级熔断：候选池更新后落库快照（strategy_states, state_key='candidate_pool'），
        # 供 data_backend 指数计算器按 HRS 池读取（快照缺失/为空时跳过 HRS 池指数）
        pool_symbols = sorted(self.candidate_pool.get_active_symbols())
        await save_strategy_state(
            self.db,
            "hrs",
            {},
            extra_data={
                "symbols": pool_symbols,
                "scanned_at": datetime.now(timezone.utc).isoformat(),
            },
            state_key="candidate_pool",
        )
        await self._persist_universe_snapshot(datetime.now(timezone.utc))

        # P0-5: 候选池更新后，注入 strategy 维护的统一4h K线缓存
        self.candidate_pool.set_klines_4h_cache(self._klines_4h_cache)

        # V2.3：候选池扫描完成后，将动态阈值注入评分引擎
        dt = self.candidate_pool.get_dynamic_thresholds()
        self.scoring_engine.set_dynamic_thresholds(dt)

        # 为新候选币种注册K线并预热
        for direction in ["short", "long"]:
            for symbol in result.get(direction, []):
                if symbol not in self._registered_symbols:
                    await self._register_and_warmup(symbol)

        # 候选池更新后，注销不再需要的K线服务
        await self._unregister_symbols()

    def _start_candidate_scan_timer(self) -> None:
        """
        P1-10: 启动候选池扫描定时器（asyncio 版本）

        使用 asyncio.create_task 实现可靠定时器，在每日 08:05 (UTC+8) 触发扫描。
        替代旧版 threading.Timer，解决线程回调静默失败问题。
        """
        self._candidate_scan_task = asyncio.create_task(self._candidate_scan_timer_loop())
        logger.info("候选池扫描定时器已启动（asyncio 版本）")

    def _get_next_scan_time(self) -> Tuple[Optional[datetime], Optional[str]]:
        """
        获取下一次候选池扫描时间

        从配置读取 scan_times 列表，计算距离当前时间最近的下一次扫描时间。
        作为公共方法，供 _candidate_scan_timer_loop 和 _calculate_sleep_until_next_scan 复用。

        Returns:
            (next_scan_datetime, next_scan_time_str): 下一次扫描时间及对应的时间字符串
            next_scan_time_str 为 UTC+8 时间字符串（如 "08:05"），用于日志
        """
        pool_config = self.config.get("candidate_pool", {})
        # 优先使用 scan_times 列表，向后兼容单值 scan_time
        scan_times_str = pool_config.get("scan_times", [pool_config.get("scan_time", "08:05")])
        if isinstance(scan_times_str, str):
            scan_times_str = [scan_times_str]

        # 解析所有扫描时间（UTC+8 转 UTC）
        scan_times_utc: List[Tuple[int, int]] = []
        for time_str in scan_times_str:
            hour, minute = map(int, time_str.split(":"))
            utc_hour = (hour - 8) % 24
            scan_times_utc.append((utc_hour, minute))

        now = datetime.now(timezone.utc)

        # 计算所有扫描时间中，未来最近的一个
        next_scan: Optional[datetime] = None
        next_scan_time_str: Optional[str] = None

        for i, (utc_hour, utc_minute) in enumerate(scan_times_utc):
            candidate = now.replace(hour=utc_hour, minute=utc_minute, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(days=1)

            if next_scan is None or candidate < next_scan:
                next_scan = candidate
                next_scan_time_str = scan_times_str[i]

        return next_scan, next_scan_time_str

    async def _candidate_scan_timer_loop(self) -> None:
        """
        候选池扫描定时器循环（asyncio 版本）

        支持多个扫描时间（scan_times 列表），按时间顺序依次触发。
        每次计算相对于当前时间最近的下一次扫描时间，精确等待后触发。
        """
        while True:
            try:
                next_scan, next_scan_time_str = self._get_next_scan_time()

                if next_scan is None or next_scan_time_str is None:
                    logger.error("无法计算下一次扫描时间，使用默认重试")
                    await asyncio.sleep(self.retry_delay)
                    continue

                now = datetime.now(timezone.utc)
                delay_seconds = (next_scan - now).total_seconds()
                logger.info(
                    "候选池扫描定时器已设置",
                    next_scan=next_scan.isoformat(),
                    next_scan_time=f"{next_scan_time_str} UTC+8",
                    delay_seconds=delay_seconds,
                )

                await asyncio.sleep(delay_seconds)
                await self._perform_candidate_scan(next_scan_time_str)
            except asyncio.CancelledError:
                logger.info("候选池扫描定时器已取消")
                break
            except Exception as e:
                logger.error("候选池扫描定时器异常", error=str(e))
                # 异常后等待重试延迟再重试，避免频繁错误
                await asyncio.sleep(self.retry_delay)

    async def _calculate_sleep_until_next_scan(self) -> float:
        """
        计算距离下一次候选池扫描时间的剩余秒数

        复用 _get_next_scan_time 方法获取下一次扫描时间，
        用于候选池为空时确定休眠到下一次扫描时间点的精确秒数。
        确保候选池空休眠醒来后正好赶上扫描时间，候选池可能已更新。

        Returns:
            距离下一次扫描时间的剩余秒数（浮点数，始终 >= 0）
        """
        next_scan, _ = self._get_next_scan_time()

        if next_scan is None:
            # 兜底：使用默认重试延迟
            logger.warning("无法计算下一次扫描时间，使用默认重试延迟作为休眠时间")
            return float(self.retry_delay)

        now = datetime.now(timezone.utc)
        delay_seconds = (next_scan - now).total_seconds()
        logger.debug(
            "计算到下次扫描的休眠时间",
            next_scan=next_scan.isoformat(),
            delay_seconds=delay_seconds,
        )
        return max(delay_seconds, 0.0)

    async def _register_and_warmup(self, symbol: str) -> None:
        """
        注册币种到K线服务并预热K线

        拉取168根1h K线并合成4h K线，缓存两者。

        Args:
            symbol: 交易对
        """
        try:
            # 注册到K线服务
            registered = await self.kline_service.register_symbol(symbol, intervals=[self.kline_interval])
            if registered:
                self._registered_symbols.add(symbol)
                logger.info("K线服务注册成功", symbol=symbol)

            # 预热1h K线（拉取168根）
            klines = await self._warmup_klines(symbol)
            if klines:
                self._klines_cache[symbol] = klines

                # 合成4h K线并缓存
                await self._synthesize_4h_klines(symbol, klines)
        except Exception as e:
            logger.warning("注册预热失败", symbol=symbol, error=str(e))

    async def _warmup_klines(self, symbol: str) -> List[Dict]:
        """
        预热K线数据

        拉取 keep_count（168根，约7天）根1h K线，用于后续分析和4h合成。
        尝试从K线服务获取，失败则从币安API获取。

        Args:
            symbol: 交易对

        Returns:
            K线数据列表
        """
        try:
            # 从K线服务获取
            klines = await self.kline_service.get_klines(
                symbol=symbol,
                interval=self.kline_interval,
                limit=self.keep_count,
            )
            if klines and len(klines) >= self.min_klines:
                return klines
        except Exception:
            logger.debug("K线服务获取失败，回退到币安API", symbol=symbol)

        # 回退到币安API（单次最多 max_api_limit 根）
        try:
            klines = await self.binance_client.get_klines(
                symbol=symbol,
                interval=self.kline_interval,
                limit=min(self.keep_count, self.max_api_limit),
            )
            return klines
        except Exception as e:
            logger.warning("币安API拉取K线失败", symbol=symbol, error=str(e))
            return []

    async def _synthesize_4h_klines(self, symbol: str, klines_1h: List[Dict]) -> None:
        """
        从1h K线合成4h K线并缓存

        Args:
            symbol: 交易对
            klines_1h: 1h K线数据列表
        """
        try:
            if not self.market_data:
                logger.warning("市场数据提供者未初始化，无法合成4h K线")
                return

            klines_4h = await self.market_data.synthesize_4h_klines(klines_1h)
            if klines_4h:
                # 只保留最近 synthetic_4h_count 根4h K线
                kline_config = self.config.get("kline", {})
                synthetic_count = kline_config.get("synthetic_4h_count", 50)
                self._klines_4h_cache[symbol] = klines_4h[-synthetic_count:]
                logger.debug("4h K线合成完成", symbol=symbol, count=len(klines_4h))
        except Exception as e:
            logger.warning("4h K线合成失败", symbol=symbol, error=str(e))

    def _should_unregister(self, symbol: str) -> bool:
        """
        检查币种是否应该注销K线服务

        条件：不在候选池 + 无持仓 + 不在黑名单
        特例：暂停/熔断期间保留所有K线监控，以便恢复后能立即分析

        P0-6: 增加暂停/熔断状态判断，暂停期间不注销K线服务

        Args:
            symbol: 交易对

        Returns:
            是否应该注销
        """
        # P0-6: 暂停/熔断期间保留K线监控，不注销
        if self.risk_manager.is_paused():
            logger.debug("暂停/熔断中，保留K线监控", symbol=symbol)
            return False

        # 检查是否在候选池中
        in_short = symbol in self.candidate_pool.get_short_candidates()
        in_long = symbol in self.candidate_pool.get_long_candidates()
        if in_short or in_long:
            return False

        # 检查是否有持仓
        if self.position_manager.has_position(symbol):
            return False

        # 检查是否在黑名单中
        if self.risk_manager.is_blacklisted(symbol):
            return False

        return True

    async def _unregister_symbols(self) -> None:
        """
        每日候选池更新后，注销不再需要的K线服务

        对比新旧候选池，对满足注销条件的币种执行注销操作。
        注销条件：不在候选池 + 无持仓 + 不在黑名单
        """
        to_unregister = []
        for symbol in list(self._registered_symbols):
            if self._should_unregister(symbol):
                to_unregister.append(symbol)

        for symbol in to_unregister:
            await self._unregister_single_symbol(symbol)

        if to_unregister:
            logger.info("K线服务批量注销完成", count=len(to_unregister))

    async def _unregister_single_symbol(self, symbol: str) -> None:
        """
        注销单个币种的K线服务

        Args:
            symbol: 交易对
        """
        try:
            await self.kline_service.unregister_symbol(symbol)
            self._registered_symbols.discard(symbol)
            self._klines_cache.pop(symbol, None)
            self._klines_4h_cache.pop(symbol, None)
            logger.info("K线服务已注销（平仓触发）", symbol=symbol)
        except Exception as e:
            logger.warning("K线服务注销失败", symbol=symbol, error=str(e))

    async def _execute_shadow_signals(
        self,
        shadow_short: List[Dict],
        shadow_long: List[Dict],
    ) -> None:
        """
        R1: shadow 信号分桶执行

        所有 shadow 信号逐条跑 execute_signal（内部必然 shadow_blocked=True），
        不参与冲突消解、不抢占 production 信号 slot。
        落库 resolution='shadow'，绝不落 executed。
        """
        all_shadow = shadow_short + shadow_long
        logger.info(
            "R1: 执行 shadow 信号分桶",
            shadow_count=len(all_shadow),
            shadow_short_count=len(shadow_short),
            shadow_long_count=len(shadow_long),
        )
        for signal in all_shadow:
            try:
                symbol = signal["symbol"]
                direction = signal["direction"]
                logger.info(
                    "shadow 信号：逐条跑决策链（影子闸门兜底）",
                    symbol=symbol, direction=direction,
                    entry_mode=signal.get("entry_mode"),
                    signal_origin=signal.get("signal_origin"),
                )
                ok = await self.execute_signal(signal)
                if ok:
                    # 影子闸门必然置位 shadow_blocked=True（execute_signal 内部已处理）
                    # R9: 按 signal_id 精准标 shadow，避免污染同币同向 production 行
                    await self._update_signal_resolution(
                        signal.get("signal_id"), "shadow",
                    )
            except Exception as e:
                logger.error(
                    "shadow 信号执行异常（已单独记录，不阻断主流程）",
                    symbol=signal.get("symbol"),
                    direction=signal.get("direction"),
                    error=str(e),
                )

    async def _resolve_conflicts(
        self,
        short_signals: List[Dict],
        long_signals: List[Dict],
    ) -> None:
        """
        解析双向信号冲突

        若同一币种同时满足做空和做多，优先选择总分较高的一方。

        Args:
            short_signals: 做空信号列表
            long_signals: 做多信号列表
        """
        short_by_symbol = {s["symbol"]: s for s in short_signals}
        long_by_symbol = {s["symbol"]: s for s in long_signals}

        # 收集冲突币种
        conflict_symbols = set(short_by_symbol.keys()) & set(long_by_symbol.keys())

        for symbol in conflict_symbols:
            short_s = short_by_symbol[symbol]
            long_s = long_by_symbol[symbol]

            if short_s["score"] > long_s["score"]:
                # 选择做空，做多标记为冲突
                del long_by_symbol[symbol]
                await self._update_signal_resolution(
                    long_s.get("signal_id"), "conflict",
                )
            elif long_s["score"] > short_s["score"]:
                # 选择做多，做空标记为冲突
                del short_by_symbol[symbol]
                await self._update_signal_resolution(
                    short_s.get("signal_id"), "conflict",
                )
            else:
                # 分数相同，比较技术面
                short_tech = short_s.get("technical_score", 0)
                long_tech = long_s.get("technical_score", 0)
                if short_tech > long_tech:
                    del long_by_symbol[symbol]
                    await self._update_signal_resolution(
                        long_s.get("signal_id"), "conflict",
                    )
                elif long_tech > short_tech:
                    del short_by_symbol[symbol]
                    await self._update_signal_resolution(
                        short_s.get("signal_id"), "conflict",
                    )
                else:
                    # 技术分也相同，比较情绪得分
                    short_sentiment = short_s.get("sentiment_score", 0)
                    long_sentiment = long_s.get("sentiment_score", 0)
                    if short_sentiment > long_sentiment:
                        del long_by_symbol[symbol]
                        await self._update_signal_resolution(
                            long_s.get("signal_id"), "conflict",
                        )
                    elif long_sentiment > short_sentiment:
                        del short_by_symbol[symbol]
                        await self._update_signal_resolution(
                            short_s.get("signal_id"), "conflict",
                        )
                    else:
                        # 都相同，放弃两个
                        del short_by_symbol[symbol]
                        del long_by_symbol[symbol]
                        await self._update_signal_resolution(
                            short_s.get("signal_id"), "conflict",
                        )
                        await self._update_signal_resolution(
                            long_s.get("signal_id"), "conflict",
                        )
                        logger.info("双向信号冲突且无法区分，放弃", symbol=symbol)

        # Capture the actual batch boundary and insertion order. Scoring a symbol
        # earlier does not mean its order existed before conflict resolution.
        ordered_signals = list(short_by_symbol.values()) + list(long_by_symbol.values())
        recorder = getattr(self, 'decision_recorder', None)
        if recorder is not None:
            observed = datetime.now(timezone.utc)
            await safe_record(recorder, recorder.run_id, 'execution_batch',
                {'ordered_signals': ordered_signals}, as_of=observed, available_at=observed)
        # 执行无冲突的信号
        for signal in ordered_signals:
            success = await self.execute_signal(signal)
            # P2-1: 更新信号结果
            if success:
                # B1/B2: 影子模式返回 True，但从未真实成交，必须落库为 'shadow'。
                # 若写 'executed' 会把「未发生的成交」写成事实证据（证据幻觉）。
                resolution = "shadow" if signal.get("shadow_blocked") else "executed"
                if resolution == 'executed':
                    signal['executed'] = True
                # R9: 按 signal_id 精准更新，杜绝宽范围污染
                await self._update_signal_resolution(
                    signal.get("signal_id"), resolution,
                )

    async def _writeback_pnl(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        exit_price: float,
        quantity: float,
        close_order: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        回写平仓盈亏到 trade_records

        计算平仓盈亏并调用 TradeLogger.update_realized_pnl 写入数据库。
        写入失败不影响主流程。

        Args:
            symbol: 交易对
            direction: 方向 ('short'/'long')
            entry_price: 入场价格
            exit_price: 出场价格（用于 PnL 计算）
            quantity: 平仓数量
            close_order: 平仓订单结果（含 orderId），用于精确匹配
        """
        try:
            if entry_price <= 0 or exit_price <= 0 or quantity <= 0:
                logger.warning(
                    "PnL回写参数无效，跳过",
                    symbol=symbol,
                    entry_price=entry_price,
                    exit_price=exit_price,
                    quantity=quantity,
                )
                return

            # 计算 PnL
            direction_upper = "LONG" if direction == "long" else "SHORT"
            close_side = "SELL" if direction == "long" else "BUY"

            order_id = str(close_order.get("orderId") or "") if close_order else ""
            live = getattr(self.binance_client, "testnet", None) is False
            if live:
                if not order_id:
                    return
                from shared.entry_fill_evidence import verified_fill
                order = await self.binance_client.get_order(symbol, int(order_id))
                fills = await self.binance_client.get_user_trades(symbol, order_id=order_id, limit=1000)
                executed, _ = verified_fill(dict(symbol=symbol, side=close_side, order_id=order_id), order, fills)
                if executed != Decimal(str(quantity)):
                    return
                from shared.accounting.account_cutover import account_cutover_ms
                cutover = account_cutover_ms(os.environ.get('TRADE_ACCOUNT_ID', 'default'))
                classic = self.binance_client.use_unified_account is False
                if classic and cutover is None:
                    return
                if cutover is not None and any(
                    (int(receipt['time']) >= cutover) != classic for receipt in [order, *fills]
                ):
                    return
                pnl = sum((Decimal(str(row["realizedPnl"])) for row in fills), Decimal(0))
                if not pnl.is_finite():
                    return
            else:
                pnl = TradeLogger.calculate_pnl(
                    direction=direction_upper,
                    entry_price=Decimal(str(entry_price)),
                    exit_price=Decimal(str(exit_price)),
                    quantity=Decimal(str(quantity)),
                )

            # 获取 trade_logger 实例
            trade_logger = getattr(self.binance_client, 'trade_logger', None)
            if not trade_logger:
                logger.warning("trade_logger 未设置，跳过PnL回写", symbol=symbol)
                return

            await trade_logger.update_realized_pnl(
                order_id=order_id,
                realized_pnl=pnl,
                side=close_side,
                symbol=symbol,
                executed_at=None if live else datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None),
            )

            logger.info(
                "PnL回写成功",
                symbol=symbol,
                direction=direction,
                pnl=float(pnl),
                quantity=quantity,
                order_id=order_id or "fallback",
            )

        except Exception as e:
            logger.warning("PnL回写失败，不影响主流程", symbol=symbol, error=str(e))

    async def _get_actual_pnl_from_binance(
        self,
        symbol: str,
        opened_at: datetime,
        *,
        direction: Optional[str] = None,
        entry_quantity: Optional[float] = None,
    ) -> Optional[Decimal]:
        """
        从币安API获取该持仓的实际已实现盈亏

        仅在收入事件、成交明细和同账户 HRS 订单能逐笔核对时返回实盘值。
        退出成交累计量必须覆盖本轮入场量；缺失、满页或归属歧义均返回 None。

        Args:
            symbol: 交易对
            opened_at: 不可变开仓时刻（UTC datetime）

        Returns:
            实际 PnL 总和（USDT），API 失败或未找到记录返回 None
        """
        try:
            if direction not in ("long", "short") or entry_quantity is None:
                return None
            expected_quantity = Decimal(str(entry_quantity))
            if not expected_quantity.is_finite() or expected_quantity <= 0:
                return None
            close_side = "SELL" if direction == "long" else "BUY"
            # 将开仓时刻转换为毫秒时间戳
            start_ms = int(opened_at.timestamp() * 1000)
            end_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

            from shared.accounting.account_cutover import account_cutover_ms, order_epoch
            account_id = os.environ.get("TRADE_ACCOUNT_ID", "").strip()
            cutover = account_cutover_ms(account_id)
            classic = getattr(self.binance_client, "use_unified_account", True) is False
            if ((classic and (cutover is None or start_ms < cutover))
                    or (not classic and cutover is not None and end_ms >= cutover)):
                return None

            income_records = await self.binance_client.get_income_history(
                start_time=start_ms,
                end_time=end_ms,
                income_type="REALIZED_PNL",
                limit=1000,
            )

            if not isinstance(income_records, list) or len(income_records) >= 1000:
                logger.warning(
                    "收入响应异常或已满页，无法证明实盘PnL完整",
                    symbol=symbol,
                    record_count=len(income_records) if isinstance(income_records, list) else None,
                )
                return None

            relevant = [row for row in income_records if row.get("symbol") == symbol]
            account_id = os.environ.get("TRADE_ACCOUNT_ID", "").strip()
            db = getattr(self, "db", None)
            if not account_id or db is None:
                logger.warning("缺少账户或数据库归属证据，放弃实盘PnL", symbol=symbol)
                return None

            fills = await self.binance_client.get_user_trades(
                symbol, start_time=start_ms, end_time=end_ms, limit=1000,
            )
            if not isinstance(fills, list) or len(fills) >= 1000:
                logger.warning("成交响应异常或已满页，放弃实盘PnL", symbol=symbol)
                return None
            fill_by_id = {}
            seen_fill_ids = set()
            exit_order_ids = set()
            closed_quantity = Decimal("0")
            for fill in fills:
                trade_id = fill.get("id")
                if (trade_id is None or str(trade_id) in seen_fill_ids
                        or (cutover is not None and not start_ms <= int(fill["time"]) <= end_ms)
                        or fill.get("symbol") != symbol or fill.get("side") not in ("BUY", "SELL")):
                    return None
                seen_fill_ids.add(str(trade_id))
                if fill["side"] != close_side:
                    continue
                qty = Decimal(str(fill["qty"]))
                realized = Decimal(str(fill["realizedPnl"]))
                if not qty.is_finite() or qty <= 0 or not realized.is_finite() or fill.get("orderId") is None:
                    return None
                closed_quantity += qty
                exit_order_ids.add(str(fill["orderId"]))
                fill_by_id[str(trade_id)] = fill

            # 持仓数量历史字段为 float，只容忍其一个表示步长，不能采用百分比成交容差。
            expected_float = float(expected_quantity)
            if not math.isfinite(expected_float):
                return None
            representation_error = Decimal(str(math.ulp(expected_float)))
            if abs(closed_quantity - expected_quantity) > representation_error:
                logger.warning("退出成交数量尚未完整，保留待结算状态", symbol=symbol,
                               expected=str(expected_quantity), observed=str(closed_quantity))
                return None

            seen_tran_ids = set()
            matched_trade_ids = set()
            order_ids = set(exit_order_ids)
            total_pnl = Decimal("0")
            for record in relevant:
                tran_id = record.get("tranId")
                trade_id = record.get("tradeId")
                if record.get("incomeType") != "REALIZED_PNL" or record.get("asset") != "USDT":
                    return None
                if (tran_id is None or str(tran_id) in seen_tran_ids
                        or trade_id is None or str(trade_id) not in fill_by_id
                        or str(trade_id) in matched_trade_ids
                        or (cutover is not None and not start_ms <= int(record["time"]) <= end_ms)):
                    return None
                seen_tran_ids.add(str(tran_id))
                matched_trade_ids.add(str(trade_id))
                fill = fill_by_id[str(trade_id)]
                if fill.get("symbol") != symbol or fill.get("orderId") is None:
                    return None
                amount = Decimal(str(record["income"]))
                if amount != Decimal(str(fill["realizedPnl"])):
                    return None
                order_ids.add(str(fill["orderId"]))
                total_pnl += amount

            if any(
                trade_id not in matched_trade_ids
                and Decimal(str(fill.get("realizedPnl", "0"))) != 0
                for trade_id, fill in fill_by_id.items()
            ):
                logger.warning("存在未结算成交，放弃部分实盘PnL", symbol=symbol)
                return None

            rows = await db.fetch_all(
                "SELECT account_id, strategy, order_id, executed_at FROM trading.trade_records "
                "WHERE account_id = $1 AND symbol = $2 AND order_id = ANY($3::text[])",
                account_id, symbol, sorted(order_ids),
            )
            owners = {}
            for row in rows:
                if cutover is not None and order_epoch(row.get("executed_at"), cutover) != ("classic" if classic else "pm"):
                    continue
                owners.setdefault(str(row["order_id"]), set()).add(row["strategy"])
            if classic:
                from shared.condition_orders import classic_owned_algos
                links = await db.fetch_all(
                    "SELECT order_id,strategy,evidence FROM trading.order_strategy_evidence "
                    "WHERE account_id=$1 AND symbol=$2 AND order_id=ANY($3::bigint[]) AND source_kind='classic_algo_link'",
                    account_id, symbol, [int(oid) for oid in order_ids])
                for link in links:
                    oid = str(link['order_id'])
                    payload = link['evidence']
                    if isinstance(payload, str):
                        payload = json.loads(payload)
                    parent_id = int(payload['algo_id'])
                    parent = await self.binance_client.get_algo_order(parent_id)
                    sides = {f.get('side') for f in fills if str(f.get('orderId')) == oid}
                    if (str(parent.get('actualOrderId')) != oid or int(parent['algoId']) != parent_id
                            or parent['algoStatus'] not in ('TRIGGERED','FINISHED') or {parent['side']} != sides
                            or link['strategy'] != 'hrs' or not await classic_owned_algos(
                                self.binance_client, symbol=symbol, orders=[parent])):
                        return None
                    owners.setdefault(oid, set()).add('hrs')
            if any(owners.get(order_id) != {"hrs"} for order_id in order_ids):
                logger.warning("实盘PnL含非 HRS 或无归属订单", symbol=symbol)
                return None

            logger.info(
                "从币安获取实际PnL成功",
                symbol=symbol,
                total_pnl=float(total_pnl),
                match_count=len(relevant),
            )
            return total_pnl

        except Exception as e:
            logger.warning(
                "从币安获取实际PnL失败，等待完整成交证据",
                symbol=symbol,
                error=str(e),
            )
            return None

    async def _calculate_theoretical_total_pnl(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        entry_quantity: float,
        atr: float,
        current_price: float,
        pos: Dict[str, Any],
    ) -> Optional[Decimal]:
        """
        计算理论总 PnL（TP1、TP2、剩余部分合计）

        当无法从币安API获取实际 PnL 时，使用理论计算作为降级方案。
        合并 TP1、TP2、剩余部分为 1 个总值，只写入 1 次。

        Args:
            symbol: 交易对
            direction: 方向 ('short'/'long')
            entry_price: 入场价格
            entry_quantity: 初始入场数量
            atr: ATR 值
            current_price: 当前价格（用于剩余部分的出场价估算）
            pos: 持仓数据字典

        Returns:
            理论总 PnL（USDT），计算失败返回 None
        """
        try:
            if entry_price <= 0 or entry_quantity <= 0:
                return None

            target1_reached = pos.get("target1_reached", False)
            target2_reached = pos.get("target2_reached", False)
            direction_upper = "LONG" if direction == "long" else "SHORT"

            # 从 position_manager 获取 target 配置（已在初始化时从 config.yaml 读取）
            t1_pct = self.position_manager.target1_close_percent
            t2_pct = self.position_manager.target2_close_percent
            t1_mult = self.position_manager.target1_atr_multiplier
            t2_mult = self.position_manager.target2_atr_multiplier

            total_pnl = Decimal("0")
            remaining_qty = entry_quantity

            # TP1 部分
            if target1_reached:
                tp1_qty = entry_quantity * t1_pct
                if direction == "short":
                    tp1_price = entry_price - atr * t1_mult
                else:
                    tp1_price = entry_price + atr * t1_mult
                if tp1_price > 0 and tp1_qty > 0:
                    pnl = TradeLogger.calculate_pnl(
                        direction=direction_upper,
                        entry_price=Decimal(str(entry_price)),
                        exit_price=Decimal(str(tp1_price)),
                        quantity=Decimal(str(tp1_qty)),
                    )
                    total_pnl += pnl
                    remaining_qty -= tp1_qty

            # TP2 部分
            if target2_reached:
                tp2_qty = entry_quantity * t2_pct
                if direction == "short":
                    tp2_price = entry_price - atr * t2_mult
                else:
                    tp2_price = entry_price + atr * t2_mult
                if tp2_price > 0 and tp2_qty > 0:
                    pnl = TradeLogger.calculate_pnl(
                        direction=direction_upper,
                        entry_price=Decimal(str(entry_price)),
                        exit_price=Decimal(str(tp2_price)),
                        quantity=Decimal(str(tp2_qty)),
                    )
                    total_pnl += pnl
                    remaining_qty -= tp2_qty

            # 剩余部分（止损或手动平仓）
            # PositionManager.__init__ 始终初始化 qty_tolerance_absolute，直接访问消除硬编码
            qty_tolerance = self.position_manager.qty_tolerance_absolute
            if remaining_qty > qty_tolerance and current_price > 0:
                pnl = TradeLogger.calculate_pnl(
                    direction=direction_upper,
                    entry_price=Decimal(str(entry_price)),
                    exit_price=Decimal(str(current_price)),
                    quantity=Decimal(str(remaining_qty)),
                )
                total_pnl += pnl

            logger.info(
                "理论PnL计算完成",
                symbol=symbol,
                direction=direction,
                total_pnl=float(total_pnl),
                target1_reached=target1_reached,
                target2_reached=target2_reached,
                remaining_qty=remaining_qty,
            )
            return total_pnl

        except Exception as e:
            logger.warning("理论PnL计算失败", symbol=symbol, error=str(e))
            return None

    async def _writeback_pnl_for_full_close(
        self,
        symbol: str,
        direction: str,
        entry_price: float,
        entry_quantity: float,
        atr: float,
        current_price: float,
        pos: Dict[str, Any],
    ) -> Optional[Decimal]:
        """
        全部平仓时回写完整实际 PnL；证据暂缺则等待下轮重试。

        当 detect_take_profit_fills 检测到全部平仓（tp_result == 0）时，
        优先从币安API获取该持仓的实际已实现盈亏，写入 trade_records。
        API 失败或成交尚未完整结算时返回 None，保留原持仓身份。

        B6a: 返回本次回写使用的已实现盈亏（Decimal），让调用方复用同一值判定
        胜负计数，避免"全平=止盈/止损"的事件名预判错误。

        Args:
            symbol: 交易对
            direction: 方向 ('short'/'long')
            entry_price: 入场价格
            entry_quantity: 初始入场数量
            atr: ATR 值
            current_price: 当前价格（用于剩余部分的出场价估算）
            pos: 持仓数据字典

        Returns:
            本次回写使用的已实现盈亏；计算失败返回 None
        """
        try:
            if entry_price <= 0 or entry_quantity <= 0:
                return None

            trade_logger = getattr(self.binance_client, 'trade_logger', None)
            if not trade_logger:
                return None

            pnl_value: Optional[Decimal] = None
            pnl_source = "exchange_order_matched"

            # 1. 优先从币安 API 获取实际 PnL（B5：取不可变开仓时刻，不受复核延期影响）
            opened_at = pos.get("opened_at")
            if isinstance(opened_at, datetime):
                pnl_value = await self._get_actual_pnl_from_binance(
                    symbol, opened_at, direction=direction, entry_quantity=entry_quantity)
                if pnl_value is not None:
                    pnl_source = "exchange_order_matched"

            # 实际成交尚不可见时保留持仓身份，下轮重试；估值不能驱动实盘风控。
            if pnl_value is None:
                logger.warning("实际平仓盈亏待确认，保留结算状态", symbol=symbol)
                return None

            # 3. 直接插入一条 PnL 汇总记录（条件单成交无 trade_records 可 UPDATE）
            #    只写这一条：亏损时把 STOP_LOSS 标记一并带上，不再额外调用 mark_stop_loss。
            #    旧实现先 insert_pnl_summary 再 mark_stop_loss，而 log_stop_loss 的匹配条件带
            #    `order_type <> 'PNL_SUMMARY'`，必然匹配不到刚写入的汇总记录 → 降级又插一条
            #    金额完全相同的记录，同一笔平仓被记两次（HRS 回撤因此虚高到 100%）。
            #    since 传开仓时间，用于挡住进程重启/监控循环重复命中时的重复回写。
            close_side = "SELL" if direction == "long" else "BUY"
            since_dt: Optional[datetime] = None
            if isinstance(opened_at, datetime):
                since_dt = (
                    opened_at.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
                    if opened_at.tzinfo is not None
                    else opened_at
                )
            success = await trade_logger.insert_pnl_summary(
                realized_pnl=pnl_value,
                symbol=symbol,
                side=close_side,
                executed_at=datetime.now(timezone(timedelta(hours=8))).replace(tzinfo=None),
                close_reason=(
                    trade_logger.CLOSE_REASON_STOP_LOSS if pnl_value < 0 else None
                ),
                since=since_dt,
                pnl_source=pnl_source,
            )

            if success:
                logger.info(
                    "全部平仓PnL回写成功",
                    symbol=symbol,
                    direction=direction,
                    pnl=float(pnl_value),
                    source=pnl_source,
                    is_stop_loss=pnl_value < 0,
                )
            else:
                logger.warning(
                    "全部平仓PnL回写失败",
                    symbol=symbol,
                    direction=direction,
                    pnl=float(pnl_value),
                    source=pnl_source,
                )
                return None

            return pnl_value

        except Exception as e:
            logger.warning("全部平仓PnL回写失败，不影响主流程", symbol=symbol, error=str(e))
            return None

    async def _should_hold_on_time_stop(self, symbol: str, direction: str) -> bool:
        """
        时间止损触发时，重新分析该币种是否仍值得持仓

        获取实时市场数据，调用评分引擎重新评分，若总分 >= hold_threshold
        则继续持仓（重置计时器），否则平仓。

        Args:
            symbol: 交易对
            direction: 持仓方向 ('short' 或 'long')

        Returns:
            True=继续持仓，False=平仓
        """
        try:
            # 1. 获取K线数据
            klines = self._klines_cache.get(symbol, [])
            if len(klines) < self.min_klines:
                klines = await self._warmup_klines(symbol)
                if len(klines) < self.min_klines:
                    logger.info("重新分析：K线数据不足，执行平仓", symbol=symbol)
                    return False
                self._klines_cache[symbol] = klines

            # V2.8: 获取 4h K 线数据用于趋势过滤（EMA 斜率检查）
            klines_4h = self._klines_4h_cache.get(symbol, [])

            # 2. 获取市场数据（OI、资金费率、市值）
            oi_usd = await self.market_data.get_oi_usd(symbol)
            funding_rate = await self.market_data.get_funding_rate(symbol)
            volume_24h = await self.market_data.get_24h_volume(symbol)
            # B4 (D5): 退出侧不阻断 —— require_true_for_entry=False，
            # 代理值也允许进入 scoring_engine（has_market_cap=True）
            # 缺失时 has_market_cap=False，scoring_engine 走 contract fallback，
            # 持仓保护/减仓/退出照常工作（开仓数据要求不能变成无法退出）
            (
                oi_market_cap_ratio,
                has_market_cap,
                _mc_source,
                _mc_value,
            ) = await self._fetch_market_cap_ratio(
                symbol, oi_usd, volume_24h, require_true_for_entry=False,
            )
            if _mc_source not in ("coingecko", "coinmarketcap", "cache_hit"):
                logger.info(
                    "时间止损重新分析：市值来源非真实值，记录但不阻断退出",
                    symbol=symbol, source=_mc_source,
                )

            # 3. 获取形态识别结果
            if direction == "short":
                patterns = self.pattern_recognizer.detect_short_patterns(klines)
            else:
                patterns = self.pattern_recognizer.detect_long_patterns(klines)

            # 4. 执行评分
            score_result = self.scoring_engine.score(
                symbol=symbol,
                direction=direction,
                oi_market_cap_ratio=oi_market_cap_ratio,
                patterns=patterns,
                funding_rate=funding_rate,
                has_market_cap=has_market_cap,
                klines_4h=klines_4h,
            )

            # 5. 判断是否继续持仓（总分 >= hold_threshold，降低门槛）
            should_hold = score_result.total_score >= self._time_stop_hold_threshold
            logger.info(
                "时间止损重新分析完成",
                symbol=symbol,
                direction=direction,
                total_score=score_result.total_score,
                hold_threshold=self._time_stop_hold_threshold,
                should_hold=should_hold,
            )
            return should_hold

        except Exception as e:
            logger.error(
                "时间止损重新分析异常，执行平仓",
                symbol=symbol,
                direction=direction,
                error=str(e),
            )
            return False

    async def _classic_take_profit_change(self, symbol, pos, exchange_qty):
        from shared.condition_orders import confirm_classic_algo_fill

        remaining = Decimal(str(pos.get('remaining_quantity', pos['entry_quantity'])))
        actual = Decimal(str(exchange_qty))
        if actual == remaining:
            return None
        if actual > remaining:
            raise ValueError("账户持仓超过 HRS 可证明的数量")
        confirmed = []
        for level in (1, 2):
            if pos.get(f'target{level}_reached'):
                continue
            algo = self.position_manager.get_algo_id(symbol, f'tp{level}')
            if algo:
                qty = await confirm_classic_algo_fill(self.binance_client, symbol, algo,
                    role='TAKE_PROFIT', tp_level=level, return_quantity=True)
                if qty:
                    confirmed.append((level, qty))
        if remaining - sum((qty for _, qty in confirmed), Decimal(0)) != actual:
            raise ValueError("账户减仓量与 HRS 止盈成交不符")
        for level, qty in confirmed:
            remaining -= qty
            self.position_manager.mark_target_reached(symbol, level, actual_remaining_quantity=float(remaining))
        self.position_manager.sync_tracked_qty(symbol, exchange_qty)
        return confirmed[-1][0]

    async def _get_exchange_position_qty(self, symbol: str) -> Optional[float]:
        """查询交易所该币种的实际持仓数量（绝对值）

        作为「是否仍有持仓」的唯一判据：
        - 返回 >0：确认仍有持仓
        - 返回 0.0：确认已无持仓
        - 返回 None：多次取数均失败，调用方应跳过本轮下单，避免对已不存在的
          持仓下 closePosition 条件单触发 -4509

        瞬时取数失败会按配置做轻量重试，尽量不因一次抖动跳过整轮监控/补单。
        """
        last_err: Optional[Exception] = None
        for attempt in range(self._position_query_max_retries + 1):
            try:
                positions_data = await self.binance_client.get_position(symbol)
                if not isinstance(positions_data, list):
                    raise ValueError("账户持仓清单无效")
                active = [Decimal(str(row["positionAmt"])) for row in positions_data
                          if row["symbol"] == symbol and Decimal(str(row["positionAmt"])) != 0]
                if not active:
                    return 0.0
                if len(active) != 1 or not active[0].is_finite():
                    raise ValueError("交易所持仓方向或数量不明确")
                local = self.position_manager.get_position(symbol)
                if isinstance(local, dict) and local.get("direction") != ("long" if active[0] > 0 else "short"):
                    raise ValueError("交易所持仓与 HRS 跟踪方向不符")
                return float(abs(active[0]))
            except Exception as e:
                last_err = e
                if attempt < self._position_query_max_retries:
                    await asyncio.sleep(self._position_query_retry_delay)
        logger.warning("获取交易所持仓量失败，跳过本轮补单", symbol=symbol, error=str(last_err))
        return None

    async def _enforce_allocation_holdings(self) -> bool:
        positions = self.position_manager.get_all_positions()
        margins = {}
        for symbol, pos in positions.items():
            quantity = pos.get("remaining_quantity", pos.get("entry_quantity", 0))
            margins[symbol] = calc_position_margin(
                quantity, pos.get("entry_price", 0), 1.0, self.trading_executor.leverage
            )

        async def close(symbol: str) -> bool:
            pos = positions[symbol]
            direction = pos.get("direction")
            ticker = await self.binance_client.get_ticker(symbol)
            price = float(ticker.get("lastPrice", 0))
            if price <= 0:
                logger.error("月度额度减仓取价失败", symbol=symbol)
                return False
            result = await self.trading_executor.close_position(
                symbol=symbol, direction=direction, close_percent=1.0,
                reason="月度分配额度超额",
            )
            return await self._finalize_close_if_filled(
                symbol=symbol, direction=direction, result=result,
                entry_price=float(pos.get("entry_price", 0)), exit_price=price,
                quantity=float(pos.get("remaining_quantity", pos.get("entry_quantity", 0))),
                close_reason="月度分配额度超额", pos=pos,
            )

        return await self.capital_mgr.enforce_existing_positions(margins, close)

    async def _position_quantity_step(self, symbol: str) -> Optional[Decimal]:
        """读取执行器缓存的数量步长，失败时使用未取整的保守档位阈值。"""
        try:
            _, step = await self.trading_executor._get_symbol_precision(symbol)
            step = Decimal(str(step))
            return step if step.is_finite() and step > 0 else None
        except Exception:
            return None

    async def _monitor_positions(self) -> None:
        """监控持仓：移动止盈、时间止损"""
        try:
            await self._enforce_allocation_holdings()
        except Exception as e:
            logger.error("月度额度持仓检查失败，继续持仓保护", error=str(e), exc_info=True)
        positions = self.position_manager.get_all_positions()
        if not positions:
            return

        for symbol, pos in list(positions.items()):
            try:
                direction = pos.get("direction")
                entry_price = pos.get("entry_price", 0)
                entry_quantity = pos.get("entry_quantity", 0)
                atr = pos.get("atr", 0)

                # 获取当前价格（使用公开API）
                ticker = await self.binance_client.get_ticker(symbol)
                current_price = float(ticker.get("lastPrice", 0))

                # 更新最佳价格
                self.position_manager.update_best_price(symbol, current_price)

                # P1-6: 使用 detect_take_profit_fills() 检测止盈单成交
                # 2026-10-10 修复：先取交易所实际持仓，作为「是否仍有持仓」的唯一判据。
                # 取数失败（None）时不再盲目补单，避免对已不存在的持仓下 closePosition 条件单（-4509）。
                position_open = False
                tp_result: Optional[int] = None
                pos_amt = await self._get_exchange_position_qty(symbol)
                if pos_amt is not None:
                    position_open = pos_amt > 0
                    try:
                        # 调用 position_manager 的止盈检测方法
                        if self.binance_client.use_unified_account is False and position_open:
                            tp_result = await self._classic_take_profit_change(symbol, pos, pos_amt)
                        else:
                            tp_result = self.position_manager.detect_take_profit_fills(
                                symbol, pos_amt, quantity_step=await self._position_quantity_step(symbol))
                    except Exception as e:
                        logger.warning("止盈成交检测失败", symbol=symbol, error=str(e))
                        continue

                    if tp_result == 0:
                        # B6a: 全部平仓——回写 PnL 并按真实已实现盈亏判定胜负
                        close_pnl = await self._writeback_pnl_for_full_close(
                            symbol=symbol,
                            direction=direction,
                            entry_price=entry_price,
                            entry_quantity=entry_quantity,
                            atr=atr,
                            current_price=current_price,
                            pos=pos,
                        )
                        if not await self._account_position_close(
                            symbol, pos, close_pnl, current_price, "全平仓"
                        ):
                            continue
                        if not await self._clear_flat_protection(symbol):
                            continue
                        self.position_manager.remove_position(symbol)
                        await self._reconcile_closed_position(symbol)

                        await self._save_state()
                        if self._should_unregister(symbol):
                            await self._unregister_single_symbol(symbol)
                        continue  # 跳过后续检查

                    if tp_result in (1, 2):
                        await self._save_state()

                # V2.11: 移动止损定期更新（tp2_reached后每次监控循环重建）
                # 根因：update_best_price() 每次循环都更新内存中的 best_price，
                # 但 Binance 上的 trailing stop 条件单只在 TP2 首次成交时创建一次，
                # 之后不再更新，导致移动止损"挂在高位不动"。
                # 修复：target2_reached=True 时每次 monitor 都重建，
                # best_price 已在 line 1761 更新过，所以重建出的止损价是最新的。
                # 2026-10-10 修复：仅当确认交易所仍有持仓（position_open）时才补单，
                # 否则对幽灵持仓反复下 closePosition 单会持续触发 -4509。
                need_replenish = position_open and (
                    tp_result in (1, 2) or pos.get("target2_reached", False)
                )
                if need_replenish:
                    try:
                        await self._replenish_single_position(symbol)
                    except Exception as replenish_err:
                        logger.warning(
                            "保护单补充失败（下次循环重试）",
                            symbol=symbol,
                            error=str(replenish_err),
                        )

                # 检查时间止损
                if self.position_manager.check_time_stop(symbol):
                    # V2.8: 时间止损时重新分析，判断是否继续持仓
                    if self._time_stop_reanalyze_enabled:
                        should_hold = await self._should_hold_on_time_stop(symbol, direction)
                        if should_hold:
                            self.position_manager.reset_time_stop(symbol)
                            logger.info("时间止损重新分析：继续持仓", symbol=symbol)
                            continue

                    order_result = await self.trading_executor.close_position(
                        symbol=symbol,
                        direction=direction,
                        close_percent=1.0,
                        reason="时间止损",
                    )
                    # R04：仅完全成交才回写盈亏/撤单/删仓；失败或部分成交则保留仓位并告警，
                    # 由守卫内部按情况重建保护，下一周期幂等重试
                    # H6 修复：传 pos 让 _finalize_close_if_filled 在全平后补 PNL_SUMMARY 汇总写入
                    # B6a：_finalize_close_if_filled 内部把 pnl_value 存进 pos['_last_close_pnl']
                    if not await self._finalize_close_if_filled(
                        symbol=symbol,
                        direction=direction,
                        result=order_result,
                        entry_price=entry_price,
                        exit_price=current_price,
                        quantity=entry_quantity,
                        close_reason="时间止损",
                        pos=pos,
                    ):
                        continue

                    await self._save_state()

                    # P2-4: 发送止损通知
                    await self._send_position_close_notification(
                        symbol, direction, "时间止损", current_price, entry_price
                    )

                    # H6 修复：不再调 mark_stop_loss
                    # 原 mark_stop_loss → log_stop_loss 会尝试给明细行打标，但明细行 order_type <> PNL_SUMMARY 条件
                    # 匹配不到刚写入的 STOP_LOSS 汇总行 → fallback 又插一条金额相同的 STOP_LOSS 行 → 双写
                    # 现 _finalize_close_if_filled 内 _writeback_pnl_for_full_close 在 pnl<0 时自动带 close_reason='STOP_LOSS'
                    # （close_reason 参数由 _writeback_pnl_for_full_close 内部按 pnl 符号决定），无需额外打标

                    # 平仓后检查是否需要注销K线服务
                    if self._should_unregister(symbol):
                        await self._unregister_single_symbol(symbol)
                    continue

                # 检查移动止盈
                if self.position_manager.check_trailing_stop(symbol, current_price):
                    remaining_qty = pos.get("remaining_quantity", 0)
                    if remaining_qty > 0:
                        order_result = await self.trading_executor.close_position(
                            symbol=symbol,
                            direction=direction,
                            close_percent=1.0,
                            reason="移动止盈",
                        )
                        # R04：仅完全成交才回写盈亏/撤单/删仓；失败或部分成交则保留仓位并告警
                        # H6 修复：传 pos 让 _finalize_close_if_filled 在全平后补 PNL_SUMMARY 汇总写入
                        # B6a：_finalize_close_if_filled 内部把 pnl_value 存进 pos['_last_close_pnl']
                        if not await self._finalize_close_if_filled(
                            symbol=symbol,
                            direction=direction,
                            result=order_result,
                            entry_price=entry_price,
                            exit_price=current_price,
                            quantity=remaining_qty,
                            close_reason="移动止盈",
                            pos=pos,
                        ):
                            continue

                        # B6a: 移动止盈虽命名为"止盈"，但极端行情下回撤可能超过入场价
                        # 导致净亏损（闪崩/ATR 突增）。这里按实际净盈亏符号判定胜负，
                        # 不再假设"移动止盈=盈利"。
                        await self._save_state()

                        # P2-4: 发送止盈通知
                        await self._send_position_close_notification(
                            symbol, direction, "移动止盈", current_price, entry_price
                        )

                        # 平仓后检查是否需要注销K线服务
                        if self._should_unregister(symbol):
                            await self._unregister_single_symbol(symbol)
                        continue

                # 检查黑名单监控
                self.risk_manager.check_blacklist_monitor(symbol, current_price)

            except Exception as e:
                logger.error("监控持仓失败", symbol=symbol, error=str(e))

    async def _send_cycle_summary(
        self,
        short_signals: List[Dict],
        long_signals: List[Dict],
        active_symbols: List[str],
        short_candidates: List[str] = None,
        long_candidates: List[str] = None,
    ) -> None:
        """发送周期评分汇总通知"""
        # P2-4: 检查通知开关
        if not self._should_notify("cycle_summary"):
            return

        try:
            lines = ["【HRS策略周期汇总】"]
            lines.append(f"时间: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
            lines.append(f"活跃候选币种: {len(active_symbols)}")
            if short_candidates:
                lines.append(f"做空候选 ({len(short_candidates)}): {', '.join(short_candidates)}")
            if long_candidates:
                lines.append(f"做多候选 ({len(long_candidates)}): {', '.join(long_candidates)}")
            all_signals = short_signals + long_signals
            shadow_count = sum(self._is_shadow_entry_mode(
                s.get('entry_mode', 'standard'), s.get('signal_origin')) for s in all_signals)
            executed_count = sum(bool(s.get('executed')) for s in all_signals)
            lines.append(f"评分信号: 做空 {len(short_signals)}，做多 {len(long_signals)}")
            lines.append(f"本轮结果: 实盘开仓 {executed_count}，影子不下单 {shadow_count}，"
                         f"其他未开仓 {len(all_signals)-executed_count-shadow_count}")
            lines.append("")

            if short_signals:
                lines.append("--- 做空信号 ---")
                for s in short_signals:
                    status = ('影子，不下单' if self._is_shadow_entry_mode(
                        s.get('entry_mode', 'standard'), s.get('signal_origin'))
                        else '已开仓' if s.get('executed') else '未开仓')
                    lines.append(f"  {s['symbol']}: 评分 {s['score']:.1f}（{status}）")

            if long_signals:
                lines.append("--- 做多信号 ---")
                for s in long_signals:
                    status = ('影子，不下单' if self._is_shadow_entry_mode(
                        s.get('entry_mode', 'standard'), s.get('signal_origin'))
                        else '已开仓' if s.get('executed') else '未开仓')
                    lines.append(f"  {s['symbol']}: 评分 {s['score']:.1f}（{status}）")

            if not short_signals and not long_signals:
                lines.append("本轮无开仓信号")

            await self.notification_client.send(
                message="\n".join(lines),
                level="info",
                project="hrs",
            )
        except Exception as e:
            logger.warning("发送周期汇总失败", error=str(e))

    # ==================== V2.4: LV-RM 低波动反转模块 ====================

    # ==================== V2.5: LV-RM 独立运行 ====================

    @capture_cycle
    async def _run_lv_rm_only_cycle(self) -> None:
        """
        V2.5: 候选池为空时的轻量级循环

        仅执行 LV-RM 扫描，跳过标准模式/EMM 评分。
        确保候选池为空时 LV-RM 仍然可以正常工作。
        """
        logger.info("候选池为空，运行 LV-RM 独立检查")
        lv_rm_config = self.config.get("lv_rm", {})
        if not lv_rm_config.get("enabled", True):
            logger.debug("LV-RM 未启用，跳过")
            await record_stage(self, 'scan_denial', {'reason': 'lv_rm_disabled'})
            return

        # B2: 用具名列表承接 LV-RM 信号，并进入统一收尾链
        # （_finalize_and_execute_signals）——抽取前此处把信号直接丢进临时 [] ，
        # 导致空池期间 LV-RM 产出的信号永远不会被落库/执行（信号黑洞）。
        short_signals: List[Dict] = []
        long_signals: List[Dict] = []
        try:
            low_vol_symbols = await self.candidate_pool.get_lv_rm_scan_range()
            if low_vol_symbols:
                # R1: 空池路径 → signal_origin="empty_pool"
                await self._check_lv_rm_entries(
                    low_vol_symbols, short_signals, long_signals,
                    signal_origin="empty_pool",
                )
            else:
                logger.debug("LV-RM 无低波动候选币种")
                await record_stage(self, 'scan_denial', {'reason': 'lv_rm_empty_scan_range'})
        except Exception as e:
            logger.error("LV-RM 独立检查失败", error=str(e))

        # 空池路径没有标准/EMM 信号源，LV-RM 已在上方扫描，故不再追加
        await self._finalize_and_execute_signals(
            short_signals,
            long_signals,
            source_symbols=[],
        )

    async def _check_lv_rm_entries(
        self,
        low_vol_symbols: List[str],
        short_signals: List[Dict],
        long_signals: List[Dict],
        signal_origin: str = "nonempty_pool",
    ) -> None:
        """
        V2.4 (R1): 检查LV-RM低波动反转信号

        对低波动候选币种执行LV-RM评分，检查入场条件。

        Args:
            low_vol_symbols: 低波动币种列表
            short_signals: 做空信号列表（标准模式，将被追加）
            long_signals: 做多信号列表（标准模式，将被追加）
            signal_origin: 信号来源（"empty_pool" / "nonempty_pool"），
                           用于区分 lv_rm 信号是否应影子化（R1）。
                           默认 "nonempty_pool"（保持原政策），内部两入口显式传参。
        """
        lv_rm_config = self.config.get("lv_rm", {})
        scan_config = lv_rm_config.get("scan", {})
        concurrency_limit = scan_config.get("api_concurrency_limit", 10)

        logger.info(
            "开始LV-RM低波动反转检查",
            symbol_count=len(low_vol_symbols),
            concurrency_limit=concurrency_limit,
        )

        recorder = getattr(self, 'decision_recorder', None)
        if recorder is not None:
            observed = datetime.now(timezone.utc)
            await safe_record(recorder, recorder.run_id, 'lv_rm_scan_scope',
                {'symbols': list(low_vol_symbols), 'signal_origin': signal_origin},
                as_of=observed, available_at=observed)
        # 每轮 LV-RM 扫描先批量刷新真实市值，避免缓存过期后并发逐币请求。
        await self.market_data.preload_market_caps(low_vol_symbols)

        # 并发检查所有低波动币种
        semaphore = asyncio.Semaphore(concurrency_limit)

        async def check_symbol(symbol: str):
            async with semaphore:
                terminal_reason = 'analysis_error'
                audit_inputs = None
                try:
                    # 已在标准模式中检查过的币种跳过
                    if symbol in self.candidate_pool.get_short_candidates() or \
                       symbol in self.candidate_pool.get_long_candidates():
                        terminal_reason = 'standard_candidate_overlap'
                        return

                    # 检查熔断
                    if self.risk_manager.is_circuit_breaker_active(symbol):
                        terminal_reason = 'symbol_circuit_breaker'
                        return

                    klines, klines_4h = await self._prepare_decision_klines(symbol)
                    audit_inputs = {'klines_1h': klines, 'klines_4h': klines_4h}

                    current_close = float(klines[-1].get("close", 0))
                    current_open_time = klines[-1].get("open_time", 0)
                    current_close_time = current_open_time + KLINE_INTERVAL_MS.get(self.kline_interval, 3600000)

                    # B1/B2: 1h 涨跌幅只算一次，供做空/做多两个信号共用（禁止重复实现）
                    price_change_1h = self._calc_price_change_1h(klines)

                    # 获取OI和资金费率
                    oi_usd = await self.market_data.get_oi_usd(symbol)
                    funding_rate = await self.market_data.get_funding_rate(symbol, at_time=current_close_time)
                    volume_24h = await self.market_data.get_24h_volume(symbol)
                    # B4 (D4): LV-RM 开仓侧只用真实市值（与 analyze 同口径）
                    (
                        oi_market_cap_ratio,
                        has_market_cap,
                        _mc_source,
                        _mc_value,
                    ) = await self._fetch_market_cap_ratio(
                        symbol, oi_usd, volume_24h, require_true_for_entry=True,
                    )

                    # LV-RM 评分（做空）
                    score = await self.scoring_engine.score_lv_rm(
                        symbol=symbol,
                        direction="short",
                        oi_market_cap_ratio=oi_market_cap_ratio,
                        funding_rate=funding_rate,
                        has_market_cap=has_market_cap,
                        klines_1h=klines,
                        klines_4h=klines_4h,
                    )
                    should_entry_short = self.scoring_engine.should_entry(score)

                    # LV-RM 评分（做多）
                    score_long = await self.scoring_engine.score_lv_rm(
                        symbol=symbol,
                        direction="long",
                        oi_market_cap_ratio=oi_market_cap_ratio,
                        funding_rate=funding_rate,
                        has_market_cap=has_market_cap,
                        klines_1h=klines,
                        klines_4h=klines_4h,
                    )
                    should_entry_long = self.scoring_engine.should_entry(score_long)
                    terminal_reason = 'scored'
                    recorder = getattr(self, 'decision_recorder', None)
                    if recorder is not None:
                        observed = datetime.now(timezone.utc)
                        await safe_record(recorder, recorder.run_id, 'lv_rm_analysis', {
                            'signal_origin': signal_origin, 'klines_1h': klines, 'klines_4h': klines_4h,
                            'oi_usd': oi_usd, 'funding_rate': funding_rate, 'volume_24h': volume_24h,
                            'market_cap': _mc_value, 'market_cap_source': _mc_source,
                            'short_score': score.to_dict(), 'long_score': score_long.to_dict(),
                            'short_should_entry': should_entry_short, 'long_should_entry': should_entry_long,
                        }, as_of=observed, available_at=observed, symbol=symbol)

                    if should_entry_short:
                        # P2-6: 已有持仓时不产生新信号（不加仓）
                        if self.position_manager.has_position(symbol):
                            logger.debug("LV-RM: 该币种已有持仓，跳过做空信号", symbol=symbol)
                        else:
                            self._record_signal_timestamp(symbol, "short")
                            short_signals.append({
                                "symbol": symbol,
                                "direction": "short",
                                "score": score.total_score,
                                "technical_score": score.technical_score,
                                "sentiment_score": score.sentiment_score,
                                "current_price": current_close,
                                "klines": klines,
                                "price_change_1h": price_change_1h,  # 组合级熔断单币轨
                                "entry_mode": "lv_rm",
                                "bb_position": score.bb_position,
                                "rsi_value": score.rsi_value,
                                "signal_origin": signal_origin,  # R1: 区分 empty_pool / nonempty_pool
                            })
                    else:
                        self._clear_signal_timestamp(symbol, "short")

                    if should_entry_long:
                        # P2-6: 已有持仓时不产生新信号（不加仓）
                        if self.position_manager.has_position(symbol):
                            logger.debug("LV-RM: 该币种已有持仓，跳过做多信号", symbol=symbol)
                        else:
                            self._record_signal_timestamp(symbol, "long")
                            long_signals.append({
                                "symbol": symbol,
                                "direction": "long",
                                "score": score_long.total_score,
                                "technical_score": score_long.technical_score,
                                "sentiment_score": score_long.sentiment_score,
                                "current_price": current_close,
                                "klines": klines,
                                "price_change_1h": price_change_1h,  # 组合级熔断单币轨
                                "entry_mode": "lv_rm",
                                "bb_position": score_long.bb_position,
                                "rsi_value": score_long.rsi_value,
                                "signal_origin": signal_origin,  # R1: 区分 empty_pool / nonempty_pool
                            })
                    else:
                        self._clear_signal_timestamp(symbol, "long")

                except KlineHistoryUnavailable as exc:
                    terminal_reason = exc.reason
                    logger.warning('HRS LV-RM数据未就绪', symbol=symbol, reason=exc.reason)
                except Exception as e:
                    logger.error("LV-RM分析失败", symbol=symbol, error=str(e))
                finally:
                    recorder = getattr(self, 'decision_recorder', None)
                    if recorder is not None:
                        observed = datetime.now(timezone.utc)
                        await safe_record(recorder, recorder.run_id, 'lv_rm_candidate_outcome', {
                            'reason': terminal_reason, 'signal_origin': signal_origin,
                            'klines_1h': audit_inputs['klines_1h'] if audit_inputs is not None else self._klines_cache.get(symbol, []),
                            'klines_4h': audit_inputs['klines_4h'] if audit_inputs is not None else self._klines_4h_cache.get(symbol, []),
                        }, as_of=observed, available_at=observed, symbol=symbol)

        await asyncio.gather(*[check_symbol(s) for s in low_vol_symbols])

    async def _align_to_hour(self) -> None:
        """对齐到每小时第N分钟（从配置读取）"""
        now = datetime.now(timezone.utc)
        target_minute = self.align_minute
        next_run = now.replace(minute=target_minute, second=0, microsecond=0)
        if now.minute >= target_minute:
            next_run += timedelta(hours=1)
        wait_seconds = (next_run - now).total_seconds()
        if wait_seconds > 0:
            logger.info(f"对齐到每小时第{target_minute}分钟，等待 {wait_seconds:.0f} 秒")
            await self._wait_with_timeout_recovery(wait_seconds)

    async def _execute_ddl_safe(self, sql: str) -> bool:
        """安全执行单条幂等 DDL：失败仅记日志，绝不抛异常中断后续 DDL

        用于 _ensure_db_schema 内部的幂等 CREATE/ALTER，
        避免生产环境数据库账号权限不足时中断整段建表流程。

        Returns:
            True 表示 DDL 成功执行；False 表示执行失败（异常被吞掉）。
            空 SQL 等边缘异常也返回 False，调用方不会感知异常。
        """
        try:
            # 指纹计算放在 try 内：空 SQL 时 splitlines()[0] 会 IndexError，
            # 不应反噬调用方（空 SQL 本身也是一种应计失败的异常输入）。
            fingerprint = sql.strip().splitlines()[0][:80]
        except IndexError:
            fingerprint = sql.strip()[:80] or "<empty>"
        try:
            await self.db.execute_ddl(sql)
            return True
        except Exception as exc:
            logger.error(
                "幂等DDL执行失败",
                ddl=fingerprint,
                error=str(exc),
            )
            # 防御性初始化：_execute_ddl_safe 可能在 _ensure_db_schema 之外被单独调用（如单元测试），
            # 此时实例尚未经过 __init__，_schema_ddl_failures 属性不存在。
            self._schema_ddl_failures = getattr(self, "_schema_ddl_failures", 0) + 1
            return False

    async def _ensure_schema_exists(self) -> None:
        """确保 hrs schema 存在，失败只记录不抛异常

        先查询 information_schema.schemata（纯 SELECT，不触发 CREATE 权限）：
        - 已存在：直接返回
        - 不存在：尝试 CREATE SCHEMA IF NOT EXISTS；若权限不足则
          记录可操作提示（由 DBA 执行 database/postgres/init-scripts/14-hrs-schema.sql），
          然后 return 让后续依赖 schema 的幂等 DDL 继续尝试。
        """
        try:
            row = await self.db.fetch_one(
                "SELECT 1 AS exists_flag FROM information_schema.schemata "
                "WHERE schema_name = $1",
                "hrs",
            )
        except Exception as exc:
            logger.warning(
                "查询 information_schema.schemata 失败，按 schema 缺失处理",
                error=str(exc),
            )
            row = None

        if row is not None:
            return

        try:
            await self.db.execute_ddl("CREATE SCHEMA IF NOT EXISTS hrs")
        except Exception as exc:
            # asyncpg 异常对象有 sqlstate 属性；非 asyncpg 异常可能没有——
            # 用 getattr 安全取值，取不到就归为"未知原因"分支，避免 KeyError 反噬。
            sqlstate = getattr(exc, "sqlstate", None)
            if sqlstate == "42501":
                # PostgreSQL 42501 = insufficient_privilege：确认是权限问题
                logger.error(
                    "hrs schema 缺失且建库失败",
                    hint="检测到权限不足(42501)，请由 DBA 执行 database/postgres/init-scripts/14-hrs-schema.sql",
                    error=str(exc),
                )
            else:
                # 其他未知原因（网络、语法、连接问题等），只记原文
                logger.error(
                    "hrs schema 缺失且建库失败",
                    error=str(exc),
                )
            self._schema_ddl_failures = getattr(self, "_schema_ddl_failures", 0) + 1

    async def _ensure_db_schema(self) -> None:
        """确保数据库schema和表结构存在

        所有 DDL 都经 _execute_ddl_safe / _ensure_schema_exists 幂等封装，
        单条失败只记日志不抛异常，避免账号权限不足时阻断后续 DDL。

        每次调用前重置 _schema_ddl_failures，结束时按计数字段日志：
        - 0 → info "数据库Schema初始化完成"
        - >0 → error "数据库Schema初始化存在未完成项"（附计数与 hint）
        """
        try:
            self._schema_ddl_failures = 0
            await self._ensure_schema_exists()

            await self._execute_ddl_safe("""
                CREATE TABLE IF NOT EXISTS hrs.hrs_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT,
                    updated_at BIGINT
                )
            """)

            # B5: 生命周期元数据列与建表共用 _POSITION_LIFECYCLE_COLUMNS，避免两处定义漂移
            lifecycle_columns_sql = ",\n                    ".join(
                f"{name} {col_type}" for name, col_type in _POSITION_LIFECYCLE_COLUMNS.items()
            )
            await self._execute_ddl_safe(f"""
                CREATE TABLE IF NOT EXISTS hrs.hrs_positions (
                    symbol TEXT,
                    direction TEXT,
                    entry_price DOUBLE PRECISION,
                    quantity DOUBLE PRECISION,
                    entry_time BIGINT,         -- 回滚兼容别名（值 = opened_at），非独立语义字段
                    algo_ids JSONB,            -- FR-06: 条件单 algoId 映射 {{role: algoId}}
                    remaining_quantity DOUBLE PRECISION,  -- 剩余数量（随止盈缩减）
                    target1_reached BOOLEAN,              -- TP1 是否达成
                    target2_reached BOOLEAN,              -- TP2 是否达成
                    {lifecycle_columns_sql},
                    PRIMARY KEY (symbol, direction)
                )
            """)

            # FR-06: 幂等迁移（存量库升级关键：为 hrs_positions 补齐 algo_ids 列）
            await self._execute_ddl_safe("""
                ALTER TABLE hrs.hrs_positions ADD COLUMN IF NOT EXISTS algo_ids JSONB
            """)

            # 2026-10-10: 幂等迁移（持久化 remaining_quantity 与止盈目标标记，
            # 避免重启后目标标记丢失、remaining_quantity 与交易所不自洽）
            await self._execute_ddl_safe("""
                ALTER TABLE hrs.hrs_positions ADD COLUMN IF NOT EXISTS remaining_quantity DOUBLE PRECISION
            """)
            await self._execute_ddl_safe("""
                ALTER TABLE hrs.hrs_positions ADD COLUMN IF NOT EXISTS target1_reached BOOLEAN
            """)
            await self._execute_ddl_safe("""
                ALTER TABLE hrs.hrs_positions ADD COLUMN IF NOT EXISTS target2_reached BOOLEAN
            """)

            # B5: 幂等迁移（补齐生命周期元数据列；列清单与建表共用同一份定义）
            for column, col_type in _POSITION_LIFECYCLE_COLUMNS.items():
                await self._execute_ddl_safe(
                    f"ALTER TABLE hrs.hrs_positions ADD COLUMN IF NOT EXISTS {column} {col_type}"
                )

            await self._execute_ddl_safe("""
                CREATE TABLE IF NOT EXISTS hrs.hrs_orders (
                    order_id BIGINT PRIMARY KEY,
                    symbol TEXT,
                    type TEXT,
                    trigger_price DOUBLE PRECISION,
                    quantity DOUBLE PRECISION,
                    placed_time BIGINT
                )
            """)

            await self._execute_ddl_safe("""
                CREATE TABLE IF NOT EXISTS hrs.hrs_blacklist (
                    symbol TEXT PRIMARY KEY,
                    reason TEXT,
                    blocked_at BIGINT
                )
            """)

            await self._execute_ddl_safe("""
                CREATE TABLE IF NOT EXISTS hrs.hrs_state (
                    state_key TEXT PRIMARY KEY,
                    state_data JSONB,
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            # V1.9 新增：1h K线缓存表
            await self._execute_ddl_safe("""
                CREATE TABLE IF NOT EXISTS hrs.hrs_klines_1h (
                    symbol TEXT NOT NULL,
                    open_time BIGINT NOT NULL,
                    open DOUBLE PRECISION,
                    high DOUBLE PRECISION,
                    low DOUBLE PRECISION,
                    close DOUBLE PRECISION,
                    volume DOUBLE PRECISION,
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (symbol, open_time)
                )
            """)

            # V1.9 新增：4h K线缓存表（由1h合成）
            await self._execute_ddl_safe("""
                CREATE TABLE IF NOT EXISTS hrs.hrs_klines_4h (
                    symbol TEXT NOT NULL,
                    open_time BIGINT NOT NULL,
                    open DOUBLE PRECISION,
                    high DOUBLE PRECISION,
                    low DOUBLE PRECISION,
                    close DOUBLE PRECISION,
                    volume DOUBLE PRECISION,
                    updated_at TIMESTAMPTZ DEFAULT NOW(),
                    PRIMARY KEY (symbol, open_time)
                )
            """)

            # V1.9 新增：活跃币种注册表
            await self._execute_ddl_safe("""
                CREATE TABLE IF NOT EXISTS hrs.hrs_active_symbols (
                    symbol TEXT PRIMARY KEY,
                    registered_at TIMESTAMPTZ DEFAULT NOW(),
                    updated_at TIMESTAMPTZ DEFAULT NOW()
                )
            """)

            # V2.0 新增：信号日志表（P2-1 独立表持久化）
            # R9: entry_mode / signal_origin 两列——方案 A 归属隔离的建表声明（本轮不 apply）
            await self._execute_ddl_safe("""
                CREATE TABLE IF NOT EXISTS hrs.hrs_signals (
                    id BIGSERIAL PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    total_score DOUBLE PRECISION,
                    technical_score DOUBLE PRECISION,
                    sentiment_score DOUBLE PRECISION,
                    contract_score DOUBLE PRECISION,
                    current_price DOUBLE PRECISION,
                    triggered_at TIMESTAMPTZ DEFAULT NOW(),
                    status TEXT DEFAULT 'triggered',
                    resolution TEXT,
                    resolved_at TIMESTAMPTZ,
                    entry_mode TEXT,
                    signal_origin TEXT
                )
            """)
            # 信号日志索引
            await self._execute_ddl_safe("""
                CREATE INDEX IF NOT EXISTS idx_hrs_signals_symbol_time
                ON hrs.hrs_signals (symbol, triggered_at DESC)
            """)
            await self._execute_ddl_safe("""
                CREATE INDEX IF NOT EXISTS idx_hrs_signals_status
                ON hrs.hrs_signals (status)
            """)

            # V2.4: LV-RM 字段
            await self._execute_ddl_safe("""
                ALTER TABLE hrs.hrs_signals
                ADD COLUMN IF NOT EXISTS bb_position DOUBLE PRECISION
            """)
            await self._execute_ddl_safe("""
                ALTER TABLE hrs.hrs_signals
                ADD COLUMN IF NOT EXISTS rsi_value DOUBLE PRECISION
            """)

            # R9: 归属隔离字段——幂等补齐存量库（本轮不 apply 迁移）
            await self._execute_ddl_safe("""
                ALTER TABLE hrs.hrs_signals ADD COLUMN IF NOT EXISTS entry_mode TEXT
            """)
            await self._execute_ddl_safe("""
                ALTER TABLE hrs.hrs_signals ADD COLUMN IF NOT EXISTS signal_origin TEXT
            """)

            # 按 _schema_ddl_failures 计数分流日志
            if self._schema_ddl_failures == 0:
                logger.info("数据库Schema初始化完成")
            else:
                logger.error(
                    "数据库Schema初始化存在未完成项",
                    failed_count=self._schema_ddl_failures,
                    hint="详见上方「幂等DDL执行失败」日志",
                )
        except Exception as e:
            logger.error(
                "hrs Schema 初始化存在未完成项",
                detail="外层 try/except 兜底；单条 DDL 失败已由 _execute_ddl_safe 独立记录",
                error=str(e),
            )

    def _apply_position_row(self, row: Dict[str, Any]) -> None:
        """将 hrs_positions 单行恢复为内存持仓（B5：开仓/复核时刻分离 + D9 旧仓标记）

        Args:
            row: hrs_positions 查询结果行
        """
        pm = self.position_manager
        symbol = row["symbol"]
        # D9: 优先读 opened_at；缺失时回退 entry_time（旧行可能已被旧版 reset 覆盖，需标不确定）
        opened_at = _ms_to_datetime(row.get("opened_at")) or _ms_to_datetime(row.get("entry_time"))
        entry_mode = row.get("entry_mode") or None
        raw_exit_ratios = row.get('exit_ratios')
        exit_ratios = None
        if raw_exit_ratios is not None:
            try:
                values = json.loads(raw_exit_ratios) if isinstance(raw_exit_ratios, str) else raw_exit_ratios
                if not isinstance(values, (list, tuple)) or len(values) != 2:
                    raise ValueError('invalid exit ratio shape')
                exit_ratios = tuple(Decimal(str(value)) for value in values)
                first, second = exit_ratios
                if (not first.is_finite() or not second.is_finite() or first <= 0
                        or second < 0 or first + second > 1):
                    raise ValueError('invalid exit ratio values')
            except (ValueError, TypeError, ArithmeticError) as exc:
                logger.error('HRS 持仓出场方案无效，保留原保护单并拒绝自动重建',
                             symbol=symbol, error=str(exc))
                exit_ratios = (Decimal('NaN'), Decimal('NaN'))
        frozen = row.get('exit_plan')
        plan_invalid = False
        if frozen is not None:
            try:
                frozen = json.loads(frozen) if isinstance(frozen, str) else frozen
                frozen = validate_exit_plan(frozen)
            except (ValueError, TypeError):
                plan_invalid = True
                logger.error('HRS 持仓退出参数损坏，保留跟踪及现有保护，拒绝默认参数重建', symbol=symbol)
        pm.add_position(
            symbol=symbol,
            direction=row["direction"],
            entry_price=float(row["entry_price"]),
            quantity=float(row["quantity"]),
            atr=0.0,  # ATR 后续分析时更新
            entry_mode=entry_mode,
            opened_at=opened_at,
            risk_stop_price=row.get("risk_stop_price"),
            exit_ratios=exit_ratios,
            exit_plan=frozen if not plan_invalid else None,
        )
        pos = pm.get_position(symbol)
        if pos is None:
            return
        if plan_invalid:
            pos['exit_plan'] = frozen if frozen is not None else {'invalid_exit_plan': True}
            pos['exit_plan_invalid'] = True
        # 真实开仓时刻或入场模式缺失 → 打标记，不编造
        pos["opening_time_uncertain"] = (
            bool(row.get("opening_time_uncertain")) or row.get("opened_at") is None
        )
        pos["entry_mode_unknown"] = bool(row.get("entry_mode_unknown")) or entry_mode is None
        pos["position_id"] = row.get("position_id") or pos["position_id"]
        pos["entry_config_hash"] = row.get("entry_config_hash")  # 存量 NULL 保持 None，不编造
        next_review_at = _ms_to_datetime(row.get("next_review_at"))
        if next_review_at is not None:
            pos["next_review_at"] = next_review_at
        # FR-06: 恢复 algo_ids 映射（兼容 dict 或 str 存储）
        if row.get("algo_ids"):
            algo_ids = row["algo_ids"]
            pos["algo_ids"] = (json.loads(algo_ids) if isinstance(algo_ids, str) else algo_ids) or {}
        # 2026-10-10: 恢复 remaining_quantity 与止盈目标标记，存量行 NULL 时保持 add_position 默认
        if row.get("remaining_quantity") is not None:
            pos["remaining_quantity"] = float(row["remaining_quantity"])
            pm.sync_tracked_qty(symbol, pos["remaining_quantity"])
        if row.get("target1_reached") is not None:
            pos["target1_reached"] = bool(row["target1_reached"])
        if row.get("target2_reached") is not None:
            pos["target2_reached"] = bool(row["target2_reached"])

    async def _restore_state(self) -> None:
        """
        从数据库恢复策略状态（P2-1: 优先从独立表恢复，JSONB 作为兜底）

        恢复顺序：
        1. 从 hrs_positions 恢复持仓
        2. 从 hrs_blacklist 恢复黑名单
        3. 从 hrs_active_symbols 恢复活跃币种
        4. 从 hrs_klines_1h / hrs_klines_4h 恢复 K 线缓存
        5. 从 hrs_meta 恢复风控状态
        6. 以上任一独立表为空时，回退到 hrs_state JSONB 兜底
        """
        try:
            restored_from_independent = False

            # 尝试从独立表恢复
            positions_rows = await self.db.fetch_all(
                "SELECT symbol, direction, entry_price, quantity, entry_time, opened_at, "
                "next_review_at, entry_mode, entry_config_hash, position_id, "
                "opening_time_uncertain, entry_mode_unknown, algo_ids, "
                "remaining_quantity, target1_reached, target2_reached, risk_stop_price, exit_ratios, exit_plan "
                "FROM hrs.hrs_positions"
            )
            blacklist_rows = await self.db.fetch_all(
                "SELECT symbol, reason FROM hrs.hrs_blacklist"
            )
            active_symbols_rows = await self.db.fetch_all(
                "SELECT symbol FROM hrs.hrs_active_symbols"
            )
            meta_rows = await self.db.fetch_all(
                "SELECT key, value FROM hrs.hrs_meta WHERE key LIKE $1", "risk.%",
            )

            if positions_rows or blacklist_rows or active_symbols_rows or meta_rows:
                restored_from_independent = True
                logger.info("从独立表恢复状态")

                # 恢复持仓
                for row in positions_rows:
                    self._apply_position_row(row)

                # 恢复黑名单
                blacklist_symbols = set()
                for row in blacklist_rows:
                    blacklist_symbols.add(row["symbol"])
                self.risk_manager.blacklist = blacklist_symbols

                # 恢复活跃币种
                self._registered_symbols = set()
                for row in active_symbols_rows:
                    self._registered_symbols.add(row["symbol"])

                # 恢复风控元数据
                risk_data = {}
                for row in meta_rows:
                    key = row["key"].replace("risk.", "")
                    risk_data[key] = row["value"]
                if risk_data:
                    # 将元数据转换为 risk_manager 可识别的格式
                    rm_data = {
                        "consecutive_losses": int(risk_data.get("consecutive_losses", 0)),
                        "pause_until": risk_data.get("pause_until") or None,
                        "drawdown_pause_until": risk_data.get("drawdown_pause_until") or None,
                        "blacklist": list(blacklist_symbols),
                        "daily_open_count": json.loads(risk_data.get("daily_open_count", '{"short": 0, "long": 0}')),
                        "daily_reset_date": risk_data.get("daily_reset_date") or None,
                        "stop_loss_monitor": json.loads(risk_data.get("stop_loss_monitor", "{}")),
                        # P2-6: 恢复熔断状态
                        "circuit_breakers": json.loads(risk_data.get("circuit_breakers", "{}")),
                    }
                    self.risk_manager.from_dict(rm_data)
                    self._total_pnl = float(risk_data.get("total_pnl", 0))
                    self._accounted_close_pnl = json.loads(risk_data.get("accounted_close_pnl", "{}"))
                    self._pending_close_pnl = set(json.loads(risk_data.get("pending_close_pnl", "[]")))
                    accounting = json.loads(risk_data.get("close_accounting", "{}"))
                    if accounting:
                        self._total_pnl = float(accounting["total_pnl"])
                        self._accounted_close_pnl = accounting["positions"]

                    # P2-3: 恢复加仓计数
                    try:
                        self._add_position_count = json.loads(risk_data.get("add_position_count", "{}"))
                    except (json.JSONDecodeError, TypeError):
                        self._add_position_count = {}

                    # P2-5: 恢复暂停状态
                    paused_str = risk_data.get("paused", "False")
                    self._paused = paused_str.lower() == "true"

                # 恢复 K 线缓存
                await self._restore_klines_from_tables()

                logger.info(
                    "独立表状态恢复完成",
                    positions=len(positions_rows),
                    blacklist=len(blacklist_symbols),
                    registered_symbols=len(self._registered_symbols),
                )

            # 独立表数据不足，回退到 JSONB 兜底
            if not restored_from_independent:
                state = await self.db.fetch_one(
                    "SELECT state_data FROM hrs.hrs_state WHERE state_key = $1",
                    "main",
                )
                if state:
                    data = state.get("state_data", {})
                    if isinstance(data, str):
                        data = json.loads(data)

                    self.risk_manager.from_dict(data.get("risk", {}))
                    self._total_pnl = float(data.get("total_pnl", 0))
                    self._accounted_close_pnl = data.get("accounted_close_pnl", {})
                    self._pending_close_pnl = set(data.get("pending_close_pnl", []))
                    self.position_manager.from_dict(data.get("positions", {}))
                    self._registered_symbols = set(data.get("registered_symbols", []))
                    self._klines_cache = data.get("klines_cache", {})
                    self._klines_4h_cache = data.get("klines_4h_cache", {})
                    # P2-3: 恢复加仓计数
                    self._add_position_count = data.get("add_position_count", {})
                    # P2-5: 恢复暂停状态
                    self._paused = data.get("paused", False)

                    logger.info(
                        "JSONB状态恢复完成（兜底）",
                        positions=len(self.position_manager.get_all_positions()),
                        blacklist=len(self.risk_manager.blacklist),
                        registered_symbols=len(self._registered_symbols),
                    )

            # 恢复后重新注册K线服务
            if self._registered_symbols:
                await self._reregister_klines_services()

            # P0-1: 启动时与交易所持仓对账
            await self._reconcile_positions()

        except Exception as e:
            logger.error("状态恢复失败", error=str(e))
            # 最终兜底：尝试 JSONB
            await self._restore_state_from_jsonb_fallback()

    async def _restore_klines_from_tables(self) -> None:
        """
        P2-1: 从独立表恢复 K 线缓存

        从 hrs_klines_1h 和 hrs_klines_4h 恢复缓存的 K 线数据。
        """
        try:
            kline_config = self.config.get("kline", {})
            keep_count = kline_config.get("keep_count", 168)
            synthetic_count = kline_config.get("synthetic_4h_count", 50)

            # 恢复 1h K 线
            klines_1h_rows = await self.db.fetch_all(
                "SELECT symbol, open_time, open, high, low, close, volume "
                "FROM hrs.hrs_klines_1h ORDER BY symbol, open_time ASC"
            )
            self._klines_cache = {}
            for row in klines_1h_rows:
                symbol = row["symbol"]
                if symbol not in self._klines_cache:
                    self._klines_cache[symbol] = []
                self._klines_cache[symbol].append({
                    "open_time": row["open_time"],
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row["volume"]),
                })
            # 裁剪到 keep_count
            for symbol in self._klines_cache:
                self._klines_cache[symbol] = self._klines_cache[symbol][-keep_count:]

            # 恢复 4h K 线
            klines_4h_rows = await self.db.fetch_all(
                "SELECT symbol, open_time, open, high, low, close, volume "
                "FROM hrs.hrs_klines_4h ORDER BY symbol, open_time ASC"
            )
            self._klines_4h_cache = {}
            for row in klines_4h_rows:
                symbol = row["symbol"]
                if symbol not in self._klines_4h_cache:
                    self._klines_4h_cache[symbol] = []
                self._klines_4h_cache[symbol].append({
                    "open_time": row["open_time"],
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row["volume"]),
                })
            # 裁剪到 synthetic_count
            for symbol in self._klines_4h_cache:
                self._klines_4h_cache[symbol] = self._klines_4h_cache[symbol][-synthetic_count:]

            if self._klines_cache:
                logger.info(
                    "K线缓存从独立表恢复完成",
                    symbols_1h=len(self._klines_cache),
                    symbols_4h=len(self._klines_4h_cache),
                )
        except Exception as e:
            logger.warning("从独立表恢复K线缓存失败，将使用JSONB兜底", error=str(e))

    async def _restore_state_from_jsonb_fallback(self) -> None:
        """
        P2-1: JSONB 最终兜底恢复

        在所有独立表恢复失败后尝试从 JSONB 恢复。
        """
        try:
            state = await self.db.fetch_one(
                "SELECT state_data FROM hrs.hrs_state WHERE state_key = $1",
                "main",
            )
            if state:
                data = state.get("state_data", {})
                if isinstance(data, str):
                    data = json.loads(data)

                self.risk_manager.from_dict(data.get("risk", {}))
                self._total_pnl = float(data.get("total_pnl", 0))
                self._accounted_close_pnl = data.get("accounted_close_pnl", {})
                self._pending_close_pnl = set(data.get("pending_close_pnl", []))
                self.position_manager.from_dict(data.get("positions", {}))
                self._registered_symbols = set(data.get("registered_symbols", []))
                self._klines_cache = data.get("klines_cache", {})
                self._klines_4h_cache = data.get("klines_4h_cache", {})
                # P2-3: 恢复加仓计数
                self._add_position_count = data.get("add_position_count", {})
                # P2-5: 恢复暂停状态
                self._paused = data.get("paused", False)
                logger.info("JSONB兜底恢复完成")
        except Exception as e:
            logger.warning("JSONB兜底恢复也失败，从头开始", error=str(e))

    async def _reconcile_positions(self) -> None:
        """
        P0-1: 启动时与交易所持仓对账

        对比交易所实际持仓与本地恢复的持仓状态：
        - 交易所有持仓而本地无 → 仅告警、不接管（共用账户，避免误接管其他策略持仓）
        - 本地有而交易所无 → 清理本地记录
        - 差异记录告警日志
        """
        try:
            # 获取交易所所有持仓
            exchange_positions = await self.binance_client.get_position()
            if not exchange_positions:
                logger.info("交易所无持仓，跳过对账")
                return

            # 构建交易所持仓映射：{symbol: {"direction": str, "positionAmt": float, "entryPrice": float}}
            exchange_pos_map: Dict[str, Dict[str, Any]] = {}
            for pos in exchange_positions:
                pos_amt = abs(float(pos.get("positionAmt", 0)))
                if pos_amt < self._zero_qty_threshold:
                    continue  # 忽略零持仓
                symbol = pos.get("symbol", "")
                amt = float(pos.get("positionAmt", 0))
                direction = "short" if amt < 0 else "long"
                exchange_pos_map[symbol] = {
                    "direction": direction,
                    "position_amt": pos_amt,
                    "entry_price": float(pos.get("entryPrice", 0)),
                }

            # 获取本地持仓
            local_positions = self.position_manager.get_all_positions()

            # 交易所有而本地无 → 仅告警、不接管（2026-08-20 硬性规定）
            # HRS 与 btc_eth/new_coin/grid 共用同一币安账户，get_position() 返回所有策略
            # 持仓。接管会把其他策略仓位误认为 HRS 持仓并追加保护单，造成跨策略干扰
            # （XRPUSDT 曾下 12 单、CXMTUSDT 被误跟踪），因此一律不接管，只提示人工处理。
            for symbol, exch_pos in exchange_pos_map.items():
                if symbol not in local_positions:
                    logger.warning(
                        "发现非本策略持仓，不接管，请手动处理",
                        symbol=symbol,
                        direction=exch_pos["direction"],
                        position_amt=exch_pos["position_amt"],
                        entry_price=exch_pos["entry_price"],
                    )

            # 本地有而交易所无 → 清理本地记录
            for symbol in list(local_positions.keys()):
                if symbol not in exchange_pos_map:
                    logger.warning(
                        "本地持仓交易所已不存在，清理记录",
                        symbol=symbol,
                        direction=local_positions[symbol].get("direction"),
                    )
                    # 平仓可能发生在停机期间；复用结算路径，不能直接丢弃该仓身份。
                    await self._replenish_single_position(symbol)

            # 差异汇总
            local_only = set(local_positions.keys()) - set(exchange_pos_map.keys())
            exchange_only = set(exchange_pos_map.keys()) - set(local_positions.keys())
            if local_only or exchange_only:
                logger.info(
                    "持仓对账完成",
                    local_positions=len(local_positions),
                    exchange_positions=len(exchange_pos_map),
                    local_only=list(local_only),
                    exchange_only=list(exchange_only),
                )
            else:
                logger.info(
                    "持仓对账完成，无差异",
                    positions=len(local_positions),
                )

        except Exception as e:
            logger.error("持仓对账失败", error=str(e))

    async def _reregister_klines_services(self) -> None:
        """
        恢复状态后重新注册K线服务并等待K线预热

        遍历已恢复的 registered_symbols，重新注册到K线服务。
        注册后检查每个币种的1h K线数量是否达到 min_bars，
        不足则等待直到超时。

        P0-2: 启动时K线预热等待，确保分析时有足够数据。
        """
        if not self._registered_symbols:
            return

        logger.info("开始重新注册K线服务", count=len(self._registered_symbols))
        reregistered = 0
        for symbol in list(self._registered_symbols):
            try:
                registered = await self.kline_service.register_symbol(
                    symbol, intervals=[self.kline_interval]
                )
                if registered:
                    reregistered += 1
                    logger.debug("K线服务重新注册成功", symbol=symbol)
            except Exception as e:
                logger.warning("K线服务重新注册失败", symbol=symbol, error=str(e))

        logger.info("K线服务重新注册完成", success=reregistered, total=len(self._registered_symbols))

        # P0-2: 等待K线预热
        await self._wait_klines_warmup()

    async def _wait_klines_warmup(self) -> None:
        """
        P0-2: 启动时K线预热等待

        检查每个已注册交易对的1h K线数量是否 >= warmup_min_bars，
        不足则等待，每 warmup_check_interval_seconds 秒检查一次，
        最多等待 warmup_max_wait_seconds 秒。
        超时则告警但仍启动策略。
        """
        if not self._registered_symbols:
            return

        warmup_start = datetime.now(timezone.utc)
        logger.info(
            "开始K线预热等待",
            symbols=len(self._registered_symbols),
            min_bars=self.warmup_min_bars,
            max_wait=self.warmup_max_wait_seconds,
        )

        while True:
            all_ready = True
            for symbol in list(self._registered_symbols):
                klines = self._klines_cache.get(symbol, [])
                if len(klines) < self.warmup_min_bars:
                    # 尝试从K线服务获取最新数据
                    try:
                        fresh_klines = await self.kline_service.get_klines(
                            symbol=symbol,
                            interval=self.kline_interval,
                            limit=self.keep_count,
                        )
                        if fresh_klines:
                            self._klines_cache[symbol] = fresh_klines
                            klines = fresh_klines
                    except Exception as e:
                        logger.debug("K线预热获取失败", symbol=symbol, error=str(e))

                    if len(klines) < self.warmup_min_bars:
                        all_ready = False
                        logger.debug(
                            "K线预热中",
                            symbol=symbol,
                            current=len(klines),
                            required=self.warmup_min_bars,
                        )

            if all_ready:
                elapsed = (datetime.now(timezone.utc) - warmup_start).total_seconds()
                logger.info("K线预热完成", elapsed_seconds=elapsed)
                return

            # 检查是否超时
            elapsed = (datetime.now(timezone.utc) - warmup_start).total_seconds()
            if elapsed >= self.warmup_max_wait_seconds:
                # 统计未达标的币种
                insufficient = []
                for symbol in list(self._registered_symbols):
                    klines = self._klines_cache.get(symbol, [])
                    if len(klines) < self.warmup_min_bars:
                        insufficient.append(symbol)

                logger.warning(
                    "K线预热超时，继续启动策略",
                    elapsed_seconds=elapsed,
                    max_wait=self.warmup_max_wait_seconds,
                    insufficient_symbols=insufficient,
                )
                return

            await asyncio.sleep(self.warmup_check_interval_seconds)

    async def _persist_position_row(self, symbol: str, pos: Dict[str, Any], now_ts: int) -> None:
        """持久化单条持仓到 hrs_positions（B5：写 opened_at 及生命周期列，entry_time 为回滚别名）

        Args:
            symbol: 交易对
            pos: 内存持仓记录
            now_ts: 兜底毫秒时间戳（opened_at 缺失时使用）
        """
        opened_ms = _datetime_to_ms(pos.get("opened_at")) or now_ts
        next_review_ms = _datetime_to_ms(pos.get("next_review_at"))
        # FR-06: 持久化 algo_ids 映射（JSONB）
        algo_ids_json = json.dumps(pos.get("algo_ids", {}), ensure_ascii=False)
        # 2026-10-10: 一并持久化 remaining_quantity 与止盈目标标记
        entry_quantity = pos.get("entry_quantity", 0)
        remaining_quantity = pos.get("remaining_quantity", entry_quantity)
        await self.db.execute(
            """
            INSERT INTO hrs.hrs_positions
                (symbol, direction, entry_price, quantity, entry_time, opened_at, next_review_at,
                 entry_mode, entry_config_hash, position_id, opening_time_uncertain,
                 entry_mode_unknown, algo_ids, remaining_quantity, target1_reached,
                 target2_reached, risk_stop_price, exit_ratios, exit_plan)
            VALUES ($1, $2, $3, $4, $5, $5, $6, $7, $8, $9, $10, $11, $12::jsonb, $13, $14, $15, $16, $17::jsonb, $18::jsonb)
            ON CONFLICT (symbol, direction) DO UPDATE
            SET entry_price = $3, quantity = $4, entry_time = $5, opened_at = $5,
                next_review_at = $6, entry_mode = $7, entry_config_hash = $8, position_id = $9,
                opening_time_uncertain = $10, entry_mode_unknown = $11, algo_ids = $12::jsonb,
                remaining_quantity = $13, target1_reached = $14, target2_reached = $15,
                risk_stop_price = $16, exit_ratios = $17::jsonb, exit_plan = $18::jsonb
            """,
            symbol,
            pos.get("direction", ""),
            pos.get("entry_price", 0),
            entry_quantity,
            opened_ms,
            next_review_ms,
            pos.get("entry_mode"),
            pos.get("entry_config_hash"),
            pos.get("position_id"),
            bool(pos.get("opening_time_uncertain", False)),
            bool(pos.get("entry_mode_unknown", False)),
            algo_ids_json,
            remaining_quantity,
            bool(pos.get("target1_reached", False)),
            bool(pos.get("target2_reached", False)),
            pos.get("risk_stop_price"),
            json.dumps(pos.get('exit_ratios')) if pos.get('exit_ratios') is not None else None,
            json.dumps(pos.get('exit_plan')) if pos.get('exit_plan') is not None else None,
        )

    async def _save_state(self) -> None:
        """
        保存策略状态到数据库（P2-1: 独立表持久化）

        将数据分别写入独立表（hrs_meta、hrs_positions、hrs_blacklist、
        hrs_active_symbols、hrs_klines_1h、hrs_klines_4h），
        同时保留 hrs_state JSONB 作为向后兼容备份。
        """
        try:
            now_ts = int(datetime.now(timezone.utc).timestamp() * 1000)

            # 1. 保存风控状态到 hrs_meta
            risk_data = self.risk_manager.to_dict()
            risk_meta = {
                "consecutive_losses": str(risk_data.get("consecutive_losses", 0)),
                "pause_until": risk_data.get("pause_until") or "",
                "drawdown_pause_until": risk_data.get("drawdown_pause_until") or "",
                "daily_open_count": json.dumps(risk_data.get("daily_open_count", {})),
                "daily_reset_date": risk_data.get("daily_reset_date") or "",
                "total_pnl": str(getattr(self, "_total_pnl", 0)),
                "accounted_close_pnl": json.dumps(getattr(self, "_accounted_close_pnl", {})),
                "pending_close_pnl": json.dumps(sorted(getattr(self, "_pending_close_pnl", set()))),
                # 同一行原子保存累计值与去重明细，避免重启重复累计。
                "close_accounting": json.dumps({
                    "total_pnl": getattr(self, "_total_pnl", 0),
                    "positions": getattr(self, "_accounted_close_pnl", {}),
                }),
                "stop_loss_monitor": json.dumps(risk_data.get("stop_loss_monitor", {})),
                # P2-3: 持久化加仓计数
                "add_position_count": json.dumps(self._add_position_count),
                # P2-5: 持久化暂停状态
                "paused": str(self._paused),
                # P2-6: 持久化熔断状态
                "circuit_breakers": json.dumps(risk_data.get("circuit_breakers", {})),
            }
            for key, value in risk_meta.items():
                await self.db.execute(
                    """
                    INSERT INTO hrs.hrs_meta (key, value, updated_at)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (key) DO UPDATE SET value = $2, updated_at = $3
                    """,
                    f"risk.{key}", value, now_ts,
                )

            # 2. 保存黑名单到 hrs_blacklist
            await self.db.execute("DELETE FROM hrs.hrs_blacklist")
            for symbol in self.risk_manager.blacklist:
                await self.db.execute(
                    """
                    INSERT INTO hrs.hrs_blacklist (symbol, reason, blocked_at)
                    VALUES ($1, $2, $3)
                    ON CONFLICT (symbol) DO UPDATE SET reason = $2, blocked_at = $3
                    """,
                    symbol, "策略运行时恢复", now_ts,
                )

            # 3. 保存持仓到 hrs_positions
            await self.db.execute("DELETE FROM hrs.hrs_positions")
            for symbol, pos in self.position_manager.get_all_positions().items():
                await self._persist_position_row(symbol, pos, now_ts)

            # 4. 保存活跃币种到 hrs_active_symbols
            await self.db.execute("DELETE FROM hrs.hrs_active_symbols")
            for symbol in self._registered_symbols:
                await self.db.execute(
                    """
                    INSERT INTO hrs.hrs_active_symbols (symbol, registered_at, updated_at)
                    VALUES ($1, NOW(), NOW())
                    ON CONFLICT (symbol) DO UPDATE SET updated_at = NOW()
                    """,
                    symbol,
                )

            # 5. 保存1h K线到 hrs_klines_1h（批量 UPSERT）
            kline_config = self.config.get("kline", {})
            for symbol, klines in self._klines_cache.items():
                trimmed = klines[-self.keep_count:]
                for k in trimmed:
                    await self.db.execute(
                        """
                        INSERT INTO hrs.hrs_klines_1h (symbol, open_time, open, high, low, close, volume, updated_at)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
                        ON CONFLICT (symbol, open_time) DO UPDATE
                        SET open = $3, high = $4, low = $5, close = $6, volume = $7, updated_at = NOW()
                        """,
                        symbol,
                        k.get("open_time", 0),
                        k.get("open", 0),
                        k.get("high", 0),
                        k.get("low", 0),
                        k.get("close", 0),
                        k.get("volume", 0),
                    )

            # 6. 保存4h K线到 hrs_klines_4h（批量 UPSERT）
            synthetic_count = kline_config.get("synthetic_4h_count", 50)
            for symbol, klines_4h in self._klines_4h_cache.items():
                trimmed_4h = klines_4h[-synthetic_count:]
                for k in trimmed_4h:
                    await self.db.execute(
                        """
                        INSERT INTO hrs.hrs_klines_4h (symbol, open_time, open, high, low, close, volume, updated_at)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, NOW())
                        ON CONFLICT (symbol, open_time) DO UPDATE
                        SET open = $3, high = $4, low = $5, close = $6, volume = $7, updated_at = NOW()
                        """,
                        symbol,
                        k.get("open_time", 0),
                        k.get("open", 0),
                        k.get("high", 0),
                        k.get("low", 0),
                        k.get("close", 0),
                        k.get("volume", 0),
                    )

            # 7. 保留 JSONB 备份（向后兼容）
            trimmed_klines = {}
            for symbol, klines in self._klines_cache.items():
                trimmed_klines[symbol] = klines[-self.keep_count:]
            trimmed_klines_4h = {}
            for symbol, klines_4h in self._klines_4h_cache.items():
                trimmed_klines_4h[symbol] = klines_4h[-synthetic_count:]

            state_data = {
                "risk": self.risk_manager.to_dict(),
                "total_pnl": getattr(self, "_total_pnl", 0),
                "accounted_close_pnl": getattr(self, "_accounted_close_pnl", {}),
                "pending_close_pnl": sorted(getattr(self, "_pending_close_pnl", set())),
                "positions": self.position_manager.to_dict(),
                "registered_symbols": list(self._registered_symbols),
                "klines_cache": trimmed_klines,
                "klines_4h_cache": trimmed_klines_4h,
                "active_symbols": list(self._registered_symbols),
                "last_update": datetime.now(timezone.utc).isoformat(),
                # P2-3: 加仓计数
                "add_position_count": self._add_position_count,
                # P2-5: 暂停状态
                "paused": self._paused,
            }

            await self.db.execute(
                """
                INSERT INTO hrs.hrs_state (state_key, state_data, updated_at)
                VALUES ($1, $2, NOW())
                ON CONFLICT (state_key)
                DO UPDATE SET state_data = $2, updated_at = NOW()
                """,
                "main",
                json.dumps(state_data, cls=DecimalEncoder),
            )

            logger.debug("状态已保存（独立表+JSONB备份）")
        except Exception as e:
            logger.error("状态保存失败", error=str(e))

    async def _log_signal_to_db(
        self,
        symbol: str,
        direction: str,
        signal: Dict[str, Any],
        resolution: Optional[str] = None,
    ) -> Optional[int]:
        """
        P2-1: 将信号记录持久化到 hrs_signals 表，并返回唯一 signal_id。

        R9 方案 A 关键：INSERT ... RETURNING id 取回主键，回填 signal["signal_id"]，
        供后续四条收尾分支（执行/冲突/超时/影子）按 id 精准更新，杜绝宽范围污染。

        Args:
            symbol: 交易对
            direction: 方向 ('short' 或 'long')
            signal: 信号字典，包含 score, technical_score, sentiment_score,
                    current_price 等；回填 signal_id / entry_mode / signal_origin
            resolution: 结果状态（通常 None，落库时默认 'triggered'）

        Returns:
            signal_id（成功）或 None（INSERT 异常时，fail-safe 跳过后续宽范围更新）
        """
        try:
            total_score = signal.get("score", 0)
            technical_score = signal.get("technical_score", 0)
            sentiment_score = signal.get("sentiment_score", 0)
            current_price = signal.get("current_price", 0)
            # V2.4: LV-RM 字段
            bb_position = signal.get("bb_position")
            rsi_value = signal.get("rsi_value")
            # R9: 归属字段（供 entry_mode / signal_origin 两列）
            entry_mode = signal.get("entry_mode")
            signal_origin = signal.get("signal_origin")

            # 合约数据评分从 total_score 反推（近似）
            scoring_config = self.config.get("scoring", {})
            weights = scoring_config.get("weights", {})
            contract_weight = weights.get("contract", 0.25)
            technical_weight = weights.get("technical", 0.45)
            sentiment_weight = weights.get("sentiment", 0.30)

            # 近似计算合约数据评分
            if technical_weight + sentiment_weight > 0:
                contract_score = (
                    total_score - technical_score * technical_weight - sentiment_score * sentiment_weight
                ) / contract_weight if contract_weight > 0 else 0
            else:
                contract_score = 0

            # R9: 改 fetch_one 执行 INSERT ... RETURNING id（execute 不返回结果集）
            row = await self.db.fetch_one(
                """
                INSERT INTO hrs.hrs_signals
                    (symbol, direction, total_score, technical_score, sentiment_score,
                     contract_score, current_price, status, resolution,
                     bb_position, rsi_value, entry_mode, signal_origin)
                VALUES ($1, $2, $3, $4, $5, $6, $7, 'triggered', $8, $9, $10, $11, $12)
                RETURNING id
                """,
                symbol,
                direction,
                round(total_score, 2),
                round(technical_score, 2),
                round(sentiment_score, 2),
                round(contract_score, 2),
                round(current_price, 6),
                resolution,
                bb_position,
                rsi_value,
                entry_mode,
                signal_origin,
            )
            signal_id: Optional[int] = None
            if row is not None and row.get("id") is not None:
                signal_id = int(row["id"])
                signal["signal_id"] = signal_id  # 回填到同一 dict 引用，分桶后自动可见
            logger.debug(
                "信号已记录到数据库",
                symbol=symbol, direction=direction, score=total_score, signal_id=signal_id,
            )
            return signal_id
        except Exception as e:
            logger.warning("信号日志持久化失败", symbol=symbol, error=str(e))
            # RK1: 追加可识别告警，避免仅靠淹没的日志发现
            await self._alert_signal_db_failure(
                "insert_failed", symbol=symbol, direction=direction, error=str(e),
            )
            return None

    async def _update_signal_resolution(
        self,
        signal_id: Optional[int],
        resolution: str,
    ) -> None:
        """
        P2-1: 按唯一 signal_id 更新单条信号结果（R9 方案 A：杜绝宽范围污染）

        Args:
            signal_id: 由 _log_signal_to_db INSERT RETURNING 取回的唯一主键；
                       None 时跳过更新并 warning（fail-safe，不回退宽范围 WHERE）
            resolution: 结果状态 ('executed', 'abandoned', 'timeout', 'conflict',
                        'pool_circuit_breaker', 'shadow')。'shadow' 表示影子模式：决策链跑完但未真实下单，
                        严禁与 'executed' 混用（防把未发生的成交写成事实证据）。
        """
        if signal_id is None:
            # R9 fail-safe：signal_id 缺失时绝不回退到 symbol+direction 宽范围 WHERE，
            # 否则重新引入「一条更新误伤同币同向其他信号」的根因。
            logger.warning(
                "信号缺少 signal_id，跳过结果更新（避免误伤其他信号）",
                resolution=resolution,
            )
            # RK1: 追加可识别告警；此处无 symbol，仅传 resolution（signal_id 缺失是根因）
            await self._alert_signal_db_failure(
                "signal_id_missing", resolution=resolution,
            )
            return
        try:
            await self.db.execute(
                """
                UPDATE hrs.hrs_signals
                SET status = 'resolved', resolution = $2, resolved_at = NOW()
                WHERE id = $1
                """,
                signal_id, resolution,
            )
        except Exception as e:
            logger.warning("信号结果更新失败", signal_id=signal_id, error=str(e))
            # RK1: 追加可识别告警
            await self._alert_signal_db_failure(
                "update_failed", signal_id=signal_id, resolution=resolution, error=str(e),
            )

    # ==================== P1-1: 信号超时跟踪 ====================

    def _record_signal_timestamp(self, symbol: str, direction: str) -> None:
        """
        P1-1: 记录信号首次触发时间

        只在首次触发时记录，后续重复触发不更新。

        Args:
            symbol: 交易对
            direction: 方向 ('short' 或 'long')
        """
        if symbol not in self._signal_timestamps:
            self._signal_timestamps[symbol] = {}
        if direction not in self._signal_timestamps[symbol]:
            self._signal_timestamps[symbol][direction] = datetime.now(timezone.utc).isoformat()
            logger.debug("信号首次触发", symbol=symbol, direction=direction)

    def _clear_signal_timestamp(self, symbol: str, direction: str) -> None:
        """
        P1-1: 清理信号时间戳（信号消失时调用）

        Args:
            symbol: 交易对
            direction: 方向 ('short' 或 'long')
        """
        if symbol in self._signal_timestamps:
            removed = self._signal_timestamps[symbol].pop(direction, None)
            if removed:
                logger.debug("信号消失，清理时间戳", symbol=symbol, direction=direction)
            if not self._signal_timestamps[symbol]:
                del self._signal_timestamps[symbol]

    async def _filter_timeout_signals(
        self,
        signals: List[Dict],
        direction: str,
    ) -> List[Dict]:
        """
        P1-1: 过滤超时信号

        检查信号是否超过 timeout_bars 根K线未入场：
        - 若超时，标记信号为过期并放弃
        - 未超时的信号保留

        Args:
            signals: 信号列表
            direction: 方向 ('short' 或 'long')

        Returns:
            过滤后的信号列表
        """
        filtered = []
        now = datetime.now(timezone.utc)
        for signal in signals:
            symbol = signal["symbol"]
            ts_data = self._signal_timestamps.get(symbol, {}).get(direction)
            if ts_data:
                try:
                    first_trigger = datetime.fromisoformat(ts_data)
                    elapsed_hours = (now - first_trigger).total_seconds() / 3600
                    if elapsed_hours >= self.abandon_timeout_bars:
                        logger.info(
                            "信号超时放弃",
                            symbol=symbol,
                            direction=direction,
                            elapsed_hours=round(elapsed_hours, 1),
                            timeout_bars=self.abandon_timeout_bars,
                        )
                        # P2-1: 按唯一 signal_id 更新信号结果为 timeout（R9 精准定位）
                        await self._update_signal_resolution(
                            signal.get("signal_id"), "timeout",
                        )
                        self._clear_signal_timestamp(symbol, direction)
                        continue
                except (ValueError, TypeError):
                    pass
            filtered.append(signal)
        return filtered

    # ==================== P1-2: 流动性降级放弃 ====================

    async def _check_oi_before_entry(self, symbol: str, direction: str) -> bool:
        """
        P1-2: 进场前OI二次确认

        获取最新OI，若低于流动性门槛，放弃进场。

        Args:
            symbol: 交易对
            direction: 方向 ('short' 或 'long')

        Returns:
            True: 检查通过，可以进场；False: 放弃进场
        """
        try:
            oi_usd = await self.market_data.get_oi_usd(symbol)
            await record_stage(self, 'entry_stage_inputs', {
                'stage': 'pre_entry_oi', 'pre_entry_oi_usd': oi_usd,
            }, symbol=symbol)
            pool_config = self.config.get("candidate_pool", {})
            liquidity_config = pool_config.get("liquidity", {})
            min_oi = liquidity_config.get("min_oi_usd", 10000000)

            if oi_usd < min_oi:
                logger.warning(
                    "流动性降级，OI低于门槛，放弃进场",
                    symbol=symbol,
                    direction=direction,
                    oi_usd=oi_usd,
                    min_oi=min_oi,
                )
                return False

            logger.debug("OI二次确认通过", symbol=symbol, oi_usd=oi_usd)
            return True
        except Exception as e:
            logger.warning("OI二次确认失败，允许进场", symbol=symbol, error=str(e))
            return True  # 获取失败时允许进场，避免因网络问题错过机会

    # ==================== P1-3: 资金费率逆转放弃 ====================

    async def _check_funding_rate_before_entry(self, symbol: str, direction: str) -> bool:
        """
        P1-3: 进场前资金费率方向检查

        - 做空信号：若最新费率为负（多头拥挤消退）→ 放弃
        - 做多信号：若最新费率为正（空头拥挤消退）→ 放弃

        Args:
            symbol: 交易对
            direction: 方向 ('short' 或 'long')

        Returns:
            True: 检查通过，可以进场；False: 放弃进场
        """
        try:
            # 获取最新资金费率
            funding_rate = await self.market_data.get_funding_rate(symbol)
            await record_stage(self, 'entry_stage_inputs', {
                'stage': 'pre_entry_funding', 'pre_entry_funding_rate': funding_rate,
            }, symbol=symbol)
            threshold = self.abandon_funding_rate_reversal_threshold

            if direction == "short" and funding_rate <= threshold:
                logger.warning(
                    "资金费率逆转，做空信号放弃",
                    symbol=symbol,
                    funding_rate=funding_rate,
                    threshold=threshold,
                )
                return False
            elif direction == "long" and funding_rate >= threshold:
                logger.warning(
                    "资金费率逆转，做多信号放弃",
                    symbol=symbol,
                    funding_rate=funding_rate,
                    threshold=threshold,
                )
                return False

            logger.debug("资金费率方向检查通过", symbol=symbol, direction=direction, funding_rate=funding_rate)
            return True
        except Exception as e:
            logger.warning("资金费率检查失败，允许进场", symbol=symbol, error=str(e))
            return True  # 获取失败时允许进场

    # ==================== P1-4: 启动时恢复未触发订单 ====================

    async def _restore_orders(self) -> None:
        """
        P1-4: 启动时恢复未触发订单（已废弃API）

        条件单查询API（/papi/v1/um/algo/openOrders）已废弃，
        不再通过交易所查询未触发条件单。
        订单恢复由 _replenish_all_positions 在启动后通过本地
        algoId 跟踪重新为持仓设置止损止盈条件单。
        """
        logger.info("条件单查询API已废弃，跳过启动恢复，由_replenish_all_positions重新下单")

    async def _replenish_all_positions(self) -> None:
        """启动后为所有持仓补充缺失的止损止盈条件单"""
        positions = self.position_manager.get_all_positions()
        if not positions:
            logger.info("无持仓需要补单")
            return

        logger.info("开始补充持仓保护订单", count=len(positions))
        for symbol, pos in positions.items():
            await self._replenish_single_position(symbol)
        logger.info("持仓保护订单补充完成")

    async def _replenish_single_position(self, symbol: str) -> None:
        """为单个持仓补充缺失的止损止盈条件单"""
        try:
            pos = self.position_manager.get_position(symbol)
            if not pos:
                return

            direction = pos.get("direction", "")
            entry_price = pos.get("entry_price", 0)
            entry_quantity = pos.get("entry_quantity", 0)
            atr = pos.get("atr", 0)
            target1_reached = pos.get("target1_reached", False)
            target2_reached = pos.get("target2_reached", False)

            if entry_price <= 0 or entry_quantity <= 0:
                logger.warning("持仓数据无效，跳过补单", symbol=symbol)
                return

            # 补单前检查交易所实际持仓量：既用于更新 target1_reached，也作为
            # 「是否仍有持仓」的判据。交易所已无持仓时清理本地幽灵持仓并撤单，
            # 避免对其下 closePosition 条件单反复触发 -4509（2026-10-10 修复）。
            exchange_qty = await self._get_exchange_position_qty(symbol)
            if exchange_qty is None:
                return

            if exchange_qty <= self.position_manager.zero_qty_threshold:
                logger.warning(
                    "交易所已无该币持仓，清理本地幽灵持仓并撤单",
                    symbol=symbol,
                    direction=direction,
                )
                # 与 _monitor_positions 全平路径对齐：先回写已实现盈亏，避免在启动阶段
                # （_replenish_all_positions）清理幽灵持仓时丢失该笔 PnL 记录。
                try:
                    ticker = await self.binance_client.get_ticker(symbol)
                    ghost_price = float(ticker.get("lastPrice", 0))
                except Exception as e:
                    ghost_price = entry_price  # 取价失败时以开仓价兜底（理论 PnL 趋近 0）
                    logger.warning("取价失败，幽灵平仓以开仓价兜底", symbol=symbol, error=str(e))
                close_pnl = await self._writeback_pnl_for_full_close(
                    symbol=symbol, direction=direction, entry_price=entry_price,
                    entry_quantity=entry_quantity, atr=atr, current_price=ghost_price, pos=pos,
                )
                if not await self._account_position_close(symbol, pos, close_pnl, ghost_price, "启动平仓对账"):
                    return
                if not await self._clear_flat_protection(symbol):
                    return
                self.position_manager.remove_position(symbol)
                await self._reconcile_closed_position(symbol)
                await self._save_state()
                return

            if self.binance_client.use_unified_account is False:
                tp_result = await self._classic_take_profit_change(symbol, pos, exchange_qty)
            else:
                tp_result = self.position_manager.detect_take_profit_fills(
                    symbol, exchange_qty, quantity_step=await self._position_quantity_step(symbol))
            target1_reached = pos.get("target1_reached", False)
            target2_reached = pos.get("target2_reached", False)
            if tp_result in (1, 2):
                await self._save_state()

            # ATR为0时尝试重新计算
            if atr <= 0:
                klines = self._klines_cache.get(symbol, [])
                if len(klines) >= self._atr_min_recalc_klines:
                    atr = await self.trading_executor.calculate_atr(symbol, klines)
                    if atr > 0:
                        pos["atr"] = atr

            # 补单清场由 replenish_position_orders 内部统一执行（FR-09），此处不重复取消
            best_price = pos.get("best_price", 0)
            previous_sl_id = self.position_manager.get_algo_id(symbol, "sl")
            result = await self.trading_executor.replenish_position_orders(
                symbol=symbol,
                direction=direction,
                entry_price=entry_price,
                entry_quantity=entry_quantity,
                atr=atr,
                target1_reached=target1_reached,
                target2_reached=target2_reached,
                best_price=best_price,
                entry_mode=pos.get("entry_mode", "standard"),
                exit_ratios=pos.get('exit_ratios'),
                exit_plan=pos.get('exit_plan'),
            )

            current_sl_id = self.position_manager.get_algo_id(symbol, "sl")
            if current_sl_id and current_sl_id != previous_sl_id:
                tick_size, _ = await self.trading_executor._get_symbol_precision(symbol)
                frozen = validate_exit_plan(pos['exit_plan']) if pos.get('exit_plan') is not None else None
                params = frozen['params'] if frozen else self.trading_executor._get_lv_rm_params(pos.get("entry_mode", "standard"))
                reference = frozen['reference_price'] if frozen else entry_price
                reference_atr = frozen['atr'] if frozen else atr
                pos["risk_stop_price"] = self.trading_executor._calc_sl_price(
                    direction, reference, reference_atr, tick_size, params
                )
                await self._save_state()

            # 价格已过TP2目标，标记target2_reached以激活移动止盈（FR-09: 适配 ReplenishResult.note）
            if (getattr(result, "note", "") == "price_past_tp2"
                    and self.binance_client.use_unified_account is not False):
                pos["target2_reached"] = True
                logger.info("价格已过TP2目标，已标记target2_reached，激活移动止盈", symbol=symbol)

            return result

        except Exception as e:
            logger.warning("补充持仓保护订单失败", symbol=symbol, error=str(e))

    # ==================== P2-3: 加仓逻辑 ====================

    async def _handle_add_position(
        self,
        symbol: str,
        direction: str,
        score: float,
        current_price: float,
        klines: List[Dict],
    ) -> bool:
        """
        P2-3: 处理加仓

        检查加仓条件：
        1. 持仓盈利超过加仓阈值
        2. 加仓次数未达上限
        3. 加仓数量不超过初始仓位的 size_ratio

        Args:
            symbol: 交易对
            direction: 方向
            score: 评分
            current_price: 当前价格
            klines: K线数据

        Returns:
            True: 加仓成功；False: 不满足条件或失败
        """
        if not await entry_allowed(self, 'hrs', adding=True):
            return False
        pos = self.position_manager.get_position(symbol)
        if not pos:
            return False

        # 检查方向是否一致
        if pos.get("direction") != direction:
            logger.info("持仓方向与信号方向不一致，跳过加仓", symbol=symbol)
            return False

        # 检查加仓次数
        if symbol not in self._add_position_count:
            self._add_position_count[symbol] = {}
        current_count = self._add_position_count[symbol].get(direction, 0)
        if current_count >= self.add_position_max_times:
            logger.info("加仓次数已达上限，跳过", symbol=symbol, count=current_count, max=self.add_position_max_times)
            return False

        # 计算持仓盈亏
        entry_price = pos.get("entry_price", 0)
        if entry_price <= 0:
            return False

        if direction == "short":
            profit_pct = (entry_price - current_price) / entry_price
        else:
            profit_pct = (current_price - entry_price) / entry_price

        if profit_pct < self.add_position_profit_threshold:
            logger.info(
                "持仓盈利不足，不满足加仓条件",
                symbol=symbol,
                profit_pct=f"{profit_pct:.2%}",
                threshold=f"{self.add_position_profit_threshold:.2%}",
            )
            return False

        # 计算加仓数量
        initial_qty = pos.get("entry_quantity", 0)
        add_qty = initial_qty * self.add_position_size_ratio

        new_margin = calc_position_margin(
            add_qty, current_price, 1.0, self.trading_executor.leverage
        )
        allowed, reject_reason = await self.capital_mgr.can_open_within_limit(
            self._calc_current_total_margin(), new_margin
        )
        if not allowed:
            logger.warning("HRS 加仓被月度额度拦截", symbol=symbol, reason=reject_reason)
            return False

        # 计算ATR
        atr = await self.trading_executor.calculate_atr(symbol, klines)
        if atr <= 0:
            atr = pos.get("atr", 0)  # 回退到持仓记录的ATR

        # 执行加仓
        order = await self.trading_executor.add_to_position(
            symbol=symbol,
            direction=direction,
            entry_price=current_price,
            atr=atr,
            quantity=Decimal(str(add_qty)),
            score=score,
        )

        if order:
            # 更新加仓计数
            self._add_position_count[symbol][direction] = current_count + 1
            # 更新持仓（更新入场均价和ATR）
            total_qty = initial_qty + add_qty
            avg_entry = (entry_price * initial_qty + current_price * add_qty) / total_qty
            pos["entry_price"] = avg_entry
            pos["entry_quantity"] = total_qty
            pos["atr"] = atr
            pos["best_price"] = current_price  # 重置最佳价格

            # 保存状态
            await self._save_state()

            logger.info(
                "加仓成功",
                symbol=symbol,
                direction=direction,
                add_qty=add_qty,
                total_qty=total_qty,
                avg_entry=avg_entry,
                add_count=self._add_position_count[symbol][direction],
            )
            return True

        return False

    # ==================== FR-01/03/04: 保护单管理辅助 ====================

    async def _get_exchange_position_status(self, symbol: str, direction: str) -> str:
        """
        查询交易所实际持仓状态（FR-03）

        Args:
            symbol: 交易对
            direction: 计划开仓方向 ('short'/'long')

        Returns:
            "none"=无持仓 / "opposite"=反向持仓 / "same"=同向持仓 / "error"=查询失败
        """
        try:
            positions = await self.binance_client.get_position(symbol)
            await record_stage(self, 'entry_stage_inputs', {
                'stage': 'exchange_position', 'exchange_positions': positions,
            }, symbol=symbol)
            for pos in positions:
                pos_amt = float(pos.get("positionAmt", 0))
                if pos_amt == 0:
                    continue
                if direction == "short":
                    return "same" if pos_amt < 0 else "opposite"
                return "same" if pos_amt > 0 else "opposite"
            return "none"
        except Exception as e:
            logger.warning("查询交易所持仓失败", symbol=symbol, error=str(e))
            return "error"

    async def _check_exchange_position_allows_entry(self, symbol: str, direction: str) -> bool:
        """
        开仓前核对交易所实际持仓（FR-03）

        - 反向持仓或查询失败 → 拒绝（False，保守原则）
        - 无持仓 → 放行（True）
        - 同向残留持仓（本地状态丢失场景）→ 保守拒绝新开仓，交由对账接管流程处理

        Args:
            symbol: 交易对
            direction: 计划开仓方向 ('short'/'long')

        Returns:
            True: 允许开仓；False: 拒绝开仓
        """
        status = await self._get_exchange_position_status(symbol, direction)
        if status == "error":
            logger.warning("查询交易所持仓失败，保守拒绝开仓", symbol=symbol, direction=direction)
            return False
        if status == "opposite":
            logger.warning("交易所存在反向持仓，拒绝开仓", symbol=symbol, direction=direction)
            return False
        if status == "same":
            logger.warning(
                "交易所存在同向持仓但本地无记录，保守跳过开仓",
                symbol=symbol,
                direction=direction,
            )
            return False
        return True

    async def _account_position_close(self, symbol, pos, pnl, current_price, context) -> bool:
        """按持仓身份幂等累计实际盈亏；证据缺失时保留结算状态并阻止新增风险。"""
        pending = getattr(self, "_pending_close_pnl", set())
        self._pending_close_pnl = pending
        if pnl is None:
            if symbol not in pending:
                pending.add(symbol)
                await self._save_state()
            return False
        pending.discard(symbol)
        key = pos.get("position_id") or f"{symbol}:{pos.get('direction')}:{pos.get('opened_at')}"
        accounted = getattr(self, "_accounted_close_pnl", {})
        self._accounted_close_pnl = accounted
        value = float(pnl)
        previous = accounted.get(key)
        if previous is None:
            await self._record_outcome_by_pnl(
                pnl, symbol, pos.get("direction"), pos.get("entry_price", 0), current_price, context,
            )
        self._total_pnl = getattr(self, "_total_pnl", 0.0) + value - (previous or 0.0)
        accounted[key] = value
        return True

    async def _record_outcome_by_pnl(
        self,
        pnl,
        symbol: str,
        direction: str,
        entry_price: float,
        current_price: float,
        context: str,
    ) -> None:
        """按真实已实现盈亏符号记录风控胜负（消除全平仓/时间止损/移动止盈三处重复）。

        Args:
            pnl: 已实现盈亏值（可为 float/Decimal/int）；None 表示无法确定
            symbol: 交易对
            direction: 方向（'long'/'short'）
            entry_price: 入场价（传给 risk_manager.record_loss）
            current_price: 当前价（传给 risk_manager.record_loss）
            context: 语义标签，用于无法确定时的告警上下文（如 "全平仓"/"时间止损"/"移动止盈"）
        """
        if pnl is None:
            logger.warning(
                f"{context}平仓 PnL 无法确定，跳过胜负计数",
                symbol=symbol, direction=direction,
            )
            return
        if pnl > 0:
            self.risk_manager.record_profit()
        elif pnl < 0:
            await self.risk_manager.record_loss(symbol, entry_price, current_price)
        # pnl == 0 盈亏平衡，不计数

    async def _finalize_close_if_filled(
        self,
        symbol: str,
        direction: str,
        result: CloseOutcome,
        *,
        entry_price: float,
        exit_price: float,
        quantity: float,
        close_reason: str,
        pos: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        R04 守卫 + H6 修复：依据平仓结构化结果决定是否执行清理
        （时间止损/移动止盈共用单点，**全平场景补 PNL_SUMMARY 汇总写入**）

        修复根因（H6）：时间止损/移动止盈经本路径平仓后，只调 _writeback_pnl
        做明细 UPDATE + remove_position，从不调 insert_pnl_summary 做汇总 INSERT。
        remove_position 后主循环持仓已为 None，永不再触发全平回写。
        修复方式：remove_position 前复用 _writeback_pnl_for_full_close 的
        "实际成交核对→since 去重"取值链，补一条 PNL_SUMMARY。

        - 完全成交（result.success）：closed_qty>0 时按「实际减仓量」回写明细 PnL →
          补 PNL_SUMMARY 汇总（全平场景） → 撤保护单 → 删持仓 → 返回 True；
          closed_qty<=0 时跳过回写，仅幂等清理并告警；
        - 部分成交：保留仓位，按剩余量重建保护（先撤旧单再重建），告警，返回 False；
        - 失败/仅受理：保留仓位与保护单，不撤单不删仓，告警，返回 False。
        幂等：未成交时本轮不清理，下一监控周期按真实持仓重试，不产生超额单。

        Args:
            symbol: 交易对
            direction: 方向 ('short'/'long')
            result: close_position 返回的结构化减仓结果
            entry_price: 入场价（回写盈亏用）
            exit_price: 平仓价（回写盈亏用）
            quantity: 调用方请求的回写数量（仅用于日志；实际回写量以 result.closed_qty 为准）
            close_reason: 平仓原因（告警文案用；含"止损"时汇总行带 STOP_LOSS 标记）
            pos: 持仓字典（含 opened_at/atr 等，用于汇总写入的开仓时刻取值链）；
                 None 时跳过汇总写入（兼容旧单测）

        Returns:
            bool: True 表示已完全成交并完成清理；False 表示保留仓位待下轮重试
        """
        if result is not None and result.success:
            closed_qty = float(result.closed_qty)
            if closed_qty > 0:
                # 按「交易所确认的实际减仓量」回写，避免 closed_qty=0 时按入参数量虚增盈亏
                await self._writeback_pnl(
                    symbol=symbol,
                    direction=direction,
                    entry_price=entry_price,
                    exit_price=exit_price,
                    quantity=closed_qty,
                    close_order=result.raw,
                )
            else:
                logger.warning(
                    "平仓成功但实际已减仓量为 0，跳过盈亏回写",
                    symbol=symbol,
                    direction=direction,
                    close_reason=close_reason,
                    requested_qty=quantity,
                )

            # 全平后先核对并汇总实际盈亏。收入或成交证据尚未完整时保留仓位身份，
            # 下一轮继续结算；不能用估值清理仓位或更新回撤累计。
            # pos 为 None 仅用于兼容不涉及持仓生命周期的调用。
            if pos is not None:
                try:
                    pnl_from_finalize = await self._writeback_pnl_for_full_close(
                        symbol=symbol,
                        direction=direction,
                        entry_price=entry_price,
                        entry_quantity=float(pos.get("entry_quantity", quantity) or quantity),
                        atr=float(pos.get("atr", 0) or 0),
                        current_price=exit_price,
                        pos=pos,
                    )
                    if pnl_from_finalize is not None:
                        pos["_last_close_pnl"] = pnl_from_finalize
                except Exception as e:
                    # 汇总写入失败不影响主流程（明细已回写），H4 设计：记 ERROR 供后续追踪
                    logger.error(
                        "H6 修复：PNL_SUMMARY 汇总写入异常，明细已回填不受影响",
                        symbol=symbol,
                        direction=direction,
                        close_reason=close_reason,
                        error=str(e),
                    )

                if not await self._account_position_close(
                    symbol, pos, pos.get("_last_close_pnl"), exit_price, close_reason
                ):
                    return False

            if not await self._clear_flat_protection(symbol):
                return False
            self.position_manager.remove_position(symbol)
            await self._reconcile_closed_position(symbol)
            await self._save_state()
            return True

        await self._handle_incomplete_close(symbol, direction, result, close_reason)
        return False

    async def _clear_flat_protection(self, symbol):
        result = await self.position_manager.cancel_all_orders(symbol)
        if not isinstance(result, dict) or result.get("failed") != 0:
            logger.warning("仍有保护单待核对，保留持仓和角色记录", symbol=symbol)
            return False
        return True

    async def _handle_incomplete_close(
        self,
        symbol: str,
        direction: str,
        result: Optional[CloseOutcome],
        close_reason: str,
    ) -> None:
        """
        R04-F4/AC4：平仓未完全成交时的兜底——保留仓位、按情况重建保护并告警

        - 部分成交（closed_qty>0）：按剩余量重建保护（内部先撤旧单再重建；
          撤单失败则保留旧单不叠新单），由 keep_protection_on_partial 开关控制；
        - 失败/仅受理：保留仓位与既有保护单，不撤单不删仓。

        Args:
            symbol: 交易对
            direction: 方向 ('short'/'long')
            result: 减仓结果（可为 None）
            close_reason: 平仓原因
        """
        status = result.status if result is not None else "FAILED"
        detail = result.reason if result is not None else "无平仓结果"
        closed_qty = result.closed_qty if result is not None else Decimal("0")
        keep_protection = self.config.get("trading", {}).get("close_order", {}).get(
            "keep_protection_on_partial", True
        )
        if closed_qty > 0 and keep_protection:
            try:
                await self._replenish_single_position(symbol)
            except Exception as e:
                logger.warning("部分平仓后重建保护单失败，保留旧单不叠新单",
                               symbol=symbol, error=str(e))
        logger.warning("平仓未完全成交，保留仓位待下轮重试",
                       symbol=symbol, direction=direction, close_reason=close_reason,
                       status=status, detail=detail)
        await self._send_anomaly_alert(
            f"【HRS策略平仓未完成】\n交易对: {symbol}\n方向: {direction}\n"
            f"平仓原因: {close_reason}\n状态: {status}\n说明: {detail}\n"
            f"已保留仓位与保护单，下一周期重试"
        )

    async def _send_anomaly_alert(self, message: str) -> None:
        """
        发送异常告警（FR-01/04 共用，复用 anomaly_alert 事件开关）

        Args:
            message: 告警内容
        """
        if not self._should_notify("anomaly_alert"):
            return
        try:
            await self.notification_client.send(message=message, level="warning", project="hrs")
        except Exception as e:
            logger.warning("发送异常告警失败", error=str(e))

    async def _alert_signal_db_failure(
        self,
        kind: str,
        *,
        symbol: Optional[str] = None,
        direction: Optional[str] = None,
        signal_id: Optional[int] = None,
        resolution: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        """
        RK1: 信号落库/更新失败的可识别告警（收敛三处失败路径）。

        复用 shared/notification.py::send_alert，走独立 alert webhook；
        开关读 config.yaml::notification.events.signal_db_failure。
        kind 区分三类来源：insert_failed / signal_id_missing / update_failed。

        Args:
            kind: 失败类型标识
            symbol: 交易对（insert_failed 时必有）
            direction: 方向（insert_failed 时必有）
            signal_id: 信号主键（update_failed 时必有）
            resolution: 结果状态（signal_id_missing / update_failed 时必有）
            error: 异常信息字符串
        """
        # 防御：notification 相关属性在最小 fixture 中可能未初始化
        # 未初始化等同于"通知未启用"，跳过不影响主流程
        if not hasattr(self, "_notif_enabled"):
            return
        if not self._should_notify("signal_db_failure"):
            return
        parts = [f"kind={kind}"]
        if symbol:
            parts.append(f"symbol={symbol}")
        if direction:
            parts.append(f"direction={direction}")
        if signal_id is not None:
            parts.append(f"signal_id={signal_id}")
        if resolution:
            parts.append(f"resolution={resolution}")
        if error is not None:
            parts.append(f"error={error}")
        try:
            await self.notification_client.send_alert(
                title="HRS信号落库失败",
                message="; ".join(parts),
                level="warning",
            )
        except Exception as e:
            logger.warning("发送信号落库告警失败", error=str(e))

    # ==================== P2-4: 通知事件 ====================

    def _should_notify(self, event: str) -> bool:
        """
        P2-4: 检查是否应发送指定类型的通知

        Args:
            event: 通知事件名称，如 'open_position', 'close_position', 'stop_loss', 'take_profit'

        Returns:
            True: 应发送通知；False: 不发送
        """
        if not self._notif_enabled:
            return False
        if not self._notif_events:
            return True  # 未配置事件列表时默认全部发送
        return self._notif_events.get(event, True)

    async def _send_position_close_notification(
        self,
        symbol: str,
        direction: str,
        reason: str,
        current_price: float,
        entry_price: float,
    ) -> None:
        """
        P2-4: 发送平仓/止损/止盈通知

        Args:
            symbol: 交易对
            direction: 方向
            reason: 平仓原因（时间止损/移动止盈/止盈成交等）
            current_price: 平仓价格
            entry_price: 入场价格
        """
        # 根据原因判断事件类型
        if "止损" in reason:
            event = "stop_loss"
        elif "止盈" in reason:
            event = "take_profit"
        else:
            event = "close_position"

        if not self._should_notify(event):
            return

        try:
            if direction == "short":
                pnl_pct = (entry_price - current_price) / entry_price
            else:
                pnl_pct = (current_price - entry_price) / entry_price

            pnl_label = "盈利" if pnl_pct > 0 else "亏损"

            message = (
                f"【HRS策略平仓通知】\n"
                f"交易对: {symbol}\n"
                f"方向: {direction}\n"
                f"平仓原因: {reason}\n"
                f"入场价: {entry_price}\n"
                f"平仓价: {current_price}\n"
                f"{pnl_label}: {pnl_pct:.2%}\n"
                f"时间: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} UTC"
            )
            level = "warning" if pnl_pct < 0 else "info"
            await self.notification_client.send(message=message, level=level, project="hrs")
        except Exception as e:
            logger.warning("发送平仓通知失败", symbol=symbol, error=str(e))

    # ==================== P1-8: 连续亏损通知相关 ====================

    async def _send_risk_notification(self, message: str, level: str, project: str) -> None:
        """
        P1-8: 风控通知回调

        由 risk_manager 在触发暂停/熔断时调用。

        Args:
            message: 通知消息
            level: 通知级别
            project: 项目名称
        """
        try:
            if self.notification_client:
                await self.notification_client.send(
                    message=message,
                    level=level,
                    project=project,
                )
        except Exception as e:
            logger.warning("发送风控通知失败", error=str(e))

    def _get_pause_info(self) -> Optional[Dict[str, Any]]:
        """
        P1-8: 获取暂停状态信息

        Returns:
            暂停信息字典，包含 reason 和 until，无暂停返回 None
        """
        now = datetime.now(timezone.utc)
        # 通过 risk_manager 的内部状态获取暂停信息
        rm = self.risk_manager

        if rm.pause_until and now < rm.pause_until:
            return {
                "reason": "连续亏损暂停",
                "until": rm.pause_until,
            }
        if rm.drawdown_pause_until and now < rm.drawdown_pause_until:
            return {
                "reason": "回撤熔断",
                "until": rm.drawdown_pause_until,
            }
        return None

    # ==================== Fix #2: 定期清理残留订单 ====================

    async def _cleanup_orphan_orders(self) -> None:
        """
        定期清理残留订单（Fix #2，需求 9.5 节，已废弃API）

        条件单查询API（/papi/v1/um/algo/openOrders）已废弃，
        不再通过交易所查询僵尸订单。
        取消条件单改由以下方式处理：
        - 平仓时通过 position_manager.cancel_all_orders() 使用本地记录的 algoId 取消
        - 补单时通过 executor._replenish_position_orders() 取消旧条件单后重新设置
        """
        logger.debug("条件单查询API已废弃，跳过定期清理残留订单")

    # ==================== Fix #7: K线缓存运行期定期清理 ====================

    def _trim_klines_cache(self) -> None:
        """
        K线缓存运行期定期清理（Fix #7，需求 11.1 节末尾）

        定期裁剪缓存的K线数据，确保1h K线不超过 keep_count 根，
        4h K线不超过 synthetic_4h_count 根，避免内存持续增长。
        """
        now = datetime.now(timezone.utc)
        if (
            self._last_klines_trim is not None
            and (now - self._last_klines_trim).total_seconds() < self._klines_trim_interval_seconds
        ):
            return

        self._last_klines_trim = now
        kline_config = self.config.get("kline", {})
        keep_count = kline_config.get("keep_count", 168)
        synthetic_count = kline_config.get("synthetic_4h_count", 50)

        trimmed_1h = 0
        trimmed_4h = 0

        # 裁剪1h K线缓存
        for symbol in list(self._klines_cache.keys()):
            klines = self._klines_cache[symbol]
            if len(klines) > keep_count:
                self._klines_cache[symbol] = klines[-keep_count:]
                trimmed_1h += 1

        # 裁剪4h K线缓存
        for symbol in list(self._klines_4h_cache.keys()):
            klines = self._klines_4h_cache[symbol]
            if len(klines) > synthetic_count:
                self._klines_4h_cache[symbol] = klines[-synthetic_count:]
                trimmed_4h += 1

        if trimmed_1h > 0 or trimmed_4h > 0:
            logger.debug("K线缓存已裁剪", trimmed_1h=trimmed_1h, trimmed_4h=trimmed_4h)

    # ==================== Fix #8: 资金费率结算时间安全检查 ====================

    def _is_settlement_skip_window(self) -> bool:
        """
        资金费率结算时间安全检查（Fix #8，需求 4.2 节/9.2 节）

        检查当前时间是否在资金费率结算后的5分钟跳过窗口内。
        虽然代码已实现历史费率查询，但此方法作为容错兜底：
        在结算后5分钟内跳过评分，避免因费率跳变导致的信号误判。

        Returns:
            True: 当前处于跳过窗口，应跳过评分
        """
        funding_config = self.config.get("funding_rate", {})
        # 如果已启用历史费率，则不需要跳过
        if funding_config.get("use_historical", True):
            return False

        # 备选方案：结算后5分钟内跳过评分
        skip_minutes = funding_config.get("skip_minutes_after_settlement", 5)
        settlement_times = funding_config.get("settlement_times", ["00:00", "08:00", "16:00"])

        # 转换为 UTC+8 时间
        now_utc8 = datetime.now(timezone.utc) + timedelta(hours=8)
        current_hour = now_utc8.hour
        current_minute = now_utc8.minute

        for st in settlement_times:
            try:
                st_hour, st_minute = map(int, st.split(":"))
                # 检查是否在结算后 skip_minutes 分钟内
                if st_hour == current_hour:
                    if st_minute <= current_minute < st_minute + skip_minutes:
                        logger.debug(
                            "资金费率结算窗口，跳过评分",
                            settlement_time=st,
                            current_time=f"{current_hour:02d}:{current_minute:02d}",
                        )
                        return True
            except (ValueError, IndexError):
                continue

        return False
