"""Verify the independently pinned review and the two native exchange captures.

The pin comes from trusted deployment configuration. No amount, file path or
approval from the operational recovery manifests is used here.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat

PURPOSES = frozenset({"dashboard_returns", "dashboard_history", "profit_scaling"})
_NATIVE = {
    "pm_final": ("/papi/v1/account", "USD", "accountEquity", "totalAvailableBalance"),
    "classic_open": ("/fapi/v3/account", "USDT", "totalMarginBalance", "availableBalance"),
}
_DIGEST = re.compile(r"[0-9a-f]{64}")
_UNAVAILABLE = "缺少有效的 PM 期末或经典期初权益"


class FinancialEvidenceUnavailable(ValueError):
    """No approved, complete native pair for the requested purpose."""


def _require(valid):
    if not valid:
        raise FinancialEvidenceUnavailable(_UNAVAILABLE)


def _unique_object(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _invalid_constant(_):
    raise FinancialEvidenceUnavailable(_UNAVAILABLE)


def _read_file(path, pin, limit):
    _require(_DIGEST.fullmatch(pin))
    # Open exactly once. Avoid blocking on a FIFO or following a final symlink.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        info = os.fstat(src.fileno())
        _require(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= limit)
        raw = src.read(limit + 1)
    _require(len(raw) == info.st_size and sha256(raw).hexdigest() == pin)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                      parse_constant=_invalid_constant, parse_float=_invalid_constant)


def _fields(obj, *keys):
    _require(isinstance(obj, dict) and obj.keys() == set(keys))


def _amount(value):
    # Raw API decimals are strings. asyncpg returns NUMERIC as Decimal.
    if isinstance(value, str):
        _require(len(value) <= 64 and re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value))
    else:
        _require(isinstance(value, Decimal))
    n = Decimal(value)
    _require(n.is_finite() and -18 <= n.as_tuple().exponent <= 18 and len(n.as_tuple().digits) <= 40)
    return n


def _check_capture(row, capture, account, cutover, uid, boundary, now):
    phase = row["observation"]
    endpoint, unit, equity, available = _NATIVE[phase]
    _fields(capture, "kind", "account_id", "cutover_ms", "observation", "observed_at",
            "evidence_ref", "valuation_unit", "endpoint", "spot_account", "response",
            "positions", "orders", "algo_orders")
    _require(capture["kind"] == "native_account_snapshot_v1"
             and capture["account_id"] == row["account_id"] == account
             and type(capture["cutover_ms"]) is type(row["cutover_ms"]) is int
             and capture["cutover_ms"] == row["cutover_ms"] == cutover
             and capture["observation"] == phase and row["snapshot_date"] is None
             and capture["endpoint"] == endpoint and capture["valuation_unit"] == unit
             and isinstance(row["evidence_ref"], str) and row["evidence_ref"].strip()
             and capture["evidence_ref"] == row["evidence_ref"])
    stamp = row["observed_at"]
    _require(isinstance(stamp, datetime) and stamp.utcoffset() is not None
             and stamp <= now and (stamp < boundary) == (phase == "pm_final")
             and capture["observed_at"] == stamp.astimezone(timezone.utc).isoformat(timespec="microseconds"))
    raw_uid = capture["spot_account"]["uid"]
    _require(type(raw_uid) is int and raw_uid > 0
             and sha256(f"binance:uid:{raw_uid}".encode()).hexdigest() == uid)
    _require(type(row["open_positions"]) is int and row["open_positions"] == 0
             and capture["orders"] == capture["algo_orders"] == [])
    response = capture["response"]
    _require(isinstance(response, dict))
    positions = [capture["positions"]]
    if phase == "classic_open":
        positions.append(response["positions"])
        _require(_amount(response["totalUnrealizedProfit"]) == 0
                 and _amount(response["totalWalletBalance"]) == _amount(response[equity]))
    for inventory in positions:
        _require(isinstance(inventory, list) and all(_amount(p["positionAmt"]) == 0 for p in inventory))
    total = _amount(row["total_equity"])
    _require(total > 0 and _amount(response[equity]) == total
             and _amount(response[available]) == _amount(row["available_balance"]))
    return total


def verify_financial_anchors(rows, *, account, cutover, expected_uid, purpose):
    """Return the exact PM/Classic amounts, without consulting recovery approvals."""
    try:
        _require(purpose in PURPOSES and type(cutover) is int and cutover > 0 and len(rows) == 2)
        by_phase = {r["observation"]: r for r in rows}
        _require(by_phase.keys() == _NATIVE.keys())
        uid = by_phase["pm_final"]["exchange_uid_sha256"]
        if (not isinstance(uid, str) or not _DIGEST.fullmatch(uid)
                or by_phase["classic_open"]["exchange_uid_sha256"] != uid
                or (purpose == "profit_scaling" and not expected_uid)
                or (expected_uid is not None and uid != expected_uid)):
            raise ValueError("切换权益锚点与 Binance UID 不符")
        path = Path(os.getenv("FINANCIAL_ANCHOR_MANIFEST", ""))
        _require(path.is_absolute())
        manifest = _read_file(path, os.getenv("FINANCIAL_ANCHOR_SHA256", ""), 64 * 1024)
        _fields(manifest, "kind", "approval_ref", "purposes", "account_id", "cutover_ms",
                "exchange_uid_sha256", "sources")
        purposes = manifest["purposes"]
        _require(manifest["kind"] == "reviewed_financial_anchors_v1"
                 and isinstance(manifest["approval_ref"], str) and manifest["approval_ref"].strip()
                 and isinstance(purposes, list) and len(purposes) == len(set(purposes))
                 and set(purposes) <= PURPOSES and purpose in purposes
                 and manifest["account_id"] == account and type(manifest["cutover_ms"]) is int
                 and manifest["cutover_ms"] == cutover and manifest["exchange_uid_sha256"] == uid)
        sources = manifest["sources"]
        _fields(sources, *_NATIVE)
        boundary = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=cutover)
        now = datetime.now(timezone.utc)
        amounts = {}
        for phase, row in by_phase.items():
            source = sources[phase]
            _fields(source, "grade", "evidence_ref", "sha256")
            digest = source["sha256"]
            _require(source["grade"] == "original_snapshot" and source["evidence_ref"] == row["evidence_ref"]
                     and _DIGEST.fullmatch(digest))
            capture = _read_file(path.with_name(digest + ".json"), digest, 8 * 1024 * 1024)
            amounts[phase] = _check_capture(row, capture, account, cutover, uid, boundary, now)
        return amounts["pm_final"], amounts["classic_open"]
    except (OSError, KeyError, TypeError, ArithmeticError, UnicodeError, json.JSONDecodeError,
            RecursionError) as exc:
        raise FinancialEvidenceUnavailable(_UNAVAILABLE) from exc
