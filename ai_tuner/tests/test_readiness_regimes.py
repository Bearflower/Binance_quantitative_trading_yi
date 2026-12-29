"""研究门槛与信号证据回归，不访问数据库或交易接口。"""

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest

from ai_tuner.readiness.auditor import ReadinessAuditor
from scripts import ai_tuner_mvp
from tests.test_ai_tuner_mvp.conftest import BASELINE_RESPONSES, FakeDB

AS_OF = datetime(2026, 12, 13, tzinfo=timezone.utc)
AGGRESSIVE = "btc_eth_aggressive"


@pytest.fixture
def config():
    return ai_tuner_mvp.load_resolved_config()


def label_db(regimes, missing=0, excluded=0):
    return FakeDB({
        **BASELINE_RESPONSES,
        "AS regimes": {
            "regimes": regimes,
            "missing_rows": missing,
            "excluded_rows": excluded,
        },
    })


async def test_real_cli_reports_both_unreachable_reasons(tmp_path, monkeypatch, capsys):
    """接入原命令的 JSON 及中文摘要，保留 STOP 退出码。"""
    db = label_db(["RANGING", "STRONG_TREND"], missing=7, excluded=4)

    @asynccontextmanager
    async def open_stub(_):
        yield db

    monkeypatch.setattr(ai_tuner_mvp, "_open_db", open_stub)
    output = tmp_path / "readiness.json"
    assert await ai_tuner_mvp.run_audit(AS_OF, output) == 2
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["decision"] == "STOP"
    assert report["selected_strategy"] is None
    aggr, hrs = (report["candidates"][key] for key in (AGGRESSIVE, "hrs"))
    assert aggr["regime_status"] == hrs["regime_status"] == "unreachable"
    assert aggr["regime_count"] == 2
    assert aggr["regime_evidence"] == {
        "required_count": 3,
        "source": "btc_eth_aggressive.trade_signals.metadata.market_state",
        "supported_labels": ["STRONG_TREND", "RANGING"],
        "observed_labels": ["STRONG_TREND", "RANGING"],
        "missing_rows": 7,
        "excluded_rows": 4,
        "status": "observed",
    }
    assert hrs["regime_count"] == 0
    assert hrs["regime_evidence"]["status"] == "not_collected"
    assert hrs["regime_evidence"]["source"] is None
    assert hrs["regime_evidence"]["missing_rows"] is None
    assert "regime_count 0 < 3" in hrs["failures"]
    summary = capsys.readouterr().out
    assert summary.count("市场状态门槛不可达") == 2
    assert "未采集市场状态标签" in summary
    assert "7 条缺少市场状态" in summary and "4 条标签不属于当前模型" in summary


async def test_current_enum_and_effective_signals_define_label_evidence(config):
    """防止模型漂移、撤销信号混入或旧标签伪装成第三类。"""
    from strategies.btc_eth_aggressive.market_state import MarketState

    db = label_db(["RANGING", "RANGING", "STRONG_TREND", "WEAK_TREND", "TREND"])
    result = await ReadinessAuditor(db, config).run(AS_OF)
    candidate = result.candidates[AGGRESSIVE]
    assert candidate.regime_count == 2
    assert candidate.regime_evidence.observed_labels == [state.value for state in MarketState]
    assert not candidate.eligible
    [(_, sql, args)] = [call for call in db.call_args_log if "AS regimes" in call[1]]
    assert "status IN ('pending','executed')" in sql
    assert "created_at >= $1 AND created_at < $2" in sql
    assert "label = ANY($3::text[])" in sql and "label <> ALL($3::text[])" in sql
    assert args[2] == [state.value for state in MarketState]
    [signal_window] = [params for _, query, params in db.call_args_log
                       if "AS cnt" in query and "FROM btc_eth_aggressive.trade_signals" in query]
    assert args[:2] == signal_window


@pytest.mark.parametrize("minimum, labels, gate, state, selected", [
    (3, [], "unreachable", "empty", None),
    (2, ["WEAK_TREND"], "insufficient", "empty", None),
    (2, ["STRONG_TREND", "WEAK_TREND"], "insufficient", "observed", None),
    (2, ["STRONG_TREND", "RANGING"], "met", "observed", AGGRESSIVE),
    (3, 3, "unreachable", "query_failed", None),
    (2, 3, "query_failed", "query_failed", None),
])
async def test_configured_gate_requires_verifiable_labels(config, minimum, labels, gate, state, selected):
    """只在内存中模拟不同实验门槛，旧聚合计数无法证明任何一类标签。"""
    config["purpose_driven_mvp"]["readiness"]["min_regime_count"] = minimum
    result = await ReadinessAuditor(label_db(labels), config).run(AS_OF)
    candidate = result.candidates[AGGRESSIVE]
    assert candidate.regime_status == gate
    assert candidate.regime_evidence.status == state
    assert candidate.regime_evidence.required_count == minimum
    assert result.selected_strategy == selected
    assert result.decision == ("SELECT" if selected else "STOP")
    assert candidate.eligible == bool(selected)


async def test_query_failure_preserves_structural_block(config):
    db = FakeDB(errors={"AS regimes": RuntimeError("模拟查询失败")})
    result = await ReadinessAuditor(db, config).run(AS_OF)
    candidate = result.candidates[AGGRESSIVE]
    assert candidate.regime_status == "unreachable"
    assert candidate.regime_evidence.status == "query_failed"
    assert candidate.regime_evidence.excluded_rows is None
    assert any("市场状态门槛不可达" in gap for gap in candidate.gaps)
    assert any("市场状态查询失败" in gap for gap in candidate.gaps)


async def test_unverified_source_is_not_assumed_to_be_hrs(config):
    db = FakeDB()
    auditor = ReadinessAuditor(db, config)
    evidence = await auditor._query_regime_coverage("other", AS_OF - timedelta(days=90), AS_OF)
    assert evidence.gate_status == "unknown_source"
    assert not db.sql_log


@pytest.mark.parametrize("invalid", [-1, False, "3", 2.5, None])
def test_invalid_minimum_rejected(config, invalid):
    config["purpose_driven_mvp"]["readiness"]["min_regime_count"] = invalid
    with pytest.raises(ValueError, match="min_regime_count"):
        ReadinessAuditor(FakeDB(), config)
