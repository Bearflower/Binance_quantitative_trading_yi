"""
Dashboard 数据模型
定义 API 请求和响应的数据结构
"""
from typing import List, Dict, Optional, Any
from decimal import Decimal

from pydantic import BaseModel, Field


# ========================================
# 基础模型
# ========================================

class BaseResponse(BaseModel):
    """基础响应模型"""

    code: int = Field(0, description="状态码，0表示成功")
    message: str = Field("success", description="响应消息")


class HealthData(BaseModel):
    """健康检查数据"""

    status: str = Field(..., description="服务状态")
    timestamp: str = Field(..., description="时间戳")
    version: str = Field(..., description="版本号")


class HealthResponse(BaseResponse):
    """健康检查响应"""

    data: HealthData = Field(..., description="健康检查数据")


class ErrorResponse(BaseModel):
    """错误响应"""

    code: str = Field(..., description="错误码")
    message: str = Field(..., description="错误信息")
    details: Dict[str, Any] = Field(
        default_factory=dict,
        description="错误详情"
    )


# ========================================
# 策略相关模型
# ========================================

class LedgerMetadata(BaseModel):
    classic_cutover_ms: Optional[int] = None
    mode_segments: Optional[list] = None
    cutover_income_gap: Optional[Dict[str, int]] = None
    verified_classic_income: Optional[Dict[str, Any]] = None
    manual_attribution_count: Optional[int] = None
    manual_closure_count: Optional[int] = None
    report_id: Optional[str] = None
    publication_status: Optional[str] = None
    refresh_error: Optional[str] = None
    report_version: Optional[str] = None
    income_archive_end_ms: Optional[int] = None
    archive_attribution_count: Optional[int] = None
    account_id: Optional[str] = None
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    requested_end_ms: Optional[int] = None
    as_of: Optional[str] = None
    stale_seconds: Optional[float] = None
    account_coverage_complete: Optional[bool] = None
    strategy_attribution_complete: Optional[bool] = None
    coverage_gaps: List[str] = Field(default_factory=list)
    other_asset_totals: Dict[str, str] = Field(default_factory=dict)
    observed_pnl: Optional[str] = None
    funding: Optional[str] = None
    data_quality: Optional[str] = None
    perf_caliber: Optional[str] = None
    perf_reason: Optional[str] = None
    win_rate_caliber: Optional[str] = None
    win_rate_reason: Optional[str] = None
    win_sample_start: Optional[str] = None
    win_sample_partial: Optional[bool] = None
    win_archive_sample_count: Optional[int] = None
    win_live_sample_count: Optional[int] = None


class StrategySummary(LedgerMetadata):
    """策略摘要（用于总览和列表）"""

    id: str = Field(..., description="策略ID")
    name: str = Field(..., description="策略名称")
    emoji: str = Field("", description="策略图标")
    open_position_count: int = Field(0, description="当前持仓数量")
    open_margin: str = Field("0", description="当前持仓保证金")
    order_count: Optional[int] = Field(None, description="订单数")
    fill_count: Optional[int] = Field(None, description="成交数")
    closed_count: Optional[int] = Field(None, description="平仓数")
    win_count: Optional[int] = Field(None, description="盈利笔数")
    loss_count: Optional[int] = Field(None, description="亏损笔数")
    total_pnl: Optional[str] = Field(None, description="总盈亏（净）")
    gross_pnl: Optional[str] = Field(None, description="毛利润（不含佣金）")
    commission: Optional[str] = Field(None, description="佣金支出（负值）")
    win_rate: Optional[float] = Field(None, description="胜率")
    sharpe: Optional[float] = Field(None, description="策略年化夏普比率")
    max_drawdown: Optional[float] = Field(None, description="策略最大回撤(0~1)")
    perf_window_start: Optional[str] = Field(None, description="绩效样本窗口起点(ISO日期，滚动窗口)")
    perf_window_end: Optional[str] = Field(None, description="绩效样本窗口终点(ISO日期)")
    perf_sample_count: Optional[int] = Field(None, description="绩效样本数(天数)")
    error: Optional[str] = Field(None, description="错误信息")


class SymbolDetail(LedgerMetadata):
    """币种明细"""

    symbol: str = Field(..., description="交易对")
    order_count: Optional[int] = Field(None, description="订单数")
    fill_count: Optional[int] = Field(None, description="成交数")
    wins: Optional[int] = Field(None, description="盈利笔数")
    losses: Optional[int] = Field(None, description="亏损笔数")
    total_pnl: Optional[str] = Field(None, description="总盈亏（净）")
    gross_pnl: Optional[str] = Field(None, description="毛利润（不含佣金）")
    commission: Optional[str] = Field(None, description="佣金支出（负值）")
    win_rate: Optional[float] = Field(None, description="胜率")
    data_quality: str = Field("ok", description="数据质量")
    quality_note: str = Field("", description="质量说明")


