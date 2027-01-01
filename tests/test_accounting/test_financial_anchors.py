from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from shared.accounting.equity_bridge import read_anchors, read_financial_anchors
from shared.database import DatabaseManager
from tests.test_accounting.anchor_samples import CUT, STAMP, UID, pin_samples, samples

pytestmark = pytest.mark.asyncio


async def read(rows, purpose="dashboard_returns", uid=UID):
    db = SimpleNamespace(fetch_all=AsyncMock(return_value=rows))
    return await read_financial_anchors(db, CUT, purpose=purpose, expected_uid=uid)


async def test_single_statement_exact_pair_and_no_operational_fallback(tmp_path, monkeypatch):
    rows, review, captures = samples()
    rows[0]["total_equity"] = Decimal("110.000000000000001")
    captures["pm_final"]["response"]["accountEquity"] = "110.000000000000001"
    pin_samples(tmp_path, monkeypatch, review, captures)
    db = SimpleNamespace(fetch_all=AsyncMock(return_value=list(reversed(rows))))
    exact = (Decimal("110.000000000000001"), Decimal("50"))
    assert await read_financial_anchors(db, CUT, purpose="profit_scaling", expected_uid=UID) == exact
    db.fetch_all.assert_awaited_once()
    sql, account, cut = db.fetch_all.await_args.args
    DatabaseManager._validate_sql(None, sql)
    assert (account, cut) == ("main", CUT)
    assert all(field in sql.partition("FROM")[0] for field in rows[0])
    monkeypatch.delenv("FINANCIAL_ANCHOR_SHA256")
    assert await read_anchors(db, CUT, UID) == exact
    with pytest.raises(ValueError):
        await read(rows)


@pytest.mark.parametrize("key,value", [
    ("account_id", "other"), ("cutover_ms", CUT + 1), ("exchange_uid_sha256", "1"*64),
    ("snapshot_date", STAMP.date()), ("observed_at", STAMP.replace(tzinfo=None)),
    ("observed_at", STAMP - timedelta(microseconds=2)), ("total_equity", Decimal("110.00000000001")),
    ("total_equity", "NaN"), ("available_balance", "40.00"), ("available_balance", "Infinity"),
    ("open_positions", 1), ("open_positions", False), ("evidence_ref", ""), ("evidence_ref", "wrong"),
])
async def test_row_mismatch(tmp_path, monkeypatch, key, value):
    rows, review, captures = samples()
    pin_samples(tmp_path, monkeypatch, review, captures)
    rows[0][key] = value
    with pytest.raises(ValueError):
        await read(rows)


@pytest.mark.parametrize("case", [
    "missing", "duplicate", "duplicate_type", "uid", "pin", "path", "manifest_changed",
    "capture_missing", "capture_changed", "symlink", "duplicate_json_key", "scope",
    "missing_live_uid", "wrong_live_uid", "unknown_use", "account", "cutover", "approval",
])
async def test_bad_pair_or_review(tmp_path, monkeypatch, case):
    rows, review, captures = samples()
    purpose, uid = "profit_scaling", UID
    if case == "scope":
        review["purposes"] = ["dashboard_returns"]
    if case == "uid":
        review["exchange_uid_sha256"] = "a"*64
    if case == "account":
        review["account_id"] = "other"
    if case == "cutover":
        review["cutover_ms"] += 1
    if case == "approval":
        review["approval_ref"] = " "
    path = pin_samples(tmp_path, monkeypatch, review, captures)
    source = tmp_path / (review["sources"]["classic_open"]["sha256"] + ".json")
    if case == "missing":
        rows.pop()
    elif case == "duplicate":
        rows.append(rows[0])
    elif case == "duplicate_type":
        rows[1] = rows[0]
    elif case == "wrong_live_uid":
        uid = "b"*64
    elif case == "missing_live_uid":
        uid = None
    elif case == "unknown_use":
        purpose = "runtime"
    elif case == "pin":
        monkeypatch.setenv("FINANCIAL_ANCHOR_SHA256", "0"*64)
    elif case == "path":
        monkeypatch.delenv("FINANCIAL_ANCHOR_MANIFEST")
    elif case == "manifest_changed":
        path.write_bytes(path.read_bytes() + b" ")
    elif case == "duplicate_json_key":
        path.write_bytes(b'{"account_id":"wrong",' + path.read_bytes()[1:])
        monkeypatch.setenv("FINANCIAL_ANCHOR_SHA256", sha256(path.read_bytes()).hexdigest())
    elif case == "capture_missing":
        source.unlink()
    elif case == "capture_changed":
        source.write_bytes(source.read_bytes() + b" ")
    elif case == "symlink":
        moved = source.rename(tmp_path / "other.json")
        source.symlink_to(moved)
    with pytest.raises(ValueError):
        await read(rows, purpose, uid)


