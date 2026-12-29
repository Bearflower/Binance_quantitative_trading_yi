"""离线核对两轮 check_account_cutover --before-close 输出，不能据此停写或恢复。"""
import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.verify_ledger_risk_release import GateError, verify_exchange

MAX_BYTES = 2 * 1024 * 1024
EXCHANGE = ("positions", "account_positions", "ordinary_orders", "algo_orders")
LOCAL = ("claims", "entry_intents")


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _reject_constant(value):
    raise ValueError


def _positions(rows):
    amounts = {}
    for row in rows:
        symbol, side = row["symbol"], row["positionSide"]
        if not isinstance(symbol, str) or not symbol or symbol.strip() != symbol:
            raise ValueError
        if side not in ("BOTH", "LONG", "SHORT"):
            raise ValueError
        key = (symbol, side)
        amount = Decimal(str(row["positionAmt"]))
        # 两个签名接口均已在采集端剔除零仓位，重复行不能相互覆盖。
        if key in amounts or not amount.is_finite() or not amount:
            raise ValueError
        amounts[key] = amount
    return amounts


def _data(path):
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError
    return data


def _timestamp(timestamp):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                        r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", timestamp):
        raise ValueError
    return datetime.fromisoformat(timestamp.replace("Z", "+00:00"))


def _read(path, scope):
    line = _data(path).decode("utf-8").rstrip("\r\n").rsplit("\n", 1)[-1]
    row = json.loads(line, object_pairs_hook=_unique, parse_constant=_reject_constant,
                     parse_float=Decimal)
    if row["account"] != scope or row["mode"] not in ("classic", "pm"):
        raise ValueError
    account_id = row["account_id"]
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", account_id):
        raise ValueError
    if not re.fullmatch(r"[0-9a-f]{64}", row["exchange_uid_sha256"]):
        raise ValueError
    observed = _timestamp(row["observed_at"])
    for key in EXCHANGE + LOCAL:
        if scope == "grid" and key in LOCAL and key not in row:
            continue
        if not isinstance(row[key], list) or not all(isinstance(r, dict) for r in row[key]):
            raise ValueError
    return row, observed, hashlib.sha256(line.encode("utf-8")).hexdigest()


def _diagnose(row, blockers):
    if _positions(row["positions"]) != _positions(row["account_positions"]):
        blockers.add("position_mismatch")
        return
    if not any(row[key] for key in EXCHANGE):
        return
    # 保护诊断内部会对整单做 JSON 序列化，将 Decimal 无损转为字符串。
    orders, algos = json.loads(json.dumps([row["ordinary_orders"], row["algo_orders"]],
                                          default=str))
    try:
        verify_exchange(row["positions"], orders, algos)
    except (GateError, DecimalException):
        blockers.add("protection_unverified")


