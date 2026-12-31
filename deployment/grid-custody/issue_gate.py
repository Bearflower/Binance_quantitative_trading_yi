"""网格留守 holder 开机自动恢复：签发 custody gate。

以 root 在交易角色全部停止后运行，重新核验已沉降状态并写入 holder 启动时
消费的唯一不可变 gate 记录。对照权威脚本 gate_copy.py 逐函数实现
（参考脚本 gate_copy.py 属于此前的控制程序工作目录（本机路径
/Users/yl/.codex/outputs/trae127verify.YkJq2W0o/supervisor/ind26/app/custody_guard/），
不在本仓库中，也不在服务器上），去掉所有硬编码（全部参数来自环境变量），并新增只读空仓核验（verify_flat_twice）。

fail-closed：任一步失败即写日志并以非零退出码退出，绝不启动 holder。
"""
import fcntl
import hashlib
import hmac
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from decimal import Decimal, InvalidOperation
from pathlib import Path

# ---- 环境变量读取（全部参数来自环境，GRID_CUSTODY_DB_PATH 无默认值）----


def _env(name, default=None):
    value = os.environ.get(name)
    if value is None or value == "":
        if default is None:
            raise RuntimeError(f"缺少必需环境变量 {name}")
        return default
    return value


def _env_int(name, default):
    return int(_env(name, default))


# 冻结基线 / 快照文件名（仓库约定，非外部输入）
PRE_JSON = "pre.json"
SNAPSHOTS_JSON = "snapshots.json"
GATE_JSON = "gate.json"
BEAT_JSON = "beat.json"
ALARM_STATE_JSON = "state.json"

# 空仓核验的三个独立接口（经典合约账户，与 shared/binance_api.py 路径一致）
_POSITION_ENDPOINT = "/fapi/v2/positionRisk"
_OPEN_ORDERS_ENDPOINT = "/fapi/v1/openOrders"
_OPEN_ALGO_ORDERS_ENDPOINT = "/fapi/v1/openAlgoOrders"
_CONDITIONAL_PARAMS = {"algoType": "CONDITIONAL"}

# 空仓核验请求的命名常量（可经环境变量覆盖，默认值即生产取值）
FAPI_BASE_URL_DEFAULT = "https://fapi.binance.com"
SIGNED_RECV_WINDOW_MS = 5000
SIGNED_REQUEST_TIMEOUT_SECONDS = 10


def need(condition, message="DENY"):
    if not condition:
        raise ValueError(message)


def log(message):
    """统一中文日志输出到 stderr（systemd journal 捕获）。"""
    print(f"[issue_gate] {message}", file=sys.stderr, flush=True)


# ---------- 基础读写（对照 gate_copy.py）----------

def read_json(path):
    """以只读、不跟随符号链接方式读取 JSON。"""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        return json.loads(handle.read())


def write_json(path, payload, mode=0o644):
    """原子写入 JSON：临时文件 + fsync + 替换。"""
    name = path.parent / (".%s.%d" % (path.name, os.getpid()))
    with open(name, "w") as stream:
        json.dump(payload, stream, sort_keys=True, indent=1)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(name, mode)
    os.replace(name, path)


