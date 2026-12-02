import csv, io, json, zipfile, hashlib
from pathlib import Path
from decimal import Decimal as D
from datetime import datetime, timezone, timedelta
from backtest.grid.research.realtime_counterfactual import Candle, run_frozen_grid

import argparse

parser = argparse.ArgumentParser(
    description="Local-only frozen-ladder case study; never imports exchange clients"
)
parser.add_argument("--data-dir", type=Path, required=True)
ROOT = parser.parse_args().data_dir.resolve()
TZ = timezone(timedelta(hours=8))
ms = lambda s: int(datetime.fromisoformat(s).replace(tzinfo=TZ).timestamp() * 1000)
fmt = lambda t: datetime.fromtimestamp(t / 1000, TZ).isoformat()


def readzip(name):
    z = zipfile.ZipFile(ROOT / name)
    return list(csv.DictReader(io.TextIOWrapper(z.open(z.namelist()[0]))))


trade_rows = []
for file in ROOT.glob("ETHUSDT-1m-*.zip"):
    trade_rows += readzip(file.name)
trade = {int(r["open_time"]): r for r in trade_rows}
mark = {int(r["open_time"]): r for r in readzip("mark-2026-11-27.zip")}
funding = {
    int(r["calc_time"]) // 60000 * 60000: D(r["last_funding_rate"])
    for r in readzip("funding-2026-11.zip")
}
source = json.loads(
    next(
        s.split("=", 1)[1]
        for s in (ROOT / "ledgers-private.log").read_text().splitlines()
        if s.startswith("EXPORT_JSON=")
    )
)
events = json.loads((ROOT / "events-private.json").read_text())
chosen = [
    e for e in events["events"] if e["decision_ms"] in (1794541909588, 1795791689000)
]
actual = []
for e in chosen:
    t = e["decision_ms"]
    positions = {}
    post = []
    for name, ledger in source["ledgers"].items():
        fills = ledger["notifications"]
        positions[name] = str(
            sum(
                (
                    D(r["quantity"]) * (1 if r["side"] == "BUY" else -1)
                    for r in fills
                    if (r["trade_time_ms"] or r["created_at_ms"]) <= t
                ),
                D(0),
            )
        )
        post += [
            r
            for r in fills
            if t < (r["trade_time_ms"] or r["created_at_ms"]) <= t + 6 * 3600000
        ]
    assert all(D(x) == 0 for x in positions.values()) and not post
    e_ref = next(
        r for r in events["references"] if r["reference_id"] == e["reference_id"]
    )
    actual.append(
        dict(
            event_id=e["event_id"],
            at=fmt(t),
            positions=positions,
            next_6h_fills=len(post),
            incremental_actual_pnl="0",
            reference_age_minutes=(t - e_ref["calculated_at_ms"]) / 60000,
        )
    )
ledger = source["ledgers"]["classic"]
epoch = next(e for e in ledger["grid_epoch"] if e["id"] == 7)
levels = list(map(D, json.loads(epoch["levels_json"])))
seedrows = [
    r
    for r in ledger["order_intent"]
    if r["epoch_id"] == 7 and r["created_at_ms"] < epoch["created_at_ms"] + 15000
]
assert len(seedrows) == 10 and len({r["level_index"] for r in seedrows}) == 10
assert all(D(r["quantity"]) == D(".015") for r in seedrows)
seeds = [(r["level_index"], r["side"], D(r["quantity"])) for r in seedrows]
start = (max(r["created_at_ms"] for r in seedrows) // 60000 + 1) * 60000
warning = 1795791689000
exit_time = (warning // 60000 + 1) * 60000
original_exit = ms("2026-11-27T20:06:00")
all_results = {}
summary = []
for horizon in [5, 15, 60, 180, 360]:
    end = exit_time + horizon * 60000
    candles = []
    for at in range(start, end, 60000):
        r, m = trade[at], mark[at]
        candles.append(
            Candle(
                at,
                *[D(r[k]) for k in ["open", "high", "low", "close"]],
                *[D(m[k]) for k in ["open", "low", "high", "close"]]
            )
        )
    for path in ["LH", "HL"]:
        for bps in [0, 2, 5, 10, 20]:
            kwargs = dict(
                path=path,
                terminal_price=D(trade[end]["open"]),
                slippage=D(bps) / 10000,
                funding_rates=funding,
                stop_low=D(epoch["stop_loss_low"]),
                stop_high=D(epoch["stop_loss_high"]),
            )
            base = run_frozen_grid(candles, levels, seeds, **kwargs)
            early = run_frozen_grid(
                candles, levels, seeds, warning_ms=warning, **kwargs
            )
            pause = run_frozen_grid(
                candles,
                levels,
                seeds,
                warning_ms=warning,
                warning_action="pause_entries",
                **kwargs
            )
            normal = run_frozen_grid(
                candles, levels, seeds, warning_ms=original_exit - 60000, **kwargs
            )
            row = dict(
                horizon_minutes=horizon,
                path=path,
                slippage_bps=bps,
                baseline_net=str(base["net_pnl"]),
                early_net=str(early["net_pnl"]),
                early_minus_baseline=str(early["net_pnl"] - base["net_pnl"]),
                baseline_fees=str(base["fees"]),
                early_fees=str(early["fees"]),
                baseline_funding=str(base["funding"]),
                early_funding=str(early["funding"]),
                baseline_drawdown=str(base["minute_close_drawdown"]),
                early_drawdown=str(early["minute_close_drawdown"]),
                qty_at_warning=str(early["exit_quantity"]),
                early_exit_price=str(early["exit_price"]),
                pause_net=str(pause["net_pnl"]),
                pause_minus_baseline=str(pause["net_pnl"] - base["net_pnl"]),
                pause_drawdown=str(pause["minute_close_drawdown"]),
                strong_trend_exit_net=str(normal["net_pnl"]),
                strong_trend_exit_quantity=str(normal["exit_quantity"]),
            )
            assert early["quantity"] == base["quantity"] == 0
            summary.append(row)
            if bps == 2 and horizon == 360:
                all_results[path] = dict(
                    baseline=base, early=early, pause=pause, strong_trend=normal
                )
(ROOT / "stress-results.json").write_text(json.dumps(summary, indent=2))
(ROOT / "stress-traces.json").write_text(json.dumps(all_results, default=str))
result = dict(
    actual=actual,
    model_scope="Static frozen actual epoch-7 ladder, deliberately ignores earlier hourly exits/budget pauses/trailing shifts. Conditional stress test only; not the live strategy.",
    start=fmt(start),
    warning=fmt(warning),
    causal_exit=fmt(exit_time),
    qty_per_order=".015",
    seed_order_count=10,
    stop_low=epoch["stop_loss_low"],
    mark_stop_touched=False,
    source_hashes={
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in [
            ROOT / "ledgers-private.log",
            ROOT / "events-private.json",
            ROOT / "market-data-manifest.json",
            ROOT / "funding-2026-11.zip",
        ]
    },
)
(ROOT / "replay-proof.json").write_text(
    json.dumps(result, ensure_ascii=False, indent=2)
)
print(json.dumps(result, ensure_ascii=False, indent=2))
print("SELECTED_ROWS")
for r in summary:
    if r["slippage_bps"] == 0:
        print(r)
