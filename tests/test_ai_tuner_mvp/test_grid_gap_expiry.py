"""队列历史障碍的预计移出时间必须覆盖全部现有证据。"""
import copy
import sqlite3

import pytest

from ai_tuner.ops.grid_shadow_check import queue_diagnostics


WINDOW_MS = 72 * 3600000


@pytest.fixture
def conn():
    # 只建立非正常退出诊断所需的最小表，不读取外部数据库。
    database = sqlite3.connect(":memory:")
    database.execute(
        "CREATE TABLE queue_audit_checkpoint (instance_id TEXT, observed_at_ms INTEGER)"
    )
    yield database
    database.close()


def test_single_new_gap_sets_expiry_without_changing_evidence(conn):
    queue = {
        "gaps": [{"from_ms": 10000, "to_ms": 15832}],
        "coverage_complete": False,
        "queue_window_eligible": False,
    }
    original = copy.deepcopy(queue)

    result = queue_diagnostics(conn, queue, end_ms=20000)

    assert result == {
        "reasons": ["历史审计记录间断1处"],
        "history_expires_ms": 15832 + WINDOW_MS + 1,
    }
    assert queue == original


def test_multiple_gaps_use_latest_actual_end(conn):
    queue = {"gaps": [
        {"from_ms": 20000, "to_ms": 26000},
        {"from_ms": 10000, "to_ms": 16000},
    ]}

    result = queue_diagnostics(conn, queue, end_ms=30000)

    assert result["history_expires_ms"] == 26000 + WINDOW_MS + 1
    assert result["reasons"] == ["历史审计记录间断2处"]


def test_failed_checkpoint_after_gap_delays_expiry(conn):
    queue = {
        "gaps": [{"from_ms": 10000, "to_ms": 16000}],
        "failed_checkpoints_ms": [28000, 22000],
    }

    result = queue_diagnostics(conn, queue, end_ms=30000)

    assert result["history_expires_ms"] == 28000 + WINDOW_MS + 1
    assert result["reasons"] == ["历史审计记录间断1处", "历史审计失败2次"]


@pytest.mark.parametrize("eligible", [False, True])
def test_no_timed_obstacles_has_no_expiry(conn, eligible):
    result = queue_diagnostics(conn, {
        "gaps": [], "failed_checkpoints_ms": [], "unclean_instances": [],
        "episodes": [], "queue_window_eligible": eligible,
    }, end_ms=30000)

    assert result["history_expires_ms"] is None
    assert result["reasons"] == ([] if eligible else ["历史队列覆盖证据不足"])


@pytest.mark.parametrize("last_checkpoint,recovery_until,gap_end,failed_at", [
    (29000, 27000, 16000, 22000),
    (24000, 29000, 16000, 22000),
    (12000, 14000, 28000, 22000),
    (12000, 14000, 16000, 28000),
])
def test_all_obstacle_types_join_maximum(conn, last_checkpoint, recovery_until, gap_end, failed_at):
    conn.executemany("INSERT INTO queue_audit_checkpoint VALUES (?, ?)", [
        ("old", last_checkpoint), ("old", 40000), ("other", 30000),
    ])
    queue = {
        "unclean_instances": [{"instance_id": "old", "started_at_ms": 1000}],
        "gaps": [{"from_ms": 10000, "to_ms": gap_end}],
        "failed_checkpoints_ms": [failed_at],
        "episodes": [{"recovery_until_ms": recovery_until}],
        "overflow_count": 3,
    }
    original = copy.deepcopy(queue)

    result = queue_diagnostics(conn, queue, end_ms=30000)

    assert result["history_expires_ms"] == max(
        last_checkpoint, recovery_until, gap_end, failed_at
    ) + WINDOW_MS + 1
    assert result["reasons"] == [
        "历史进程非正常退出1次", "历史审计记录间断1处", "历史审计失败1次", "历史队列逐出3笔",
    ]
    assert queue == original