@pytest.mark.parametrize("grade", ["approximate", "runtime_recovery", "manual", "derived", "unknown"])
async def test_grade_is_not_interchangeable(tmp_path, monkeypatch, grade):
    rows, review, captures = samples()
    review["sources"]["pm_final"]["grade"] = grade
    pin_samples(tmp_path, monkeypatch, review, captures)
    with pytest.raises(ValueError):
        await read(rows)


@pytest.mark.parametrize("phase,key,value", [
    ("pm_final", "kind", "runtime_recovery"), ("pm_final", "spot_account", {"uid": 42}),
    ("pm_final", "endpoint", "/fapi/v3/account"), ("pm_final", "evidence_ref", "other"),
    ("pm_final", "response", {"accountEquity": "110.0000001", "totalAvailableBalance": "40.001"}),
    ("pm_final", "response", {"actualEquity": "110", "totalAvailableBalance": "40.001"}),
    ("pm_final", "response", {"total_equity": "110", "available_balance": "40.001"}),
    ("classic_open", "response", {"totalMarginBalance": "50", "availableBalance": "39",
                                   "positions": [], "totalWalletBalance": "50", "totalUnrealizedProfit": "0"}),
    ("classic_open", "account_id", "other"), ("classic_open", "cutover_ms", CUT + 1),
    ("classic_open", "observed_at", "2025-01-01T00:00:00+00:00"),
    ("classic_open", "valuation_unit", "USD"), ("classic_open", "observation", "pm_final"),
    ("classic_open", "orders", [{}]), ("classic_open", "algo_orders", [{}]),
    ("pm_final", "positions", [{"positionAmt": "-0.01"}]),
])
async def test_repinning_does_not_make_false_source_valid(tmp_path, monkeypatch, phase, key, value):
    rows, review, captures = samples()
    captures[phase][key] = value
    pin_samples(tmp_path, monkeypatch, review, captures)
    with pytest.raises(ValueError):
        await read(rows)


@pytest.mark.parametrize("idx", [0, 1])
async def test_wrong_side_even_when_all_times_match(tmp_path, monkeypatch, idx):
    rows, review, captures = samples()
    row = rows[idx]
    row["observed_at"] = STAMP - timedelta(microseconds=idx)
    captures[row["observation"]]["observed_at"] = row["observed_at"].isoformat(timespec="microseconds")
    pin_samples(tmp_path, monkeypatch, review, captures)
    with pytest.raises(ValueError):
        await read(rows)


async def test_dashboard_history_only_uses_classic_even_with_approved_anchors(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "dashboard/backend"))
    from dashboard.backend.services.data_service_docker import DataService
    rows, review, captures = samples()
    service = DataService()
    service._binance_client = SimpleNamespace(use_unified_account=False)
    start, end = STAMP.date() - timedelta(days=2), STAMP.date() + timedelta(days=2)
    recent = [dict(snapshot_date=end, total_equity=60)]
    service._db_manager = SimpleNamespace(fetch_all=AsyncMock(return_value=recent))
    pin_samples(tmp_path, monkeypatch, review, captures)
    assert await service._account_equity_series(start, end) == recent
    query, account, cutover, first, last = service._db_manager.fetch_all.await_args.args
    assert "classic_daily" in query and (account, cutover, first, last) == ("main", CUT, STAMP.date(), end)
    assert await service._account_equity_series(start, STAMP.date()-timedelta(days=1)) == []
    service._db_manager.fetch_all.assert_awaited_once()
    service._binance_client.use_unified_account = True
    await service._account_equity_series(start, end)
    assert "public.equity_snapshot" in service._db_manager.fetch_all.await_args.args[0]