def digest(body):
    """对字典做规范化 JSON 的 sha256。"""
    return hashlib.sha256(json.dumps(
        body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


# ---------- 锁身份与空闲 ----------

def lock_identity(lock_path):
    """返回锁文件的 [st_dev, st_ino]，要求是普通文件且无硬链接。"""
    info = Path(lock_path).lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "锁文件不是普通文件或存在硬链接")
    return [info.st_dev, info.st_ino]


def lock_is_free(lock_path):
    """非阻塞尝试获取排他锁，能立即拿到即视为空闲。"""
    with open(str(lock_path), "rb") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return True


# ---------- 数据库只读校验 ----------

def read_db(db_path, schema_version):
    """只读打开 SQLite 网格库，校验完整性与 schema 版本，回读关键状态。"""
    need(Path(db_path).exists(), f"网格库文件不存在：{db_path}")
    conn = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=10)
    try:
        conn.row_factory = sqlite3.Row
        need(conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "数据库完整性校验失败")
        meta = dict(conn.execute("SELECT key, value FROM schema_meta").fetchall())
        need(int(meta["version"]) == schema_version, "数据库 schema 版本不符")
        # v6 完整性核验：risk_cycle 表必须存在、equity_checkpoint.cycle_id 列必须存在。
        # 生产 pre.json 冻结基线是 v5 时期生成的 stopped.counts（可能没有 risk_cycle 键），
        # 这里只核验结构存在性，不要求冻结基线含该键（兼容口径见 main 计数核验注释）。
        has_risk_cycle = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='risk_cycle'").fetchone()
        need(has_risk_cycle is not None, "缺少 risk_cycle 表（非 v6 结构）")
        checkpoint_cols = {row[1] for row in conn.execute(
            "PRAGMA table_info(equity_checkpoint)").fetchall()}
        need("cycle_id" in checkpoint_cols, "equity_checkpoint 缺少 cycle_id 列")
        state = dict(conn.execute("SELECT * FROM engine_state WHERE id=1").fetchone())
        cursor = conn.execute("SELECT decision_id FROM execution_cursor WHERE id=1").fetchone()[0]
        epoch = conn.execute(
            "SELECT COUNT(*) FROM grid_epoch WHERE status <> ?", ("CLOSED",)).fetchone()[0]
        pending = [row[0] for row in conn.execute(
            "SELECT decision_id FROM decisions WHERE created_at_ms > "
            "(SELECT created_at_ms FROM decisions WHERE decision_id=?) ORDER BY decision_id",
            (cursor,)).fetchall()]
        tables = ("decisions", "grid_epoch", "order_intent", "fill", "pair",
                  "protection", "engine_state", "execution_cursor", "grid_trailing",
                  "risk_cycle")
        counts = {name: conn.execute("SELECT COUNT(*) FROM " + name).fetchone()[0]
                  for name in tables}
        return dict(meta=meta, state=state, cursor=cursor, epoch=epoch,
                    pending=pending, counts=counts)
    finally:
        conn.close()


# ---------- 快照核验 ----------

def snapshots_ok(state_dir, since_ms, db, min_snapshot_gap_ms):
    """校验冻结基线快照：至少两轮、间隔达标、证据含 flat 标记且摘要一致。"""
    path = Path(state_dir) / SNAPSHOTS_JSON
    need(path.exists(), "快照文件不存在")
    rounds = read_json(path)["rounds"]
    need(len(rounds) >= 2, "快照轮次不足")
    first, last = rounds[0], rounds[-1]
    need(first["at_ms"] >= since_ms, "首个快照早于停止时间")
    need(last["at_ms"] - first["at_ms"] >= min_snapshot_gap_ms, "快照间隔过小")
    for item in rounds:
        need(item["at_ms"] >= since_ms, "快照早于停止时间")
        need(item.get("exit_code") == 0, "探针退出码非零")
        evidence = item.get("evidence")
        need(isinstance(evidence, str) and "flat open=0 algo=0" in evidence, "缺少 flat 标记")
        need(hashlib.sha256(evidence.encode()).hexdigest() == item.get("digest"), "证据摘要不符")
    need(db["state"]["state"] == "LOCKED", "引擎状态非 LOCKED")
    need(db["state"]["lock_reason"], "缺少锁原因")
    return rounds


# ---------- 只读空仓核验（新增）----------

def _signed_get(base_url, api_key, api_secret, endpoint, params):
    """用标准库做 HMAC SHA256 签名的 GET 请求；返回 (解析JSON, 响应头)。"""
    timestamp = int(time.time() * 1000)
    signed = dict(params or {})
    signed["timestamp"] = timestamp
    signed["recvWindow"] = SIGNED_RECV_WINDOW_MS
    query = urllib.parse.urlencode(signed)
    signature = hmac.new(api_secret.encode(), query.encode(), hashlib.sha256).hexdigest()
    url = f"{base_url}{endpoint}?{query}&signature={signature}"
    request = urllib.request.Request(url)
    request.add_header("X-MBX-APIKEY", api_key)
    with urllib.request.urlopen(request, timeout=SIGNED_REQUEST_TIMEOUT_SECONDS) as response:
        body = response.read().decode()
        headers = dict(response.headers)
    return json.loads(body), headers