class StrategyDetailData(LedgerMetadata):
    """策略详情数据"""

    id: str = Field(..., description="策略ID")
    name: str = Field(..., description="策略名称")
    emoji: str = Field("", description="策略图标")
    open_position_count: int = Field(0, description="当前持仓数量")
    open_margin: str = Field("0", description="当前持仓保证金")
    order_count: Optional[int] = Field(None, description="订单数")
    fill_count: Optional[int] = Field(None, description="成交数")
    closed_count: Optional[int] = Field(None, description="平仓数")
    win_count: Optional[int] = Field(None, description="盈利笔数")
    loss_count: Optional[int] = Field(None, description="亏损笔数")
    total_pnl: Optional[str] = Field(None, description="总盈亏（净）")
    gross_pnl: Optional[str] = Field(None, description="毛利润（不含佣金）")
    commission: Optional[str] = Field(None, description="佣金支出（负值）")
    win_rate: Optional[float] = Field(None, description="胜率")
    sharpe: Optional[float] = Field(None, description="已实现收益年化夏普")
    max_drawdown: Optional[float] = Field(None, description="已实现收益最大回撤")
    perf_window_start: Optional[str] = None
    perf_window_end: Optional[str] = None
    perf_sample_count: Optional[int] = None
    avg_daily_orders: Optional[float] = Field(None, description="日均订单数")
    symbols: List[SymbolDetail] = Field(
        default_factory=list,
        description="币种明细"
    )
    daily_counts: Dict[str, int] = Field(
        default_factory=dict,
        description="逐日分布"
    )
    data_source: str = Field("binance_api", description="数据来源")
    validation_warnings: List[str] = Field(
        default_factory=list,
        description="校验警告"
    )
    error: Optional[str] = Field(None, description="错误信息")
    updated_at: str = Field(..., description="更新时间")


class StrategyDetail(BaseResponse):
    """策略详情响应"""

    data: StrategyDetailData = Field(..., description="策略详情数据")


# ========================================
# 总览相关模型
# ========================================

class VerifiedPerformancePeriod(BaseModel):
    """Account performance for a continuous interval within an incomplete year."""

    window_start: str
    window_end: str
    sample_count: int
    missing_opening_days: int
    sharpe: Optional[float] = None
    max_drawdown: Optional[float] = None
    reason: Optional[str] = None
    caliber: str


class OverviewData(LedgerMetadata):
    total_funding: Optional[str] = None
    unattributed_pnl: Optional[str] = None
    unattributed_count: Optional[int] = None
    unattributed_absolute: Optional[str] = None
    """总览数据"""

    total_pnl: Optional[str] = Field(..., description="总盈亏（净）")
    total_gross_pnl: Optional[str] = Field(None, description="总毛利润（不含佣金）")
    total_commission: Optional[str] = Field(None, description="总佣金支出（负值）")
    total_unrealized_pnl: Optional[str] = Field(None, description="浮动盈亏（未实现，实时）")
    total_orders: Optional[int] = Field(..., description="总订单数")
    total_closed: Optional[int] = Field(..., description="总平仓数")
    total_wins: Optional[int] = Field(..., description="总盈利笔数")
    win_rate: Optional[float] = Field(..., description="总胜率")
    win_rate_caliber: Optional[str] = Field(None, description="胜率样本口径")
    win_rate_reason: Optional[str] = Field(None, description="胜率样本状态或不可计算原因")
    win_sample_start: Optional[str] = Field(None, description="可验证仓位样本起点")
    win_sample_partial: Optional[bool] = Field(None, description="样本是否仅覆盖报告窗口的一部分")
    total_sharpe: Optional[float] = Field(None, description="账户级年化夏普比率")
    total_max_drawdown: Optional[float] = Field(None, description="账户级最大回撤(0~1)")
    total_perf_window_start: Optional[str] = Field(None, description="账户级绩效样本窗口起点(ISO日期)")
    total_perf_window_end: Optional[str] = Field(None, description="账户级绩效样本窗口终点(ISO日期)")
    total_perf_sample_count: Optional[int] = Field(None, description="账户级绩效样本数(天数)")
    total_perf_caliber: Optional[str] = Field(None, description="账户绩效计算口径")
    total_perf_reason: Optional[str] = Field(None, description="绩效不可计算原因")
    total_verified_period: Optional[VerifiedPerformancePeriod] = Field(None, description="已核实区间的账户绩效")
    strategies: List[StrategySummary] = Field(
        ...,
        description="策略列表"
    )
    report_type: str = Field(..., description="报告类型")
    updated_at: str = Field(..., description="更新时间")


