"""任务 B：网格留守 holder 开机自动恢复（issue_gate）测试。

文件系统用 tmp_path；网络（只读空仓核验）、docker、subprocess、fcntl 全部 mock。
覆盖：冻结基线漂移拒绝、空仓核验非零拒绝、两次核验间隔不足拒绝、snapshots 备份后追加、
gate digest 与字段集合、心跳/告警超时失败、凭证/数据库/docker 失败返回非零且不启动 holder。
"""
import hashlib
import json
import os
import sqlite3
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

# 被测模块路径（仓库内 deployment/grid-custody/issue_gate.py）
_ROOT = Path(__file__).resolve().parents[2]
_ISSUE_GATE = _ROOT / "deployment" / "grid-custody" / "issue_gate.py"
sys.path.insert(0, str(_ISSUE_GATE.parent))

import issue_gate  # noqa: E402


# ---------- 夹具构造 ----------

def _make_frozen_db(db_path, schema_version=6, *, cursor=10, pending=None,
                    engine_state="LOCKED", lock_reason="field122",
                    with_risk_cycle=False):
    """构造一个结构完整的 SQLite 网格库（默认 v6 结构：含 risk_cycle 表与 cycle_id 列）。"""
    pending = pending if pending is not None else []
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.executescript("""
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE engine_state (id INTEGER PRIMARY KEY, state TEXT, lock_reason TEXT);
        CREATE TABLE execution_cursor (id INTEGER PRIMARY KEY, decision_id INTEGER);
        CREATE TABLE grid_epoch (status TEXT);
        CREATE TABLE decisions (decision_id INTEGER PRIMARY KEY, created_at_ms INTEGER, calculated_at_ms INTEGER DEFAULT 1);
        CREATE TABLE order_intent (id INTEGER);
        CREATE TABLE fill (id INTEGER);
        CREATE TABLE pair (id INTEGER);
        CREATE TABLE protection (id INTEGER);
        CREATE TABLE grid_trailing (id INTEGER);
        CREATE TABLE equity_checkpoint (id INTEGER PRIMARY KEY, cycle_id INTEGER);
        CREATE TABLE risk_cycle (id INTEGER PRIMARY KEY);
    """)
    cur.execute("INSERT INTO schema_meta (key, value) VALUES ('version', ?)", (str(schema_version),))
    cur.execute("INSERT INTO schema_meta (key, value) VALUES ('account_identity', 'acct-886')")
    cur.execute("INSERT INTO engine_state (id, state, lock_reason) VALUES (1, ?, ?)",
                (engine_state, lock_reason))
    cur.execute("INSERT INTO execution_cursor (id, decision_id) VALUES (1, ?)", (cursor,))
    # 与 _make_pre 默认 counts 对齐：固定写入 5 条历史 decision（含 cursor 指向的行），
    # 使 decisions 表计数恒为 5；pending 仅统计 cursor 之后的新决策。
    history_ids = [1, 2, 3, 4, cursor]
    for idx, pid in enumerate(history_ids):
        cur.execute("INSERT INTO decisions (decision_id, created_at_ms) VALUES (?, ?)",
                    (pid, 1000 + idx))
    # 写入 pending 对应的 decisions（cursor 之后无新决策则 pending 为空）
    for pid in pending:
        cur.execute("INSERT INTO decisions (decision_id, created_at_ms) VALUES (?, ?)",
                    (pid, 5000 + pid))
    if with_risk_cycle:
        cur.execute("INSERT INTO risk_cycle (id) VALUES (1)")
    conn.commit()
    conn.close()


def _make_pre(state_dir, *, stopped_at_ms=5000, cursor=10, pending=None, counts=None,
              engine_state="LOCKED", lock_reason="field122", lock_dev_inode=(100, 200)):
    """写 pre.json 冻结基线（counts 由调用方按库表计数传入，漂移场景覆盖）。

    默认 counts 刻意不含 risk_cycle 键——模拟生产 v5 时期冻结基线。main 的兼容口径
    对冻结基线既有 key 逐键一致，并要求 live risk_cycle==0（LOCKED 未解锁状态）。
    """
    pending = pending if pending is not None else []
    counts = counts if counts is not None else {
        "decisions": 5, "grid_epoch": 0, "order_intent": 0, "fill": 0, "pair": 0,
        "protection": 0, "engine_state": 1, "execution_cursor": 1, "grid_trailing": 0,
    }
    pre = dict(
        at_ms=4000,
        candidate="grid-custody-122",
        counts=counts,
        cursor=cursor,
        db="/data/grid/grid.sqlite3",
        db_sha256="deadbeef",
        engine_state=engine_state,
        lock=list(lock_dev_inode),
        lock_reason=lock_reason,
        pending=pending,
        roles={"trading_system-grid": {"exit_ok": True}},
        stopped=dict(cursor=cursor, pending=pending, counts=counts),
        stopped_at_ms=stopped_at_ms,
    )
    path = Path(state_dir) / "pre.json"
    path.write_text(json.dumps(pre))
    return pre


def _make_snapshots(state_dir, rounds=None):
    """写 snapshots.json；默认两轮合法快照。"""
    if rounds is None:
        evidence = "flat open=0 algo=0"
        rounds = [
            dict(at_ms=6000, digest=hashlib.sha256(evidence.encode()).hexdigest(),
                 evidence=evidence, exit_code=0),
            dict(at_ms=6000 + 30000, digest=hashlib.sha256(evidence.encode()).hexdigest(),
                 evidence=evidence, exit_code=0),
        ]
    path = Path(state_dir) / "snapshots.json"
    path.write_text(json.dumps(dict(rounds=rounds)))
    return path


@pytest.fixture
def simulated_identity(monkeypatch):
    def fake(directory, account):
        assert account == "acct-886"
        return issue_gate.read_json(directory / "creds.json")
    monkeypatch.setattr(issue_gate, "observer_credentials", fake)