def _maintenance_file(path):
    data = json.loads(_data(path).decode("utf-8"), object_pairs_hook=_unique,
                      parse_constant=_reject_constant, parse_float=Decimal)
    if (set(data) != {"schema_version", "main", "grid"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 1):
        raise ValueError
    return data


def _maintenance(manifest, receipts, samples, times, blockers):
    """独立清单确定预期集合，禁止从本轮在线者反推全体写入者。"""
    if not manifest or not receipts or len(receipts) != 2:
        blockers.add("maintenance_missing")
        return
    expected = _maintenance_file(manifest)
    rounds = [_maintenance_file(path) for path in receipts]
    for scope, pair in samples.items():
        policy = expected[scope]
        generation, writers = policy["generation"], policy["writers"]
        if type(generation) is not int or generation <= 0 or not isinstance(writers, dict) or not writers:
            raise ValueError
        for name, runtime in writers.items():
            if not all(re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", field) for field in (name, runtime)):
                raise ValueError
        persisted = _timestamp(policy["persisted_at"])
        previous_time = persisted
        cursor = None
        for (row, observed, digest), batch in zip(pair, rounds):
            receipt = batch[scope]
            if any(row[k] != policy[k] for k in ("account_id", "exchange_uid_sha256", "mode")):
                blockers.add("maintenance_identity")
            if receipt["inventory_sha256"] != digest:
                blockers.add("maintenance_binding")
            if (receipt["state"] != "MAINTENANCE" or type(receipt["generation"]) is not int
                    or receipt["generation"] != generation):
                blockers.add("maintenance_generation")
            # 盘点前须已入围栏，盘点后须有全账本读回。第二轮不得复用首轮回执。
            readback = _timestamp(receipt["observed_at"])
            times.append(readback)
            if not previous_time <= observed <= readback:
                blockers.add("maintenance_time")
            acks = receipt["writers"]
            if not isinstance(acks, dict) or set(acks) != set(writers):
                blockers.add("maintenance_writers")
            else:
                for name, ack in acks.items():
                    at = _timestamp(ack["acknowledged_at"])
                    times.append(at)
                    if not previous_time <= at <= observed or (cursor is not None and at == previous_time):
                        blockers.add("maintenance_time")
                    if (ack["runtime"] != writers[name] or type(ack["generation"]) is not int
                            or ack["generation"] != generation or ack["deny_new_risk"] is not True
                            or ack["restart_fail_closed"] is not True):
                        blockers.add("maintenance_writer_ack")
            previous_time = readback
            ledger = receipt["ledger"]
            if (ledger["all_symbols"] is not True or ledger["cursor_complete"] is not True
                    or any(type(ledger[key]) is not int or ledger[key] != 0
                           for key in ("positions", "open_orders", "claims", "entry_intents",
                                       "unknown_submissions"))):
                blockers.add("maintenance_ledger")
            # 仅绑定成交水位，允许普通采集心跳继续推进。
            watermark = ledger["fill_watermark_sha256"]
            if not re.fullmatch(r"[0-9a-f]{64}", watermark) or cursor not in (None, watermark):
                blockers.add("maintenance_fills")
            cursor = watermark


def inspect(main, grid, *, now=None, manifest=None, receipts=None):
    """只报告固定类别与汇总数量。主账户本地查询仅覆盖当时出现的品种。"""
    blockers = set()
    counts = dict.fromkeys(EXCHANGE + LOCAL, 0)
    identities = {}
    times = []
    samples = {"main": [], "grid": []}
    strict = manifest is not None or receipts is not None
    try:
        for scope, files in (("main", main), ("grid", grid)):
            if len(files) != 2:
                raise ValueError
            previous = None
            for path in files:
                row, observed, digest = _read(path, scope)
                samples[scope].append((row, observed, digest))
                times.append(observed)
                if previous is not None and observed - previous < timedelta(seconds=5):
                    blockers.add("interval")
                previous = observed
                identity = (row["account_id"], row["exchange_uid_sha256"], row["mode"])
                if identities.setdefault(scope, identity) != identity:
                    blockers.add("identity")
                for key in counts:
                    counts[key] += len(row.get(key, []))
                _diagnose(row, blockers)
        if any(identities["main"][i] == identities["grid"][i] for i in (0, 1)):
            blockers.add("identity")
        if strict:
            _maintenance(manifest, receipts, samples, times, blockers)
    except (OSError, ValueError, TypeError, KeyError, DecimalException, RecursionError, OverflowError):
        blockers.add("invalid")
    if any(counts.values()):
        blockers.add("nonempty")
    # 在文件读取与诊断之后计算报告时效。
    now = now or datetime.now(timezone.utc)
    if any(t > now for t in times):
        blockers.add("future")
    if any(now - t > timedelta(seconds=120) for t in times):
        blockers.add("expired")
    return dict(inventory_clear=not blockers, writers_may_stop=False,
                mode="maintenance" if strict else "inventory_only",
                maintenance_consistent=strict and not blockers,
                blockers=sorted(blockers), counts=counts)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # 默认错误会回显可能含账户标识的文件名。
        print(json.dumps(dict(inventory_clear=False, writers_may_stop=False,
                              blockers=["invalid"], counts={})))
        self.exit(2)


def main():
    parser = _Parser(description=__doc__, allow_abbrev=False)
    for scope in ("main", "grid"):
        parser.add_argument("--" + scope, type=Path, required=True, nargs=2,
                            metavar=("FIRST", "SECOND"), help="按采集时间升序提供两轮文件")
    parser.add_argument("--manifest", type=Path, help="独立维护清单，须同时提供两轮回执")
    parser.add_argument("--receipts", type=Path, nargs=2, metavar=("FIRST", "SECOND"),
                        help="按盘点顺序提供两轮维护回执")
    args = parser.parse_args()
    report = inspect(**vars(args))
    print(json.dumps(report, sort_keys=True))
    return 0 if report["inventory_clear"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
