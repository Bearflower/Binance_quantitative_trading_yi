"""
90 天准备度审计结果数据模型

定义候选策略的各项准备度指标和最终审计结果。
"""

from dataclasses import asdict, dataclass, field
from typing import Dict, List, Optional


@dataclass(frozen=True)
class RegimeEvidence:
    """把采集能力、窗口实测和查询故障分开，避免把不可达门槛当作样本不足。"""

    required_count: int
    source: Optional[str]
    status: str
    supported_labels: List[str] = field(default_factory=list)
    observed_labels: List[str] = field(default_factory=list)
    missing_rows: Optional[int] = None
    excluded_rows: Optional[int] = None

    @property
    def gate_status(self) -> str:
        if self.required_count == 0:
            return "not_required"
        if self.status == "unknown_source":
            return "unknown_source"
        if self.required_count > len(self.supported_labels):
            return "unreachable"
        if self.status == "query_failed":
            return "query_failed"
        return "met" if len(self.observed_labels) >= self.required_count else "insufficient"

    def gaps(self) -> List[str]:
        """不可达原因与当次查询缺口可以同时出现，供原审计命令逐条展示。"""
        gaps = []
        if self.gate_status == "unreachable":
            reason = (
                f"当前仅支持 {'/'.join(self.supported_labels)} 共 {len(self.supported_labels)} 类"
                if self.supported_labels else "当前策略未采集市场状态标签"
            )
            gaps.append(
                f"市场状态门槛不可达（要求 {self.required_count} 类，{reason}），"
                "需先审定实验范围，继续积累现有信号无法达标"
            )
        if self.status == "unknown_source":
            gaps.append("尚未核实该策略的市场状态标签来源")
        elif self.status == "query_failed":
            gaps.append("市场状态查询失败，无法核实窗口内的标签")
        elif self.status == "empty":
            gaps.append("有效信号中无当前模型可识别的市场状态")
        if self.missing_rows or self.excluded_rows:
            gaps.append(
                f"有效信号中 {self.missing_rows} 条缺少市场状态，"
                f"{self.excluded_rows} 条标签不属于当前模型，均不计入覆盖"
            )
        return gaps


@dataclass(frozen=True)
class CandidateReadiness:
    """单个候选策略的准备度指标"""
    strategy_id: str

    # --- 基础数据量 ---
    closed_trades: int          # 窗口内已平仓交易数
    effective_signals: int      # 窗口内有效信号数（来自该策略 schema 下的信号表，按 ILIKE '%signal%' 探测）
    regime_count: int           # 窗口内覆盖的市场状态数

    # --- 字段完整度 ---
    complete_trade_ratio: float         # trade_records 必填字段完整度
    config_identity_ratio: float        # 配置身份可追溯度（版本覆盖层 ↔ 交易记录）
    # 按策略 universe 逐 symbol 加权的覆盖率（sum(actual)/sum(expected)），
    # expected/actual 均按闭合 bar 计数、去重 open_time，缺表按 0%。
    kline_coverage: float
    external_snapshot_coverage: float   # 外部时点快照完整度（OI/市值/资金费率/情绪）

    # --- 外部快照门禁策略级元数据 ---
    # 取值："required"（缺失即 ineligible）或 "not_required_for_current_manifest"（报告项）
    external_snapshot_requirement: str = "required"
    # 失败原因代码：required_historical_external_snapshots_missing / not_required_for_current_manifest
    external_snapshot_reason: str = ""
    external_snapshot_expected: int = 0
    external_snapshot_complete: int = 0
    external_snapshot_evidence_start: Optional[str] = None
    external_snapshot_sources: List[str] = field(default_factory=list)

    # --- 失败清单（每个条目对应一个未过的 gate，含实际值和阈值）---
    failures: List[str] = field(default_factory=list)

    # --- 数据缺口（无法采集的指标来源说明，用于报告）---
    gaps: List[str] = field(default_factory=list)

    # --- K 线覆盖逐 symbol/interval 细目（阶段二 Task 3）---
    # 由 kline_coverage.compute_kline_coverage 填充；内容为 JSON 安全的字典
    # （datetime 一律 isoformat 字符串），ReadinessResult.to_dict → asdict 后可直接 json.dumps。
    # 键：symbol / interval / expected / actual / coverage / missing_ranges（ISO 字符串对）/ gap
    kline_symbols: List[Dict] = field(default_factory=list)

    # 原报告构造调用允许省略，审计器始终填入门槛判定和对应的采集证据。
    regime_status: str = ""
    regime_evidence: Optional[RegimeEvidence] = None

    @property
    def eligible(self) -> bool:
        """无失败项即为合格"""
        return not self.failures


@dataclass(frozen=True)
class ReadinessResult:
    """全部候选策略的审计结果"""
    as_of: str                  # 审计截止时间（ISO 8601）
    window_days: int            # 审计窗口长度（天）
    decision: str               # SELECT / STOP
    selected_strategy: Optional[str]
    candidates: Dict[str, CandidateReadiness]

    def to_dict(self) -> Dict:
        """可 JSON 序列化的字典（嵌套 CandidateReadiness 也展开）"""
        return {
            "as_of": self.as_of,
            "window_days": self.window_days,
            "decision": self.decision,
            "selected_strategy": self.selected_strategy,
            "candidates": {
                sid: asdict(cr) for sid, cr in self.candidates.items()
            },
        }