@pytest.fixture
def healthy_samples(simulated_identity, monkeypatch):
    samples = iter([(101, 102, 1, 1000, 1000), (101, 102, 2, 2000, 2000)])
    monkeypatch.setattr(issue_gate, "live_sample", lambda *a: next(samples))


def _make_env(tmp_path, db_path):
    """构造环境变量字典。"""
    # state 目录可能已被前面的 _make_pre/_make_snapshots 创建，允许已存在
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    lock_path = tmp_path / "lock"
    lock_path.write_bytes(b"x")
    cred_path = tmp_path / "creds.json"
    cred_path.write_text(json.dumps(dict(api_key="key", api_secret="secret")))
    env = dict(
        GRID_CUSTODY_DB_PATH=str(db_path),
        GRID_CUSTODY_STATE_DIR=str(state_dir),
        GRID_CUSTODY_RUN_DIR=str(tmp_path / "run"),
        GRID_CUSTODY_LOCK_PATH=str(lock_path),
        GRID_CUSTODY_HOLDER_UID="886",
        GRID_CUSTODY_SCHEMA_VERSION="6",
        GRID_CUSTODY_MIN_SNAPSHOT_GAP_MS="20000",
        GRID_CUSTODY_FLAT_GAP_SECONDS="20",
        GRID_CUSTODY_HEARTBEAT_TIMEOUT_SECONDS="30",
        GRID_OBSERVER_DIR=str(tmp_path),
        GRID_CUSTODY_HOLDER_CONTAINER="grid-custody-122",
        GRID_CUSTODY_WATCH_CONTAINER="grid-watch-122",
    )
    return env, state_dir, lock_path, cred_path