def _require_sequence(payload, label):
    """空仓核验响应必须是数组；对象、空响应或标量一律视为格式异常。"""
    need(isinstance(payload, list), f"{label} 响应格式错误：期望数组")
    return payload


def _position_amount(row):
    """严格解析持仓数量；缺字段、None、bool、非数字、NaN/Inf 都拒绝，不得按 0 处理。"""
    need(isinstance(row, dict), "positions 行格式错误：期望对象")
    need("positionAmt" in row, "positions 行缺少 positionAmt")
    raw = row["positionAmt"]
    need(not isinstance(raw, bool) and raw is not None, "positionAmt 类型错误")
    try:
        amount = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("positionAmt 无法解析") from None
    need(amount.is_finite(), "positionAmt 非有限值")
    return amount


def verify_flat_once(base_url, api_key, api_secret):
    """单次空仓核验：持仓=0、普通挂单=0、条件单=0；响应畸形时 fail-closed 抛错。"""
    positions, pos_headers = _signed_get(base_url, api_key, api_secret, _POSITION_ENDPOINT, {})
    open_orders, _ = _signed_get(base_url, api_key, api_secret, _OPEN_ORDERS_ENDPOINT, {})
    algo_orders, _ = _signed_get(base_url, api_key, api_secret, _OPEN_ALGO_ORDERS_ENDPOINT,
                                 _CONDITIONAL_PARAMS)
    positions = _require_sequence(positions, "positions")
    open_orders = _require_sequence(open_orders, "openOrders")
    algo_orders = _require_sequence(algo_orders, "openAlgoOrders")
    pos_count = 0
    for row in positions:
        if _position_amount(row) != 0:
            pos_count += 1
    for label, rows in (("openOrders", open_orders), ("openAlgoOrders", algo_orders)):
        need(all(isinstance(row, dict) for row in rows), f"{label} 行格式错误：期望对象")
    flat = pos_count == 0 and len(open_orders) == 0 and len(algo_orders) == 0
    detail = dict(positions=pos_count, open_orders=len(open_orders),
                  algo_orders=len(algo_orders), weight=pos_headers.get("X-MBX-USED-WEIGHT", ""))
    return flat, detail


def verify_flat_twice(base_url, api_key, api_secret, gap_seconds, clock=time.time, sleep=time.sleep):
    """两次独立空仓核验，间隔不少于 gap_seconds；任一非空仓即拒绝。"""
    results = []
    started = clock()
    flat1, detail1 = verify_flat_once(base_url, api_key, api_secret)
    results.append(dict(round=1, at_ms=int(clock() * 1000), elapsed_ms=int((clock() - started) * 1000),
                        **detail1))
    if not flat1:
        need(False, "首次空仓核验发现非空仓：%s" % detail1)
    # 强制间隔不少于 gap_seconds
    elapsed = clock() - started
    if elapsed < gap_seconds:
        sleep(gap_seconds - elapsed)
    second_start = clock()
    flat2, detail2 = verify_flat_once(base_url, api_key, api_secret)
    results.append(dict(round=2, at_ms=int(clock() * 1000),
                        elapsed_ms=int((clock() - second_start) * 1000), **detail2))
    if not flat2:
        need(False, "二次空仓核验发现非空仓：%s" % detail2)
    return results


# ---------- 快照备份与追加 ----------

def append_snapshots(state_dir, new_round):
    """备份原快照文件后追加新一轮；返回原文件备份路径。"""
    path = Path(state_dir) / SNAPSHOTS_JSON
    backup = Path(state_dir) / (SNAPSHOTS_JSON + ".bak")
    if path.exists():
        shutil.copy2(path, backup)
        rounds = read_json(path)["rounds"]
    else:
        rounds = []
    rounds.append(new_round)
    write_json(path, {"rounds": rounds})
    return backup


# ---------- docker / 心跳 / 告警校验（可注入以便测试）----------

def _docker(*args):
    """执行 docker 命令，返回退出码；失败抛异常由调用方 fail-closed。"""
    completed = subprocess.run(["docker", *args], capture_output=True, text=True)
    return completed.returncode


# ---------- 主流程 ----------

