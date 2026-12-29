"""Synthetic data only. All files are scoped to the caller's pytest tmp_path."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json

CUT = 1766620800000
UID = sha256(b"binance:uid:41").hexdigest()
STAMP = datetime.fromtimestamp(CUT // 1000, timezone.utc)


def samples():
    review = dict(kind="reviewed_financial_anchors_v1", approval_ref="test-only",
                  purposes=["dashboard_returns", "dashboard_history", "profit_scaling"],
                  account_id="main", cutover_ms=CUT, exchange_uid_sha256=UID, sources={})
    rows, captures = [], {}
    for pm in [True, False]:
        name = "pm_final" if pm else "classic_open"
        stamp = STAMP - timedelta(microseconds=1) if pm else STAMP
        ref = "test-only-" + name
        rows.append(dict(account_id="main", cutover_ms=CUT, observation=name, observed_at=stamp,
                         snapshot_date=None, total_equity=Decimal("110" if pm else "50"),
                         available_balance=Decimal("40.001"), open_positions=0, evidence_ref=ref,
                         exchange_uid_sha256=UID))
        response = (dict(accountEquity="110", totalAvailableBalance="40.001") if pm else
                    dict(totalMarginBalance="50", availableBalance="40.001", positions=[],
                         totalWalletBalance="50", totalUnrealizedProfit="0"))
        captures[name] = dict(
            kind="native_account_snapshot_v1", account_id="main", cutover_ms=CUT, observation=name,
            observed_at=stamp.isoformat(timespec="microseconds"), evidence_ref=ref,
            valuation_unit="USD" if pm else "USDT",
            endpoint="/papi/v1/account" if pm else "/fapi/v3/account",
            spot_account=dict(uid=41), response=response, positions=[], orders=[], algo_orders=[],
        )
        review["sources"][name] = dict(grade="original_snapshot", evidence_ref=ref)
    return rows, review, captures


def pin_samples(tmp_path, monkeypatch, review, captures):
    for name, capture in captures.items():
        raw = json.dumps(capture).encode()
        digest = sha256(raw).hexdigest()
        (tmp_path / (digest + ".json")).write_bytes(raw)
        review["sources"][name]["sha256"] = digest
    manifest = tmp_path / "test-only-review.json"
    manifest.write_text(json.dumps(review))
    monkeypatch.setenv("TRADE_ACCOUNT_ID", "main")
    monkeypatch.setenv("BINANCE_CLASSIC_CUTOVER_MS", str(CUT))
    monkeypatch.setenv("FINANCIAL_ANCHOR_MANIFEST", str(manifest))
    monkeypatch.setenv("FINANCIAL_ANCHOR_SHA256", sha256(manifest.read_bytes()).hexdigest())
    return manifest