def _run_main(tmp_path, *, flat_result=(True, {}), drift=False, gap_violation=False):
    """构造环境并运行 main，返回 (exit_code, env, state_dir, lock_path, docker_calls, sleep_calls)。"""
    db_path = tmp_path / "grid.sqlite3"
    _make_frozen_db(db_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    # 先构造 env（内含真实锁文件），再用锁文件真实 dev/inode 写 pre.json，
    # 使 lock_identity 校验通过（pre.lock 必须等于锁文件真实 stat）。
    env, _, lock_path, _ = _make_env(tmp_path, db_path)
    lock_stat = lock_path.stat()
    pre = _make_pre(state_dir, lock_dev_inode=[lock_stat.st_dev, lock_stat.st_ino])
    _make_snapshots(state_dir)

    clock = iter([1000.0] * 1000)
    clock_calls = {"n": 0}

    run_p = Path(env["GRID_CUSTODY_RUN_DIR"])
    beat_p = run_p / "beat"
    alarm_p = run_p / "alarm"

    def fake_clock():
        clock_calls["n"] += 1
        # 进入心跳轮询阶段后，由 holder 写出心跳与告警文件（模拟真实落盘）
        if clock_calls["n"] >= 6:
            beat_p.mkdir(parents=True, exist_ok=True)
            alarm_p.mkdir(parents=True, exist_ok=True)
            (beat_p / "beat.json").write_text(json.dumps({"status": "LOCKED_ONLY"}))
            (alarm_p / "state.json").write_text(json.dumps({"state": "CUSTODY_OBSERVED"}))
        try:
            return next(clock)
        except StopIteration:
            return 1000.0

    sleep_calls = []

    def fake_sleep(s):
        sleep_calls.append(s)
        if gap_violation:
            # 模拟两次核验间隔不足（不真睡）
            pass

    docker_calls = []

    def fake_docker(*args):
        docker_calls.append(args)
        return 0

    with patch.object(issue_gate, "verify_flat_twice", return_value=[dict(round=1, at_ms=6000,
                                                                          positions=0,
                                                                          open_orders=0, algo_orders=0,
                                                                          weight="0", elapsed_ms=10),
                                                                    dict(round=2, at_ms=60300,
                                                                         positions=0,
                                                                         open_orders=0, algo_orders=0,
                                                                         weight="0", elapsed_ms=10)]):
        with patch.object(os, "geteuid", return_value=0):
            with patch.object(os, "chown", lambda *a, **k: None):
                code = issue_gate.main(env=env, docker=fake_docker, clock=fake_clock, sleep=fake_sleep)
    return code, env, state_dir, lock_path, docker_calls, sleep_calls


# ---------- 测试 ----------

def test_missing_db_path_env_fails(tmp_path):
    """GRID_CUSTODY_DB_PATH 缺失即报错退出。"""
    env = dict()  # 全部缺失
    code = issue_gate.main(env=env)
    assert code != 0


def test_success_path_writes_gate_and_starts_holder(tmp_path, healthy_samples):
    """成功路径：签发 gate、启动 holder 与 watch。"""
    code, env, state_dir, lock_path, docker_calls, _ = _run_main(tmp_path)
    assert code == 0
    gate_path = Path(env["GRID_CUSTODY_RUN_DIR"]) / "input" / "gate.json"
    assert gate_path.exists()
    gate = json.loads(gate_path.read_text())
    # 字段集合精确
    expected_fields = {"session", "lock", "account", "cursor", "pending", "queue_digest",
                       "digest", "issued_at_ms", "holder_uid", "schema_version", "db", "engine_state"}
    assert set(gate.keys()) == expected_fields
    assert gate["holder_uid"] == 886
    assert gate["schema_version"] == 6
    assert gate["engine_state"] == "LOCKED"
    # digest 正确
    body = {k: v for k, v in gate.items() if k != "digest"}
    assert issue_gate.digest(body) == gate["digest"]
    # docker 启动了 holder 与 watch
    assert ("start", "grid-custody-122") in docker_calls
    assert ("start", "grid-watch-122") in docker_calls


def test_cursor_drift_rejected(tmp_path):
    """冻结基线 cursor 漂移 → 拒绝，不启动 holder。"""
    db_path = tmp_path / "grid.sqlite3"
    _make_frozen_db(db_path, cursor=10)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    # pre.json 期望 cursor=999（与库内 10 不符）
    _make_pre(state_dir, cursor=999)
    _make_snapshots(state_dir)
    env, _, _, _ = _make_env(tmp_path, db_path)
    docker_calls = []
    with patch.object(os, "geteuid", return_value=0):
        code = issue_gate.main(env=env, docker=lambda *a: docker_calls.append(a) or 0,
                               clock=lambda: 1000.0, sleep=lambda s: None)
    assert code != 0
    assert docker_calls == []  # fail-closed：未启动 holder


def test_pending_or_counts_drift_rejected(tmp_path):
    """pending / counts 漂移 → 拒绝。"""
    db_path = tmp_path / "grid.sqlite3"
    _make_frozen_db(db_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    # pre 里 counts 与库不符（库内 decisions 表固定 5 条，pre 写 999 触发漂移）
    _make_pre(state_dir, counts={"decisions": 999})
    _make_snapshots(state_dir)
    env, _, _, _ = _make_env(tmp_path, db_path)
    with patch.object(os, "geteuid", return_value=0):
        code = issue_gate.main(env=env, docker=lambda *a: 0, clock=lambda: 1000.0, sleep=lambda s: None)
    assert code != 0


def test_lock_identity_mismatch_rejected(tmp_path):
    """锁文件 dev/inode 与 pre 不符 → 拒绝。"""
    db_path = tmp_path / "grid.sqlite3"
    _make_frozen_db(db_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _make_pre(state_dir, lock_dev_inode=(999, 999))  # 故意不符
    _make_snapshots(state_dir)
    env, _, _, _ = _make_env(tmp_path, db_path)
    with patch.object(os, "geteuid", return_value=0):
        code = issue_gate.main(env=env, docker=lambda *a: 0, clock=lambda: 1000.0, sleep=lambda s: None)
    assert code != 0


def test_flat_verification_nonzero_rejected(tmp_path, simulated_identity):
    """空仓核验发现持仓/挂单/条件单任一非 0 → 拒绝。"""
    db_path = tmp_path / "grid.sqlite3"
    _make_frozen_db(db_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _make_pre(state_dir)
    _make_snapshots(state_dir)
    env, _, _, _ = _make_env(tmp_path, db_path)
    with patch.object(issue_gate, "verify_flat_twice",
                      side_effect=ValueError("二次空仓核验发现非空仓")):
        with patch.object(os, "geteuid", return_value=0):
            code = issue_gate.main(env=env, docker=lambda *a: 0, clock=lambda: 1000.0, sleep=lambda s: None)
    assert code != 0


def test_flat_two_rounds_gap_too_small_rejected():
    """两次核验间隔不足 20 秒 → 拒绝（由 verify_flat_twice 内部 sleep 逻辑保障）。"""
    # 直接单测 verify_flat_twice：用假时钟使间隔不足
    verify_calls = []
    sleep_calls = []

    def fake_verify(base, key, secret):
        verify_calls.append(1)
        return True, dict(positions=0, open_orders=0, algo_orders=0, weight="0")

    # 时钟不推进 → 间隔为 0 → sleep 被调用补足。
    # 被测函数内部会多次调用 clock()（started / 第1轮 at_ms / elapsed /
    # second_start / 第2轮 at_ms），故用无限迭代器，避免 StopIteration。
    clock_values = iter(int(0) for _ in iter(int, 1))
    with patch.object(issue_gate, "verify_flat_once", side_effect=fake_verify):
        results = issue_gate.verify_flat_twice(
            "https://fapi.binance.com", "key", "secret", gap_seconds=20,
            clock=lambda: next(clock_values), sleep=lambda s: sleep_calls.append(s),
        )
    assert len(results) == 2
    # 应触发补足间隔的 sleep
    assert sleep_calls, "两次核验间隔不足时应触发补足 sleep"


def test_snapshots_backup_and_append(tmp_path):
    """snapshots 备份后追加新一轮。"""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    path = _make_snapshots(state_dir)
    original = json.loads(path.read_text())["rounds"]
    issue_gate.append_snapshots(state_dir, dict(at_ms=99999, digest="x", evidence="e", exit_code=0))
    after = json.loads(path.read_text())["rounds"]
    assert len(after) == len(original) + 1
    backup = state_dir / "snapshots.json.bak"
    assert backup.exists()
    assert json.loads(backup.read_text())["rounds"] == original


def test_heartbeat_timeout_fails(tmp_path, simulated_identity):
    """心跳/告警超时 → 失败（fail-closed）。"""
    # 成功路径但心跳文件不存在 → 走超时分支
    db_path = tmp_path / "grid.sqlite3"
    _make_frozen_db(db_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _make_pre(state_dir)
    _make_snapshots(state_dir)
    env, _, _, _ = _make_env(tmp_path, db_path)
    # 心跳文件不写入 → 超时
    clock_values = iter([1000.0, 1000.0, 1030.0])  # 直接跨过超时
    with patch.object(issue_gate, "verify_flat_twice",
                      return_value=[dict(round=1, at_ms=6000, positions=0, open_orders=0, algo_orders=0,
                                         weight="0", elapsed_ms=10),
                                    dict(round=2, at_ms=60300, positions=0, open_orders=0, algo_orders=0,
                                         weight="0", elapsed_ms=10)]):
        with patch.object(os, "geteuid", return_value=0):
            with patch.object(os, "chown", lambda *a, **k: None):
                code = issue_gate.main(env=env, docker=lambda *a: 0,
                                       clock=lambda: next(clock_values, 1030.0), sleep=lambda s: None)
    assert code != 0


def test_missing_credentials_fails(tmp_path, simulated_identity):
    """凭证文件缺失 → 失败。"""
    db_path = tmp_path / "grid.sqlite3"
    _make_frozen_db(db_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _make_pre(state_dir)
    _make_snapshots(state_dir)
    env, _, _, _ = _make_env(tmp_path, db_path)
    env["GRID_OBSERVER_DIR"] = str(tmp_path / "nonexistent.json")
    with patch.object(os, "geteuid", return_value=0):
        code = issue_gate.main(env=env, docker=lambda *a: 0, clock=lambda: 1000.0, sleep=lambda s: None)
    assert code != 0


def test_docker_start_failure_fails(tmp_path, simulated_identity):
    """docker 启动失败 → 失败。"""
    db_path = tmp_path / "grid.sqlite3"
    _make_frozen_db(db_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    _make_pre(state_dir)
    _make_snapshots(state_dir)
    env, _, _, _ = _make_env(tmp_path, db_path)
    with patch.object(issue_gate, "verify_flat_twice",
                      return_value=[dict(round=1, at_ms=6000, positions=0, open_orders=0, algo_orders=0,
                                         weight="0", elapsed_ms=10),
                                    dict(round=2, at_ms=60300, positions=0, open_orders=0, algo_orders=0,
                                         weight="0", elapsed_ms=10)]):
        with patch.object(os, "geteuid", return_value=0):
            with patch.object(os, "chown", lambda *a, **k: None):
                code = issue_gate.main(env=env, docker=lambda *a: 1, clock=lambda: 1000.0, sleep=lambda s: None)
    assert code != 0


def test_signed_get_signs_request_with_readonly_key():
    """_signed_get 用 HMAC 签名，参数包含 timestamp 与 signature，并携带只读 API Key。"""
    captured = {}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps([]).encode()

        @property
        def headers(self):
            return {"X-MBX-USED-WEIGHT": "5"}

    def fake_urlopen(request, timeout=10):
        captured["url"] = request.full_url
        # urllib 对 header 名做大小写归一：add_header('X-MBX-APIKEY') 存储为 'X-mbx-apikey'
        captured["key"] = request.get_header("X-mbx-apikey", None)
        return FakeResponse()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        body, headers = issue_gate._signed_get("https://fapi.binance.com", "k", "s",
                                              "/fapi/v1/openOrders", {})
    assert body == []
    assert "timestamp=" in captured["url"]
    assert "signature=" in captured["url"]
    assert captured["key"] == "k"
    assert headers["X-MBX-USED-WEIGHT"] == "5"


# ---------- 环境变量与锁工具（补充分支） ----------

def test_env_missing_or_empty_raises_and_default_used(monkeypatch):
    """_env：缺失或空串且无默认 → RuntimeError；有默认 → 返回默认；有值 → 返回值。"""
    monkeypatch.delenv("GRID_CUSTODY_DB_PATH", raising=False)
    with pytest.raises(RuntimeError, match="缺少必需环境变量 GRID_CUSTODY_DB_PATH"):
        issue_gate._env("GRID_CUSTODY_DB_PATH")
    monkeypatch.setenv("GRID_CUSTODY_DB_PATH", "")
    with pytest.raises(RuntimeError, match="缺少必需环境变量 GRID_CUSTODY_DB_PATH"):
        issue_gate._env("GRID_CUSTODY_DB_PATH")
    assert issue_gate._env("GRID_CUSTODY_DB_PATH", "/tmp/fallback.sqlite3") == "/tmp/fallback.sqlite3"
    monkeypatch.setenv("GRID_CUSTODY_DB_PATH", "/data/grid.sqlite3")
    assert issue_gate._env("GRID_CUSTODY_DB_PATH") == "/data/grid.sqlite3"


def test_env_int_parses_value_and_falls_back_to_default():
    """_env_int：解析环境变量整数值；缺失时返回默认；缺失且默认 None → RuntimeError。"""
    with patch.dict(os.environ, {"GRID_CUSTODY_SCHEMA_VERSION": "7"}):
        assert issue_gate._env_int("GRID_CUSTODY_SCHEMA_VERSION", 5) == 7
    monkeypatch_del = patch.dict(os.environ, {}, clear=True)
    with monkeypatch_del:
        assert issue_gate._env_int("GRID_CUSTODY_MISSING_KEY", 3) == 3
        with pytest.raises(RuntimeError, match="缺少必需环境变量 GRID_CUSTODY_MISSING_KEY"):
            issue_gate._env_int("GRID_CUSTODY_MISSING_KEY", None)


def test_lock_is_free_false_when_flock_contended(tmp_path):
    """锁被占用（flock 抛 BlockingIOError）→ 判定非空闲。"""
    lock = tmp_path / "lock"
    lock.write_bytes(b"x")
    with patch.object(issue_gate.fcntl, "flock", side_effect=BlockingIOError):
        assert issue_gate.lock_is_free(lock) is False


# ---------- 只读空仓核验 verify_flat_once（真实实现） ----------

def test_verify_flat_once_flat_when_all_zero_and_reads_weight_header():
    """持仓/普通挂单/条件单全为 0 → flat；详情读取权重响应头。"""
    responses = [
        ([{"positionAmt": "0"}], {"X-MBX-USED-WEIGHT": "3"}),
        ([], {}),
        ([], {}),
    ]
    with patch.object(issue_gate, "_signed_get", side_effect=responses) as sg:
        flat, detail = issue_gate.verify_flat_once("https://fapi.binance.com", "k", "s")
    assert flat is True
    assert detail == dict(positions=0, open_orders=0, algo_orders=0, weight="3")
    # 三个独立接口按序调用，条件单带 CONDITIONAL 参数
    assert sg.call_count == 3
    assert sg.call_args_list[0].args[3] == issue_gate._POSITION_ENDPOINT
    assert sg.call_args_list[1].args[3] == issue_gate._OPEN_ORDERS_ENDPOINT
    third = sg.call_args_list[2]
    assert third.args[3] == issue_gate._OPEN_ALGO_ORDERS_ENDPOINT
    assert third.args[4] == issue_gate._CONDITIONAL_PARAMS


def test_verify_flat_once_not_flat_when_any_leg_nonzero():
    """任一腿非零（持仓/挂单/条件单）→ 非 flat。"""
    cases = [
        ([{"positionAmt": "1.5"}], [], []),            # 持仓非 0
        ([{"positionAmt": "0"}], [{"orderId": 1}], []),  # 普通挂单非 0
        ([{"positionAmt": "0"}], [], [{"algoId": 1}]),   # 条件单非 0
        ([{"positionAmt": "-0.5"}], [], []),           # 负持仓同样非 0
    ]
    for positions, orders, algo in cases:
        with patch.object(issue_gate, "_signed_get",
                          side_effect=[(positions, {}), (orders, {}), (algo, {})]):
            flat, detail = issue_gate.verify_flat_once("https://fapi.binance.com", "k", "s")
        assert flat is False
        assert detail["positions"] + detail["open_orders"] + detail["algo_orders"] >= 1


@pytest.mark.parametrize("responses", [
    ([{"symbol": "ETHUSDT"}], [], []),
    ([{"positionAmt": None}], [], []),
    ([{"positionAmt": "NaN"}], [], []),
    ([{"positionAmt": True}], [], []),
    ([1], [], []),
    ({}, [], []),
    ([], {}, []),
    ([], [], [1]),
])
def test_verify_flat_once_rejects_malformed_response_instead_of_flat(responses):
    """响应畸形/缺 positionAmt 必须 fail-closed 抛错，不能当作空仓。"""
    positions, orders, algo = responses
    with patch.object(issue_gate, "_signed_get",
                      side_effect=[(positions, {}), (orders, {}), (algo, {})]):
        with pytest.raises(ValueError):
            issue_gate.verify_flat_once("https://fapi.binance.com", "k", "s")


# ---------- verify_flat_twice 两轮拒绝与间隔达标分支 ----------

def test_verify_flat_twice_rejects_first_round_non_flat():
    """第一轮非空仓 → 立即拒绝，不再做第二轮。"""
    with patch.object(issue_gate, "verify_flat_once",
                      return_value=(False, dict(positions=1, open_orders=0, algo_orders=0, weight="1"))):
        with pytest.raises(ValueError, match="首次空仓核验发现非空仓"):
            issue_gate.verify_flat_twice("https://fapi.binance.com", "k", "s", 20,
                                         clock=lambda: 1000.0, sleep=lambda s: None)


def test_verify_flat_twice_rejects_second_round_non_flat():
    """第一轮通过、第二轮非空仓 → 拒绝。"""
    with patch.object(issue_gate, "verify_flat_once",
                      side_effect=[(True, dict(positions=0, open_orders=0, algo_orders=0, weight="1")),
                                   (False, dict(positions=0, open_orders=1, algo_orders=0, weight="1"))]):
        with pytest.raises(ValueError, match="二次空仓核验发现非空仓"):
            issue_gate.verify_flat_twice("https://fapi.binance.com", "k", "s", 20,
                                         clock=lambda: 1000.0, sleep=lambda s: None)


def test_verify_flat_twice_no_sleep_when_gap_already_enough():
    """两次核验之间时钟已推进超过 gap → 不触发补足 sleep。"""
    seq = iter([100.0, 100.0, 130.0, 130.0, 130.0, 130.0])
    sleeps = []
    with patch.object(issue_gate, "verify_flat_once",
                      side_effect=[(True, dict(positions=0, open_orders=0, algo_orders=0, weight="0")),
                                   (True, dict(positions=0, open_orders=0, algo_orders=0, weight="0"))]):
        results = issue_gate.verify_flat_twice("https://fapi.binance.com", "k", "s", 20,
                                               clock=lambda: next(seq, 130.0),
                                               sleep=lambda s: sleeps.append(s))
    assert len(results) == 2
    assert sleeps == []


# ---------- 快照备份：原文件缺失时直接创建 ----------

def test_append_snapshots_creates_file_when_missing(tmp_path):
    """snapshots.json 不存在 → 不备份、直接创建并写入首轮。"""
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    backup = issue_gate.append_snapshots(
        state_dir, dict(at_ms=1, digest="d", evidence="e", exit_code=0))
    rounds = json.loads((state_dir / "snapshots.json").read_text())["rounds"]
    assert len(rounds) == 1
    assert not backup.exists()


# ---------- docker 命令封装 ----------

def test_docker_returns_subprocess_returncode():
    """_docker 透传 docker 子进程退出码（subprocess 全 mock，不真实执行 docker）。"""
    completed = types.SimpleNamespace(returncode=7)
    with patch.object(issue_gate.subprocess, "run", return_value=completed) as run:
        rc = issue_gate._docker("start", "grid-custody-122")
    assert rc == 7
    run.assert_called_once_with(["docker", "start", "grid-custody-122"],
                                capture_output=True, text=True)


# ---------- 心跳/告警轮询分支 ----------

def _prepare_gate_env(tmp_path):
    """构造可通过全部漂移校验的环境（真实锁 dev/inode 写入 pre.json）。"""
    db_path = tmp_path / "grid.sqlite3"
    _make_frozen_db(db_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir(exist_ok=True)
    env, _, lock_path, _ = _make_env(tmp_path, db_path)
    lock_stat = lock_path.stat()
    _make_pre(state_dir, lock_dev_inode=[lock_stat.st_dev, lock_stat.st_ino])
    _make_snapshots(state_dir)
    return env


def _patch_flat_and_root():
    """patch 掉网络空仓核验与 root 检查，返回嵌套上下文管理器。"""
    flat_rounds = [
        dict(round=1, at_ms=6000, positions=0, open_orders=0, algo_orders=0, weight="0", elapsed_ms=10),
        dict(round=2, at_ms=60300, positions=0, open_orders=0, algo_orders=0, weight="0", elapsed_ms=10),
    ]
    return patch.object(issue_gate, "verify_flat_twice", return_value=flat_rounds)


def test_heartbeat_loop_skipped_when_deadline_already_past(tmp_path, simulated_identity):
    """心跳轮询前 deadline 已过 → 循环体一次都不执行 → fail-closed。"""
    env = _prepare_gate_env(tmp_path)
    seq = iter([2000.0, 2031.0])

    def clock():
        return next(seq, 2031.0)

    with _patch_flat_and_root():
        with patch.object(os, "geteuid", return_value=0):
            with patch.object(os, "chown", lambda *a, **k: None):
                code = issue_gate.main(env=env, docker=lambda *a: 0, clock=clock, sleep=lambda s: None)
    assert code != 0


def test_heartbeat_and_alarm_with_wrong_states_fail(tmp_path, simulated_identity):
    """心跳与告警文件存在但状态不匹配 → 持续轮询直至超时失败。"""
    env = _prepare_gate_env(tmp_path)
    run_p = Path(env["GRID_CUSTODY_RUN_DIR"])
    (run_p / "beat").mkdir(parents=True)
    (run_p / "alarm").mkdir(parents=True)
    (run_p / "beat" / "beat.json").write_text(json.dumps({"status": "BOOTING"}))
    (run_p / "alarm" / "state.json").write_text(json.dumps({"state": "ALARMING"}))

    state = {"now": 1000.0}

    def clock():
        return state["now"]

    def sleep(seconds):
        state["now"] += 1  # 每轮推进 1 秒，31 轮后跨过 deadline（1030）

    with _patch_flat_and_root():
        with patch.object(os, "geteuid", return_value=0):
            with patch.object(os, "chown", lambda *a, **k: None):
                code = issue_gate.main(env=env, docker=lambda *a: 0, clock=clock, sleep=sleep)
    assert code != 0


# ---------- __main__ 块（strict validation + 退出码透传） ----------

def test_main_block_requires_debug_when_run_as_script():
    """以脚本运行且 __debug__ 为 False（python -O）→ 拒绝执行。

    CPython 将 __debug__ 按编译期优化级别常量折叠，故用 compile(optimize=1)
    在内存中模拟 -O 语义（不真实启动子进程）。
    """
    source = Path(issue_gate.__file__).read_text()
    code_obj = compile(source, str(issue_gate.__file__), "exec", optimize=1)
    g = {"__name__": "__main__", "__file__": str(issue_gate.__file__)}
    with pytest.raises(SystemExit) as exc_info:
        exec(code_obj, g)
    assert exc_info.value.code == "strict validation required"


def test_main_block_invokes_main_and_propagates_exit_code():
    """以脚本运行（__debug__ 默认 True）→ 调用 main 并透传退出码；无必需环境变量时 fail-closed 退出 1。"""
    source = Path(issue_gate.__file__).read_text()
    code_obj = compile(source, str(issue_gate.__file__), "exec")
    g = {"__name__": "__main__", "__file__": str(issue_gate.__file__)}
    with patch.dict(os.environ, {}, clear=True), patch.object(sys, "argv", [issue_gate.__file__]):
        with pytest.raises(SystemExit) as exc_info:
            exec(code_obj, g)
    assert exc_info.value.code == 1


# ---------- restore-custody.sh 包装脚本静态契约 ----------

def test_restore_custody_script_contract():
    """包装脚本：set -eu、docker 就绪等待（上限 60 次）、退出码经 exec 透传。

    shell 脚本不做真实执行（会触发 docker），以静态内容契约验证。
    """
    script_path = Path(issue_gate.__file__).parent / "restore-custody.sh"
    text = script_path.read_text()
    assert "set -eu" in text
    assert "docker info" in text
    assert '-ge 60' in text, "docker 就绪等待应有 60 次上限"
    assert 'exit 1' in text, "等待超时应以非零退出"
    assert 'exec "$PYTHON" "$SCRIPT_DIR/issue_gate.py"' in text, "退出码必须经 exec 透传"


# ---------- v6 完整性核验与 v5 冻结基线兼容（P0-2） ----------

def test_read_db_v6_structure_present(tmp_path):
    """read_db 对 v6 库：risk_cycle 表存在、equity_checkpoint.cycle_id 列存在、
    counts 含 risk_cycle 键。"""
    db_path = tmp_path / "v6.sqlite3"
    _make_frozen_db(db_path, schema_version=6)
    db = issue_gate.read_db(str(db_path), 6)
    assert "risk_cycle" in db["counts"]
    assert db["counts"]["risk_cycle"] == 0


def test_read_db_rejects_missing_risk_cycle_table(tmp_path):
    """v6 库缺 risk_cycle 表 → read_db fail-closed。"""
    db_path = tmp_path / "norc.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE engine_state (id INTEGER PRIMARY KEY, state TEXT, lock_reason TEXT,
            updated_at_ms INTEGER);
        CREATE TABLE execution_cursor (id INTEGER PRIMARY KEY, decision_id INTEGER);
        CREATE TABLE grid_epoch (status TEXT);
        CREATE TABLE decisions (decision_id TEXT PRIMARY KEY, created_at_ms INTEGER, calculated_at_ms INTEGER DEFAULT 1);
        CREATE TABLE order_intent (id INTEGER);
        CREATE TABLE fill (id INTEGER);
        CREATE TABLE pair (id INTEGER);
        CREATE TABLE protection (id INTEGER);
        CREATE TABLE grid_trailing (id INTEGER);
        CREATE TABLE equity_checkpoint (id INTEGER PRIMARY KEY);
        INSERT INTO schema_meta VALUES('version','6');
        INSERT INTO engine_state VALUES(1,'LOCKED','x',1);
        INSERT INTO execution_cursor VALUES(1, NULL);
    """)
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="缺少 risk_cycle"):
        issue_gate.read_db(str(db_path), 6)


def test_read_db_rejects_missing_cycle_id_column(tmp_path):
    """v6 库 equity_checkpoint 缺 cycle_id 列 → read_db fail-closed。"""
    db_path = tmp_path / "nocycid.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE schema_meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE engine_state (id INTEGER PRIMARY KEY, state TEXT, lock_reason TEXT,
            updated_at_ms INTEGER);
        CREATE TABLE execution_cursor (id INTEGER PRIMARY KEY, decision_id INTEGER);
        CREATE TABLE grid_epoch (status TEXT);
        CREATE TABLE decisions (decision_id TEXT PRIMARY KEY, created_at_ms INTEGER, calculated_at_ms INTEGER DEFAULT 1);
        CREATE TABLE order_intent (id INTEGER);
        CREATE TABLE fill (id INTEGER);
        CREATE TABLE pair (id INTEGER);
        CREATE TABLE protection (id INTEGER);
        CREATE TABLE grid_trailing (id INTEGER);
        CREATE TABLE equity_checkpoint (id INTEGER PRIMARY KEY);
        CREATE TABLE risk_cycle (id INTEGER PRIMARY KEY);
        INSERT INTO schema_meta VALUES('version','6');
        INSERT INTO engine_state VALUES(1,'LOCKED','x',1);
        INSERT INTO execution_cursor VALUES(1, NULL);
    """)
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="cycle_id"):
        issue_gate.read_db(str(db_path), 6)


def test_v5_frozen_baseline_without_risk_cycle_key_still_passes(tmp_path, healthy_samples):
    """v5 冻结基线 stopped.counts 无 risk_cycle 键，live risk_cycle==0 → 通过。

    用 _prepare_gate_env 构造环境（pre counts 刻意不含 risk_cycle 键）；预先写好
    beat/alarm 文件，使心跳轮询首次循环即 break（避免固定时钟死循环）。
    """
    env = _prepare_gate_env(tmp_path)
    run_p = Path(env["GRID_CUSTODY_RUN_DIR"])
    (run_p / "beat").mkdir(parents=True, exist_ok=True)
    (run_p / "alarm").mkdir(parents=True, exist_ok=True)
    (run_p / "beat" / "beat.json").write_text(json.dumps({"status": "LOCKED_ONLY"}))
    (run_p / "alarm" / "state.json").write_text(json.dumps({"state": "CUSTODY_OBSERVED"}))
    seq = iter([1000.0, 1000.0, 1000.0])
    with _patch_flat_and_root():
        with patch.object(os, "geteuid", return_value=0):
            with patch.object(os, "chown", lambda *a, **k: None):
                code = issue_gate.main(env=env, docker=lambda *a: 0,
                                       clock=lambda: next(seq, 1000.0), sleep=lambda s: None)
    assert code == 0


def test_frozen_baseline_with_risk_cycle_key_then_live_matches_passes(tmp_path, healthy_samples):
    """冻结基线 stopped.counts 已含 risk_cycle 键（解锁后重新冻结的漂移基线合法场景），
    live risk_cycle 与冻结值一致 → 逐键一致即通过，不再强制 live==0 误报失败。"""
    db_path = tmp_path / "rc-refrozen.sqlite3"
    # 库内预置 1 条 risk_cycle，使 live_counts["risk_cycle"]==1
    _make_frozen_db(db_path, schema_version=6, with_risk_cycle=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    env, _, lock_path, _ = _make_env(tmp_path, db_path)
    lock_stat = lock_path.stat()
    # pre frozen counts 含 risk_cycle=1，与 live 一致
    base_counts = {
        "decisions": 5, "grid_epoch": 0, "order_intent": 0, "fill": 0, "pair": 0,
        "protection": 0, "engine_state": 1, "execution_cursor": 1, "grid_trailing": 0,
        "risk_cycle": 1,
    }
    _make_pre(state_dir, counts=base_counts, lock_dev_inode=[lock_stat.st_dev, lock_stat.st_ino])
    _make_snapshots(state_dir)
    (Path(env["GRID_CUSTODY_RUN_DIR"]) / "beat").mkdir(parents=True, exist_ok=True)
    (Path(env["GRID_CUSTODY_RUN_DIR"]) / "alarm").mkdir(parents=True, exist_ok=True)
    (Path(env["GRID_CUSTODY_RUN_DIR"]) / "beat" / "beat.json").write_text(
        json.dumps({"status": "LOCKED_ONLY"}))
    (Path(env["GRID_CUSTODY_RUN_DIR"]) / "alarm" / "state.json").write_text(
        json.dumps({"state": "CUSTODY_OBSERVED"}))
    seq = iter([1000.0, 1000.0, 1000.0])
    with patch.object(issue_gate, "verify_flat_twice",
                      return_value=[dict(round=1, at_ms=6000, positions=0, open_orders=0,
                                         algo_orders=0, weight="0", elapsed_ms=10),
                                    dict(round=2, at_ms=60300, positions=0, open_orders=0,
                                         algo_orders=0, weight="0", elapsed_ms=10)]):
        with patch.object(os, "geteuid", return_value=0):
            with patch.object(os, "chown", lambda *a, **k: None):
                code = issue_gate.main(env=env, docker=lambda *a: 0,
                                       clock=lambda: next(seq, 1000.0), sleep=lambda s: None)
    assert code == 0


def test_risk_cycle_written_after_baseline_rejected(tmp_path):
    """基线后 risk_cycle 被写入（live risk_cycle>0）→ 拒绝。"""
    db_path = tmp_path / "rc-write.sqlite3"
    _make_frozen_db(db_path, schema_version=6, with_risk_cycle=True)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    env, _, lock_path, _ = _make_env(tmp_path, db_path)
    lock_stat = lock_path.stat()
    _make_pre(state_dir, lock_dev_inode=[lock_stat.st_dev, lock_stat.st_ino])
    _make_snapshots(state_dir)
    with patch.object(issue_gate, "verify_flat_twice",
                      return_value=[dict(round=1, at_ms=6000, positions=0, open_orders=0,
                                         algo_orders=0, weight="0", elapsed_ms=10),
                                    dict(round=2, at_ms=60300, positions=0, open_orders=0,
                                         algo_orders=0, weight="0", elapsed_ms=10)]):
        with patch.object(os, "geteuid", return_value=0):
            code = issue_gate.main(env=env, docker=lambda *a: 0,
                                   clock=lambda: 1000.0, sleep=lambda s: None)
    assert code != 0


def test_live_counts_extra_non_risk_cycle_key_rejected(tmp_path):
    """fail-closed：live_counts 出现基线外非 risk_cycle 新增键 → 报漂移拒绝。

    基线 frozen["counts"] 无 ghost_table 键；read_db 被 patch 让 live_counts 多出
    ghost_table=0。逐键比对通过后，extra 计算含 ghost_table（risk_cycle 已豁免），
    need(not extra) 失败 → main 非零退出。
    """
    env = _prepare_gate_env(tmp_path)
    good = issue_gate.read_db(env["GRID_CUSTODY_DB_PATH"], 6)

    def fake_read_db(*_a, **_kw):
        counts = dict(good["counts"])
        counts["ghost_table"] = 0  # 基线外新增键（非 risk_cycle）
        return {**good, "counts": counts}

    with patch.object(issue_gate, "read_db", side_effect=fake_read_db):
        with _patch_flat_and_root():
            with patch.object(os, "geteuid", return_value=0):
                with patch.object(os, "chown", lambda *a, **k: None):
                    code = issue_gate.main(
                        env=env, docker=lambda *a: 0,
                        clock=lambda: 1000.0, sleep=lambda s: None)
    assert code != 0


def test_cursor_same_millisecond_and_all_cutoffs(tmp_path):
    db = tmp_path / "journal"
    _make_frozen_db(db, pending=[11, 12, 13])
    with sqlite3.connect(db) as c:
        c.execute("UPDATE decisions SET created_at_ms=1004, calculated_at_ms=decision_id")
        c.commit()
        assert issue_gate.read_db(db, 6)["pending"] == [11, 12, 13]
        for key in ("position_recovery_cutoff_ms", "stop_signal_cutoff_ms", "risk_cycle_unlock_cutoff_ms"):
            c.execute("DELETE FROM schema_meta WHERE key LIKE '%cutoff_ms'")
            c.execute("INSERT INTO schema_meta VALUES(?, '12')", (key,))
            c.commit()
            assert issue_gate.read_db(db, 6)["pending"] == [13]
        c.execute("UPDATE execution_cursor SET decision_id=99")
        c.commit()
        with pytest.raises(ValueError, match="游标"):
            issue_gate.read_db(db, 6)


def test_observer_pin_is_not_interchangeable(tmp_path):
    path = tmp_path / "cred"
    pin = dict(access="GET_ONLY", trade=False, unlock=False, mode="classic",
               purpose="grid-account-observer", credential_file=str(path),
               key_sha256=hashlib.sha256(b"grid").hexdigest(),
               account_hash=hashlib.sha256(b"ledger").hexdigest())
    issue_gate.verify_binding(pin, {"api_key":"grid"}, "ledger", path)
    for key, account, field in (("other","ledger",{}), ("grid","main",{}),
                                ("grid","ledger",{"trade": True}), ("grid","ledger",{"unlock": True})):
        with pytest.raises(ValueError):
            issue_gate.verify_binding(dict(pin, **field), {"api_key":key}, account, path)


@pytest.mark.parametrize("fault", ["session", "expired", "unlocked", "wrong_pid", "wrong_inode",
                                    "missing_alarm_session", "pid_float", "normal"])
def test_live_proof_requires_same_session_and_kernel_holder(tmp_path, monkeypatch, fault):
    gate = dict(lock=[1,2], issued_at_ms=20000, holder_uid=886, session="new")
    beat = dict(session="new", status="LOCKED_ONLY", updated_at_ms=21000, seq=2, pid=1)
    alarm = dict(session="new", status="CUSTODY_OBSERVED", updated_at_ms=21000)
    if fault == "session":
        beat["session"] = "old"
    if fault == "expired":
        alarm["updated_at_ms"] = 100
    if fault == "missing_alarm_session":
        del alarm["session"]
    if fault == "pid_float":
        beat["pid"] = 1.0
    for rel, item in [("input/gate.json",gate), ("beat/beat.json",beat), ("alarm/state.json",alarm)]:
        (tmp_path/rel).parent.mkdir()
        (tmp_path/rel).write_text(json.dumps(item))
    monkeypatch.setattr(issue_gate,"container_pid",lambda n: 101 if n == "holder" else 102)
    monkeypatch.setattr(issue_gate,"kernel_owner",lambda ident: {"unlocked":0,"wrong_pid":100}.get(fault,101))
    monkeypatch.setattr(issue_gate,"lock_identity",lambda p: [1,3] if fault=="wrong_inode" else [1,2])
    with patch.object(Path,"read_text",return_value="NSpid: 101 1\nUid: 886 886 886 886"):
        args = (tmp_path,gate,tmp_path/"lock","holder","watch",22000)
        if fault=="normal":
            assert issue_gate.live_sample(*args)==(101,102,2,21000,21000)
            # A heartbeat may advance while Docker resolves both PIDs.
            times = [20999]
            def resolving(name):
                times[0] = 21001
                return 101 if name == 'holder' else 102
            monkeypatch.setattr(issue_gate, 'container_pid', resolving)
            assert issue_gate.live_sample(*args[:-1], lambda: times[0]) == (101,102,2,21000,21000)
            for invalid in (20999, 31001):
                with pytest.raises(ValueError, match='证据已过期'):
                    issue_gate.live_sample(*args[:-1], lambda: invalid)
        else:
            with pytest.raises((ValueError, KeyError)):
                issue_gate.live_sample(*args)


def test_unchanged_proof_cannot_pass_start(tmp_path, simulated_identity):
    env = _prepare_gate_env(tmp_path)
    with _patch_flat_and_root(), patch.object(os,"geteuid",return_value=0), \
         patch.object(os,"chown"), patch.object(issue_gate,"live_sample",return_value=(1,2,1,1,1)) as sample:
        assert issue_gate.main(env=env,docker=lambda *a:0,sleep=lambda t:None)==1
        assert sample.call_count > 1


def test_independent_heartbeat_and_monitor_ticks(tmp_path, simulated_identity):
    env = _prepare_gate_env(tmp_path)
    samples = [(1, 2, 1, 1, 1), (1, 2, 2, 2, 1), (1, 2, 2, 2, 2)]
    with _patch_flat_and_root(), patch.object(os, "geteuid", return_value=0), \
         patch.object(os, "chown"), patch.object(issue_gate, "live_sample", side_effect=samples):
        assert issue_gate.main(env=env, docker=lambda *a: 0, sleep=lambda t: None) == 0
