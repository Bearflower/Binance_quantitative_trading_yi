"""12b(c) 修正：方向影子显式退役登记与历史缺口保留的单元测试。

覆盖：
- summarize(..., retired_at=生效时间)：expected 取严格早于生效时间的最后一个完整 slot；
  连续账本无新增缺口；退役前缺失（中间/尾部）继续计入 missing。
- retired_at=None：行为与原来一致（expected 取当前时间前 10 分钟）。
- render：显式退役显示「采集已停用（退役生效 ...）」且仍显示「最早缺失」。
- direction_shadow_running：running→True、exited/空→False、命令异常→None（异常告警）。
- prepare：显式退役登记时传 --retired-at（不依赖容器状态），退役前缺口仍告警；
  未登记退役且容器未运行时追加「方向影子容器异常停止」，不传 --retired-at。
"""
from datetime import datetime, timedelta, timezone
import json
import subprocess
from unittest.mock import patch

import pytest

from ai_tuner.ops import mtpcs_observation
from ai_tuner.ops.mtpcs_shadow_summary import summarize, START

VARIANTS = ("btc_eth", "btc_eth_aggressive")
HOUR = timedelta(hours=1)
RETIRED_AT = "2026-12-10T00:00:00+00:00"


def _make_records():
    """构造 2 变体 × 5 符号 = 10 条合法 records（与 shadow 账本结构一致）。"""
    return [dict(variant=v, symbol=str(s), candidate={}, arms=[], exits={})
            for v in VARIANTS for s in range(5)]


def _make_rows(last_slot, *, continuous_from=START):
    """从 continuous_from 到 last_slot 逐小时连续生成账本行（保证无历史缺口）。"""
    rows = []
    slot = continuous_from
    state = json.dumps(dict(positions={}))
    while slot <= last_slot:
        rows.append((slot.isoformat(), state, json.dumps(_make_records())))
        slot += HOUR
    return rows


def test_retired_at_truncates_expected_before_effective_time():
    """显式退役时间后不再要求新数据；连续账本在退役前无缺口。"""
    retired_at = datetime(2026, 12, 10, 0, tzinfo=timezone.utc)
    last = (retired_at - HOUR).replace(tzinfo=None)
    rows = _make_rows(START + 5 * HOUR)
    slot = START + 6 * HOUR
    while slot <= last:
        rows.append((slot.isoformat(), json.dumps(dict(positions={})), json.dumps(_make_records())))
        slot += HOUR
    checked_at = datetime(2026, 12, 31, 4, tzinfo=timezone.utc)  # 退役三周后

    stats = summarize(rows, checked_at, retired_at=retired_at)
    assert stats["retired"] is True
    assert stats["retired_at_utc"] == "2026-12-10T00:00:00+00:00"
    assert stats["expected_latest_utc"] == last.isoformat()
    assert stats["missing_count"] == 0
    assert stats["first_missing_utc"] is None


def test_retired_at_exact_hour_excludes_slot_starting_at_retirement():
    """退役生效恰在整点：该整点开始的 slot 不要求采集。"""
    retired_at = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)  # START = 06:00
    rows = _make_rows(START + 5 * HOUR)  # 06..11
    stats = summarize(rows, retired_at + timedelta(days=2), retired_at=retired_at)
    assert stats["expected_latest_utc"] == (START + 5 * HOUR).isoformat()
    assert stats["missing_count"] == 0


def test_retired_at_mid_hour_includes_slot_started_before_retirement():
    """退役生效在 23:10：23:00 开始的 slot 仍属于退役前应采集范围。"""
    retired_at = "2026-11-23T12:10:00+00:00"
    rows = _make_rows(START + 5 * HOUR)  # 06..11，无 12:00
    stats = summarize(rows, datetime(2026, 12, 31, 4, tzinfo=timezone.utc),
                      retired_at=retired_at)
    assert stats["expected_latest_utc"] == (START + 6 * HOUR).isoformat()
    assert stats["missing_count"] == 1
    assert stats["first_missing_utc"] == (START + 6 * HOUR).isoformat()


def test_retired_keeps_pre_retirement_gap_visible():
    """复审反例：退役前 5 小时账本删除中间 1 小时，仍必须报 internal missing。"""
    last = START + 4 * HOUR
    rows = _make_rows(last)
    del rows[2]  # 删除中间 1 小时
    retired_at = (last + HOUR).replace(tzinfo=timezone.utc)

    stats = summarize(rows, last + 5 * HOUR, retired_at=retired_at)
    assert stats["missing_count"] == 1
    assert stats["first_missing_utc"] == (START + 2 * HOUR).isoformat()
    assert stats["retired"] is True

    entries = {k: None for k in VARIANTS}
    text = mtpcs_observation.render(entries, stats, [])
    assert "方向影子研究采集已停用" in text
    assert "最早缺失" in text


def test_retired_keeps_tail_gap_before_retirement_visible():
    """退役前账本尾部缺失（最后应有 slot 未写入）仍必须报告。"""
    retired_at = (START + 4 * HOUR).replace(tzinfo=timezone.utc)
    rows = _make_rows(START + 2 * HOUR)  # 应在 START+3h 前还有数据，但缺
    stats = summarize(rows, retired_at + timedelta(days=1), retired_at=retired_at)
    # expected = START+3h；缺失 START+3h 这一根
    assert stats["expected_latest_utc"] == (START + 3 * HOUR).isoformat()
    assert stats["missing_count"] == 1
    assert stats["first_missing_utc"] == (START + 3 * HOUR).isoformat()