class OverviewResponse(BaseResponse):
    """总览响应"""

    data: OverviewData = Field(..., description="总览数据")


class StrategiesData(BaseModel):
    """策略列表数据"""

    strategies: List[StrategySummary] = Field(
        ...,
        description="策略列表"
    )
    report_type: str = Field(..., description="报告类型")
    updated_at: str = Field(..., description="更新时间")


class StrategiesResponse(BaseResponse):
    """策略列表响应"""

    data: StrategiesData = Field(..., description="策略列表数据")


class SymbolsData(BaseModel):
    """币种明细数据"""

    strategy_id: str = Field(..., description="策略ID")
    symbols: List[SymbolDetail] = Field(
        ...,
        description="币种明细列表"
    )
    report_type: str = Field(..., description="报告类型")
    updated_at: str = Field(..., description="更新时间")


class SymbolsResponse(BaseResponse):
    """币种明细响应"""

    data: SymbolsData = Field(..., description="币种明细数据")


# ========================================
# 账户净资产模型
# ========================================

class EquityData(BaseModel):
    """合约账户净资产数据"""

    account_mode: Optional[str] = None
    total_equity: str = Field(..., description="合约账户净资产（含未实现盈亏）")
    available_balance: str = Field("0", description="可用余额")
    open_positions: int = Field(0, description="当前持仓数（非零持仓）")
    updated_at: str = Field(..., description="数据更新时间")


class EquityResponse(BaseResponse):
    """净资产响应"""

    data: EquityData = Field(..., description="净资产数据")


# ========================================
# 趋势相关模型
# ========================================

class TrendDataPoint(LedgerMetadata):
    """趋势数据点"""

    date: str = Field(..., description="日期")
    total_pnl: Optional[str] = Field(None, description="总盈亏")
    win_rate: Optional[float] = Field(None, description="胜率")
    order_count: Optional[int] = Field(None, description="订单数")


class TrendData(BaseModel):
    """趋势数据"""

    trends: List[TrendDataPoint] = Field(
        ...,
        description="趋势数据列表"
    )
    report_type: str = Field(..., description="报告类型")
    updated_at: str = Field(..., description="更新时间")


class TrendResponse(BaseResponse):
    """趋势响应"""

    data: TrendData = Field(..., description="趋势数据")


# ========================================
# 元数据相关模型
# ========================================

class StrategyMeta(BaseModel):
    """策略元数据"""

    id: str = Field(..., description="策略ID")
    name: str = Field(..., description="策略名称")
    description: str = Field("", description="策略描述")


class MetadataData(BaseModel):
    """元数据"""

    strategies: List[StrategyMeta] = Field(
        ...,
        description="策略列表"
    )
    version: str = Field(..., description="版本号")
    updated_at: str = Field(..., description="更新时间")


class MetadataResponse(BaseResponse):
    """元数据响应"""

    data: MetadataData = Field(..., description="元数据")


# ========================================
# 收益率（基于净资产快照）
# ========================================

class ReturnsData(BaseModel):
    """账户未剔除现金流的净值变动数据（保留旧 API 字段名兼容）。"""

    cashflow_adjusted: bool = False
    metric_basis: str = "unadjusted_equity_change"
    investment_return_yield: Optional[float] = Field(
        None, description="现金流调整后的投资收益率（百分比）；缺资金流水和时点估值时为 null")
    investment_return_unavailable: bool = True
    investment_return_unavailable_reasons: list[str] = Field(
        default_factory=lambda: ["cashflow_events_unavailable", "event_time_equity_unavailable"])

    period: str = Field(..., description="周期：daily/weekly/monthly")
    equity: str = Field("0", description="当前净资产")
    # yield 为 Python 保留字，用 alias 保持 API 字段名一致（service 返回 dict 键为 "yield"）
    yield_: Optional[float] = Field(None, alias="yield", description="净值变动率（%，未剔除出入金）")
    yield_text: str = Field("--", description="收益率展示文本")
    yield_unavailable: bool = Field(False, description="收益率是否不可用")
    classic_start_date: Optional[str] = Field(None, description="跨切换期时实际采用的经典账户起始日")
    period_start_equity: Optional[str] = Field(None, description="期初净资产")
    period_pnl: Optional[str] = Field(None, description="期初至今净值变动（未剔除出入金）")
    snapshot_date: str = Field(..., description="快照日期")

    model_config = {"populate_by_name": True}


class ReturnsResponse(BaseResponse):
    """收益率响应"""

    data: ReturnsData = Field(..., description="收益率数据")


