"""Read the shadow ledger inside its container and emit an aggregate snapshot."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
import sqlite3
import sys
from pathlib import Path

VARIANTS = ("btc_eth", "btc_eth_aggressive")
BASE_ARMS = ("trend", "mean_reversion", "trend_fibonacci", "trend_ordinary")
OVERHEAT_ARMS = ("overheat_baseline", "overheat_filter")
START = datetime(2026, 11, 23, 6)
HOUR = timedelta(hours=1)

BEIJING = timezone(timedelta(hours=8))


def settlements(series):
    equity = peak = drawdown = 0.0
    for gain in series:
        equity += gain
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    return dict(closed=len(series), wins=sum(x > 0 for x in series),
                net_r=round(equity, 6) if series else None,
                mean_r=round(equity / len(series), 6) if series else None,
                closed_sequence_drawdown_r=round(drawdown, 6))


def summarize(rows, checked_at, retired_at=None):
    today = checked_at.astimezone(BEIJING).date()
    yesterday = today - timedelta(days=1)
    # 12b(c) 修正：仅按显式退役生效时间排除退役后的新增缺口。
    # retired_at 为退役生效时间（带时区或 ISO 字符串，naive 按 UTC）；
    # expected 取严格早于该生效时间的最后一个完整小时 slot。
    # 退役前的历史缺口（含退役前账本尾部缺失）仍纳入 missing 扫描并如实报告。
    retired_effective = None
    if retired_at is not None:
        retired_effective = (
            datetime.fromisoformat(retired_at.replace("Z", "+00:00"))
            if isinstance(retired_at, str) else retired_at
        )
        if retired_effective.tzinfo is None:
            retired_effective = retired_effective.replace(tzinfo=timezone.utc)
        else:
            retired_effective = retired_effective.astimezone(timezone.utc)
        expected = (retired_effective - timedelta(microseconds=1)).replace(
            minute=0, second=0, microsecond=0, tzinfo=None,
        )
    else:
        expected = (checked_at.astimezone(timezone.utc) - timedelta(minutes=10)).replace(
            minute=0, second=0, microsecond=0, tzinfo=None,
        )
    slots = []
    complete_slots = []
    states = Counter()
    rejects = Counter()
    candidates = Counter()
    returns = defaultdict(list)
    entry_gaps = Counter()
    alignment = Counter()
    overheat_start = None
    overheat_hours = set()
    overheat_decisions = Counter()
    overheat_blocked_returns = []
    incomplete = []
    replayed = []
    last_state = None
    day_hours = defaultdict(set)
    day_returns = defaultdict(list)
    daily = dict(date=yesterday.isoformat(), covered_hours=0, trend_candidates=0,
                 reversion_closed=0, alignment_passed=0, alignment_blocked=0, bands=[0, 0])
    for stamp, row_state, payload in rows:
        last_state = None
        at = datetime.fromisoformat(stamp)
        slots.append(at)
        day = at.replace(tzinfo=timezone.utc).astimezone(BEIJING).date()
        records = json.loads(payload)
        if len(records) != 10 or len({(r["variant"], r["symbol"]) for r in records}) != 10:
            incomplete.append(stamp)
            continue
        if any(r.get("replay") is True for r in records):
            if not all(r.get("replay") is True for r in records):
                raise ValueError("同一小时回放标签不一致")
            replayed.append(stamp)
            continue
        last_state = row_state
        complete_slots.append(at)
        day_hours[day].add(at)
        aggressive = [r for r in records if r["variant"] == VARIANTS[1]]
        study = [r["overheat_study"] for r in aggressive if "overheat_study" in r]
        if study:
            starts = {r["start_utc"] for r in study}
            if len(study) != len(aggressive) or len(starts) != 1 or (overheat_start and overheat_start not in starts):
                raise ValueError("inconsistent overheat cohort")
            overheat_start = next(iter(starts))
            if at < datetime.fromisoformat(overheat_start):
                raise ValueError("overheat observation precedes cohort start")
            overheat_hours.add(at)
            overheat_decisions.update(r["blocked"] for r in study if r["blocked"] is not None)
        for record in records:
            variant = record["variant"]
            decision = record["candidate"]
            state = decision.get("market_state")
            states[variant, state] += 1
            if state == "STRONG_TREND" and (reason := decision.get("reject_reason")):
                rejects[variant, reason.split("(")[0]] += 1
            for arm in record["arms"]:
                candidates[variant, arm] += 1
                if day == yesterday and arm == "trend":
                    daily["trend_candidates"] += 1
                if day == yesterday and arm in ("trend_fibonacci", "trend_ordinary"):
                    daily["bands"][arm == "trend_ordinary"] += 1
            if variant == VARIANTS[1] and "mean_reversion" in record["arms"]:
                if record["alignment_passed"]:
                    alignment["allowed"] += 1
                    if day == yesterday:
                        daily["alignment_passed"] += 1
                else:
                    alignment[record["alignment_reason"] or "missing_reason"] += 1
                    if day == yesterday:
                        daily["alignment_blocked"] += 1
            for arm, exit in record["exits"].items():
                if exit.get("replay"):
                    continue
                # Both arms use the same set of complete hours from the study.
                if arm in OVERHEAT_ARMS and (not study or variant != VARIANTS[1]):
                    continue
                if exit["net_r"] is None:
                    entry_gaps[variant, arm] += 1
                elif math.isfinite(exit["net_r"]):
                    returns[variant, arm].append(exit["net_r"])
                    day_returns[day, variant, arm].append(exit["net_r"])
                    if arm == "overheat_baseline" and exit.get("overheat_blocked") is True:
                        overheat_blocked_returns.append(exit["net_r"])
                else:
                    raise ValueError("non-finite net R in shadow ledger")

    unique = set(slots)
    missing = []
    probe = START
    while probe <= expected:
        if probe not in unique and (
            retired_effective is not None or probe != expected or checked_at.minute >= 12
        ):
            missing.append(probe.isoformat())
        probe += HOUR

    daily["covered_hours"] = len(day_hours[yesterday])
    daily["reversion_by_variant"] = {}
    for variant in VARIANTS:
        settled = day_returns[yesterday, variant, "mean_reversion"]
        daily["reversion_closed"] += len(settled)
        daily["reversion_by_variant"][variant] = {
            "closed": len(settled), "net_r": round(sum(settled), 6) if settled else None,
        }
    recent_days = {d for d, hours in day_hours.items()
                   if today - timedelta(days=7) <= d < today and len(hours) == 24}
    state = json.loads(last_state)["positions"] if last_state else {}
    arms = []
    for variant in VARIANTS:
        for arm in (*BASE_ARMS, *(("mean_reversion_aligned",) if variant == VARIANTS[1] else ())):
            pnl = returns[variant, arm]
            series = [x for x in pnl if math.isfinite(x)]
            current = [value for key, value in state.items()
                       if key.startswith(variant + ":") and key.endswith(":" + arm)
                       and not any(v.get("replay") for v in value.values())]
            arms.append(dict(
                variant=variant, arm=arm, candidates=candidates[variant, arm],
                recent_closed=sum(len(day_returns[d, variant, arm]) for d in recent_days),
                **settlements(series),
                pending=sum("pending" in v for v in current),
                open=sum("position" in v for v in current),
                entry_gaps=entry_gaps[variant, arm],
            ))

    overheat = None
    if overheat_start:
        overheat = dict(start_utc=overheat_start, cutoff_utc=max(overheat_hours).isoformat(),
                        observed_hours=len(overheat_hours),
                        candidates=sum(overheat_decisions.values()), blocked=overheat_decisions[True],
                        blocked_closes=len(overheat_blocked_returns),
                        blocked_net_r=settlements(overheat_blocked_returns)["net_r"],
                        baseline=settlements(returns[VARIANTS[1], "overheat_baseline"]),
                        filter=settlements(returns[VARIANTS[1], "overheat_filter"]))
    return dict(
        overheat_study=overheat, as_of_day=today.isoformat(), daily=daily, recent_complete_days=len(recent_days),
        full_window=dict(start_utc=complete_slots[0].isoformat() if complete_slots else None,
                         cutoff_utc=complete_slots[-1].isoformat() if complete_slots else None),
        checked_at_utc=checked_at.isoformat(), first_utc=slots[0].isoformat() if slots else None,
        last_utc=slots[-1].isoformat() if slots else None, expected_latest_utc=expected.isoformat(),
        hours=len(slots), missing_count=len(missing), missing_hours_utc=missing[-48:],
        first_missing_utc=missing[0] if missing else None, replayed_hours=len(replayed),
        incomplete_hours_utc=incomplete, regimes=[(v, s, n) for (v, s), n in states.items()],
        trend_rejections=[(v, r, n) for (v, r), n in rejects.most_common()],
        arms=arms, alignment=dict(alignment),
        # 12b(c)：仅显式退役生效时置位；retired_at_utc 为退役生效时间（UTC ISO），
        # expected_latest_utc 为退役前最后一个应采集 slot。
        retired=retired_effective is not None,
        retired_at_utc=retired_effective.isoformat() if retired_effective else None,
    )


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ledger", type=Path)
    # 12b(c) 修正：--retired-at 为显式退役生效时间（ISO8601）；仅排除该时间之后的
    # 新增缺口，退役前缺口继续报告。不得以容器状态代替本参数。
    parser.add_argument("--retired-at")
    args = parser.parse_args()
    ledger = args.ledger.resolve()
    with sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True) as conn:
        rows = conn.execute("SELECT at, state, records FROM hours ORDER BY at")
        report = summarize(rows, datetime.now(timezone.utc), retired_at=args.retired_at)
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