def main(env=None, docker=_docker, clock=time.time, sleep=time.sleep):
    """签发 gate 主流程；返回退出码（0 成功，非 0 失败）。"""
    env = os.environ if env is None else env

    def get_env(name, default=None):
        value = env.get(name)
        if value is None or value == "":
            if default is None:
                raise RuntimeError(f"缺少必需环境变量 {name}")
            return default
        return value

    try:
        # 1) 读取参数（GRID_CUSTODY_DB_PATH 缺失即报错退出）
        db_path = get_env("GRID_CUSTODY_DB_PATH")  # 无默认值
        state_dir = get_env("GRID_CUSTODY_STATE_DIR", "/root/trading_system/data/grid/.field122")
        run_dir = get_env("GRID_CUSTODY_RUN_DIR", "/run/grid-custody122")
        lock_path = get_env("GRID_CUSTODY_LOCK_PATH", "/root/trading_system/data/grid/grid_execution.lock")
        holder_uid = int(get_env("GRID_CUSTODY_HOLDER_UID", "886"))
        schema_version = int(get_env("GRID_CUSTODY_SCHEMA_VERSION", "6"))
        min_snapshot_gap_ms = int(get_env("GRID_CUSTODY_MIN_SNAPSHOT_GAP_MS", "20000"))
        flat_gap_seconds = int(get_env("GRID_CUSTODY_FLAT_GAP_SECONDS", "20"))
        heartbeat_timeout = int(get_env("GRID_CUSTODY_HEARTBEAT_TIMEOUT_SECONDS", "30"))
        credentials_path = get_env("MAIN_OBSERVER_CREDENTIALS", "/etc/main-observer111/credentials.json")
        holder_container = get_env("GRID_CUSTODY_HOLDER_CONTAINER", "grid-custody-122")
        watch_container = get_env("GRID_CUSTODY_WATCH_CONTAINER", "grid-watch-122")
        fapi_base_url = get_env("GRID_CUSTODY_FAPI_BASE_URL", FAPI_BASE_URL_DEFAULT)

        need(os.geteuid() == 0, "需要 root 权限运行")

        # 2) 读取冻结基线 pre.json
        pre = read_json(Path(state_dir) / PRE_JSON)
        frozen = pre.get("stopped")
        need(frozen is not None, "缺少冻结基线 stopped 字段")

        # 3) 数据库未漂移校验（只读）
        db = read_db(db_path, schema_version)
        need(db["epoch"] == 0, "存在未关闭 epoch")
        need(db["cursor"] == frozen["cursor"], "cursor 漂移")
        need(db["pending"] == frozen["pending"], "pending 队列漂移")
        # 计数核验兼容口径（v5→v6，含漂移基线合法场景）：生产 pre.json 冻结基线
        # stopped.counts 是 v5 时期生成的，可能没有 risk_cycle 键。对冻结基线既有 key
        # 逐键一致；若冻结基线已含 risk_cycle（解锁后重新冻结的漂移基线），则一并走既有
        # 逐键一致校验，不再额外强制 live==0。仅当冻结基线缺少该键、而 live 多出它时，
        # 才要求 live==0（此时 risk_cycle 不应有任何已归档周期），避免误报漂移。
        live_counts = db["counts"]
        for key, frozen_value in frozen["counts"].items():
            need(live_counts.get(key) == frozen_value, f"表计数漂移：{key}")
        # fail-closed：live 出现基线外新增键（除 risk_cycle 兼容键外）即报漂移，
        # 防止逐键比对放行"多出来的表计数"。risk_cycle 特例见下方兼容口径。
        extra = set(live_counts) - set(frozen["counts"]) - {"risk_cycle"}
        need(not extra, f"表计数漂移：基线外新增表 {sorted(extra)}")
        if "risk_cycle" not in frozen["counts"] and live_counts.get("risk_cycle") is not None:
            need(live_counts["risk_cycle"] == 0,
                 "risk_cycle 在 LOCKED 基线后被写入")
        need(db["state"]["state"] == pre["engine_state"]
             and db["state"]["lock_reason"] == pre["lock_reason"], "引擎状态漂移")
        need(lock_identity(lock_path) == pre["lock"], "锁文件 dev/inode 不一致")
        need(lock_is_free(lock_path), "锁非空闲")

        # 4) 现有快照核验（stopped_at_ms 在 pre 顶层，与权威 gate_copy.py 一致）
        rounds = snapshots_ok(state_dir, pre["stopped_at_ms"], db, min_snapshot_gap_ms)

        # 5) 只读空仓核验（两次独立核验，间隔不少于 flat_gap_seconds）
        cred = read_json(credentials_path)
        api_key = cred["api_key"]
        api_secret = cred["api_secret"]
        flat_rounds = verify_flat_twice(
            fapi_base_url, api_key, api_secret, flat_gap_seconds,
            clock=clock, sleep=sleep,
        )
        for detail in flat_rounds:
            log(f"空仓核验第{detail['round']}轮：持仓={detail['positions']} "
                f"普通挂单={detail['open_orders']} 条件单={detail['algo_orders']} "
                f"权重={detail['weight']} 耗时={detail['elapsed_ms']}ms")

        # 6) 把两轮空仓证据追加到 snapshots.json（先备份）
        for detail in flat_rounds:
            evidence = f"flat open=0 algo=0 round={detail['round']}"
            new_round = dict(
                at_ms=detail["at_ms"],
                digest=hashlib.sha256(evidence.encode()).hexdigest(),
                evidence=evidence,
                exit_code=0,
            )
            append_snapshots(state_dir, new_round)

        # 7) 签发 gate
        record = dict(
            session=uuid.uuid4().hex,
            lock=pre["lock"],
            account=hashlib.sha256(db["meta"]["account_identity"].encode()).hexdigest(),
            cursor=db["cursor"],
            pending=len(db["pending"]),
            queue_digest=hashlib.sha256("\n".join(db["pending"]).encode()).hexdigest(),
            issued_at_ms=time.time_ns() // 1000000,
            holder_uid=holder_uid,
            schema_version=schema_version,
            db=db_path,
            engine_state=db["state"]["state"],
        )
        record["digest"] = digest(record)

        # 8) 准备目录权限：RUN 0、input 0、beat 为 holder uid、alarm 0，0755
        run_p = Path(run_dir)
        input_p = run_p / "input"
        beat_p = run_p / "beat"
        alarm_p = run_p / "alarm"
        for directory, owner in ((run_p, 0), (input_p, 0), (beat_p, holder_uid), (alarm_p, 0)):
            directory.mkdir(parents=True, exist_ok=True)
            os.chown(directory, owner, owner)
            os.chmod(directory, 0o755)

        gate_path = input_p / GATE_JSON
        write_json(gate_path, record, mode=0o644)
        log(f"gate 已签发：session={record['session']} cursor={record['cursor']} "
            f"pending={record['pending']}")

        # 9) 启动 holder，确保 watch 运行
        rc = docker("start", holder_container)
        need(rc == 0, f"启动 holder 容器失败：{holder_container}（退出码 {rc}）")
        rc = docker("start", watch_container)
        need(rc == 0, f"启动 watch 容器失败：{watch_container}（退出码 {rc}）")

        # 10) 超时内校验心跳与告警状态
        deadline = clock() + heartbeat_timeout
        beat_ok = False
        alarm_ok = False
        while clock() < deadline:
            beat_file = beat_p / BEAT_JSON
            if beat_file.exists():
                beat = read_json(beat_file)
                if beat.get("status") == "LOCKED_ONLY":
                    beat_ok = True
            alarm_file = alarm_p / ALARM_STATE_JSON
            if alarm_file.exists():
                alarm = read_json(alarm_file)
                if alarm.get("state") == "CUSTODY_OBSERVED" or alarm.get("status") == "CUSTODY_OBSERVED":
                    alarm_ok = True
            if beat_ok and alarm_ok:
                break
            sleep(1)
        need(beat_ok, f"心跳超时：未在 {heartbeat_timeout}s 内观察到 LOCKED_ONLY")
        need(alarm_ok, f"告警超时：未在 {heartbeat_timeout}s 内观察到 CUSTODY_OBSERVED")

        log("holder 已启动且心跳/告警校验通过")
        return 0
    except Exception as exc:  # noqa: BLE001 - fail-closed：任何异常都转为非零退出
        log(f"签发失败（fail-closed）：{type(exc).__name__}: {exc}")
        # 宽捕获必须留 traceback 证据，否则 journal 无法定位失败堆栈
        log(traceback.format_exc())
        return 1


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("strict validation required")
    raise SystemExit(main())