# ========================================
# AI 监控（调优执行 + 月度分配 + 最近建议）
# ========================================

class AiTuningRun(BaseModel):
    """AI 调优执行记录"""

    strategy_id: Optional[str] = Field(None, description="策略ID")
    strategy_name: Optional[str] = Field(None, description="策略名称")
    status: Optional[str] = Field(None, description="状态：success/skip/error")
    run_key: Optional[str] = Field(None, description="批次标识（周日日期）")
    executed_at: Optional[str] = Field(None, description="执行时间")


class AllocationEntry(BaseModel):
    """月度资金分配条目"""

    strategy_id: Optional[str] = Field(None, description="策略ID")
    strategy_name: Optional[str] = Field(None, description="策略名称")
    allocated_amount: Optional[float] = Field(None, description="分配金额（USDT）")
    allocated_ratio: Optional[float] = Field(None, description="分配比例")
    occupied_amount: Optional[float] = Field(None, description="占用金额（家庭级持仓保证金合计）")
    occupied_ratio: Optional[float] = Field(None, description="占用比（持仓保证金/分配金额）")
    rank: Optional[int] = Field(None, description="排名")


class CapitalAllocationItem(BaseModel):
    """月度资金分配"""

    month: Optional[str] = Field(None, description="分配月份")
    total_capital: Optional[str] = Field(None, description="总资金")
    strategy_count: int = Field(0, description="策略数量")
    entries: List[AllocationEntry] = Field(default_factory=list, description="分配条目")
    status: Optional[str] = Field(None, description="状态")


class SuggestionItem(BaseModel):
    """最近 AI 建议"""

    strategy_id: Optional[str] = Field(None, description="策略ID")
    strategy_name: Optional[str] = Field(None, description="策略名称")
    created_at: Optional[str] = Field(None, description="创建时间")
    status: Optional[str] = Field(None, description="周度调优状态：success=已调整 / skip=无需调整 / error=异常")
    adjustments: List[str] = Field(default_factory=list, description="调整建议")
    is_applied: bool = Field(False, description="是否已应用")
    is_rejected: bool = Field(False, description="是否已拒绝")


class AiMonitorData(BaseModel):
    """AI 监控数据"""

    tuning_runs: List[AiTuningRun] = Field(default_factory=list, description="调优执行记录")
    capital_allocation: Optional[CapitalAllocationItem] = Field(
        None, description="月度资金分配"
    )
    recent_suggestions: List[SuggestionItem] = Field(
        default_factory=list, description="最近优化建议"
    )
    refresh_info: Optional[Dict[str, Any]] = Field(
        None, description="持仓数据刷新信息（refresh_interval/refresh_in）"
    )


class AiMonitorResponse(BaseResponse):
    """AI 监控响应"""

    data: AiMonitorData = Field(..., description="AI 监控数据")


# ========================================
# 风控模块
# ========================================

class StopTrendItem(BaseModel):
    """止损趋势点"""

    date: str = Field(..., description="日期（MM-DD）")
    count: int = Field(0, description="止损单笔数")


class RiskData(BaseModel):
    """风控指标数据"""

    total_position_margin: str = Field("0", description="当前总持仓保证金")
    margin_limit: Optional[str] = Field(None, description="持仓上限（月度分配总额）")
    limit_occupancy: Optional[float] = Field(None, description="占用率（%）")
    account_ratio_caps: Dict[str, float] = Field(
        default_factory=dict, description="各策略真实 cap 对账"
    )
    equity_ratio_occupancy: Optional[float] = Field(None, description="净资产占用率（%）")
    available_margin: Optional[str] = Field(None, description="可用保证金")
    approaching_threshold: bool = Field(False, description="是否逼近阈值")
    threshold_exceeded: bool = Field(False, description="是否超限")
    recent_stop_count: int = Field(0, description="近 N 天止损单笔数")
    recent_stop_trend: List[StopTrendItem] = Field(
        default_factory=list, description="止损每日分布"
    )
    consecutive_loss_days: int = Field(0, description="连续亏损天数")
    max_drawdown_period: Optional[str] = Field(None, description="最大回撤发生日期")
    drawdown_pct: Optional[float] = Field(None, description="最大单日回撤（%）")
    daily_drawdown_pct: Optional[float] = Field(None, description="单日回撤阈值（%）")
    updated_at: str = Field(..., description="更新时间")
    refresh_info: Optional[Dict[str, Any]] = Field(
        None, description="持仓数据刷新信息（refresh_interval/refresh_in）"
    )


class RiskResponse(BaseResponse):
    """风控响应"""

    data: RiskData = Field(..., description="风控指标数据")