def test_active_keeps_original_missing_behavior():
    """未退役（retired_at=None）：expected 仍取当前时间前 10 分钟，远晚于账本报缺口。"""
    last = START + 5 * HOUR
    rows = _make_rows(last)
    checked_at = last + timedelta(days=3)

    stats = summarize(rows, checked_at)
    assert stats["retired"] is False
    assert stats["retired_at_utc"] is None
    assert stats["missing_count"] > 0


def test_retired_at_empty_ledger_still_reports_pre_retirement_gaps():
    """账本为空但已到退役时间：退役前全部 slot 仍按缺口报告，不是静默通过。"""
    retired_at = START + 2 * HOUR
    stats = summarize([], retired_at + timedelta(days=1), retired_at=retired_at)
    assert stats["retired"] is True
    assert stats["missing_count"] == 2  # START, START+1h


@pytest.mark.parametrize("stdout,expected", [
    ("running\n", True),
    ("exited\n", False),
    ("", False),  # 容器不存在
])
def test_direction_shadow_running_states(stdout, expected):
    with patch.object(mtpcs_observation.subprocess, "run") as run:
        run.return_value = subprocess.CompletedProcess(
            ["docker", "ps"], 0, stdout=stdout, stderr="")
        assert mtpcs_observation.direction_shadow_running() is expected


def test_direction_shadow_running_unknown_on_error():
    with patch.object(mtpcs_observation.subprocess, "run", side_effect=OSError("no docker")):
        assert mtpcs_observation.direction_shadow_running() is None


def _fake_read(shadow_payload, seen):
    def fake(command, **kwargs):
        if command[0] == "docker":
            return "classic"
        seen.append(command)
        return shadow_payload
    return fake


def test_prepare_explicit_retirement_passes_retired_at_and_keeps_gap_alarm(tmp_path, monkeypatch):
    """显式退役：传 --retired-at；退役前缺口仍追加告警；不依赖容器状态。"""
    retired_at = mtpcs_observation.RETIRED_COMPONENTS[mtpcs_observation.DIRECTION_SHADOW][
        "retired_at_utc"]
    # 用真实的 2026-12-10 退役时间构造退役前最后 4 小时账本并删除其中 1 小时。
    retired_dt = datetime.fromisoformat(retired_at)
    rows = []
    state = json.dumps(dict(positions={}))
    slot = retired_dt.replace(tzinfo=None) - 4 * HOUR
    while slot < retired_dt.replace(tzinfo=None):
        rows.append((slot.isoformat(), state, json.dumps(_make_records())))
        slot += HOUR
    del rows[1]
    retired_shadow = summarize(rows, datetime(2026, 12, 31, 4, tzinfo=timezone.utc),
                               retired_at=retired_at)
    assert retired_shadow["missing_count"] >= 1

    seen = []
    monkeypatch.setattr(mtpcs_observation, "read_json", _fake_read(retired_shadow, seen))
    monkeypatch.setattr(mtpcs_observation, "direction_shadow_running",
                        lambda: pytest.fail("显式退役不应再探测容器状态"))
    text, errors = mtpcs_observation.prepare(tmp_path, tmp_path / "shadow", persist=False)
    assert any("--retired-at" in c for c in seen)
    assert any("方向影子研究数据有缺口" in e for e in errors)
    assert "方向影子研究采集已停用" in text
    assert "最早缺失" in text


def test_prepare_unretired_not_running_alarms_abnormal_stop(tmp_path, monkeypatch):
    """未登记退役且容器未运行：异常停止告警（不当作退役、不传 --retired-at）。"""
    monkeypatch.setattr(mtpcs_observation, "RETIRED_COMPONENTS", {})
    monkeypatch.setattr(mtpcs_observation, "direction_shadow_running", lambda: False)
    last = START + 2 * HOUR
    rows = _make_rows(last)
    active_shadow = summarize(rows, last + timedelta(days=2))
    seen = []
    monkeypatch.setattr(mtpcs_observation, "read_json", _fake_read(active_shadow, seen))

    text, errors = mtpcs_observation.prepare(tmp_path, tmp_path / "shadow", persist=False)
    assert not any("--retired-at" in c for c in seen)
    assert any("方向影子容器异常停止" in e for e in errors)
    assert "方向影子研究采集已停用" not in text


def test_prepare_unretired_running_no_retired_flag(tmp_path, monkeypatch):
    """未登记退役且容器运行中：行为与原来一致，不传 --retired-at。"""
    monkeypatch.setattr(mtpcs_observation, "RETIRED_COMPONENTS", {})
    monkeypatch.setattr(mtpcs_observation, "direction_shadow_running", lambda: True)
    last = START + 2 * HOUR
    rows = _make_rows(last)
    active_shadow = summarize(rows, last + timedelta(days=2))
    seen = []
    monkeypatch.setattr(mtpcs_observation, "read_json", _fake_read(active_shadow, seen))

    mtpcs_observation.prepare(tmp_path, tmp_path / "shadow", persist=False)
    assert not any("--retired-at" in c for c in seen)
