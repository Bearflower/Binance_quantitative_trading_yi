"""Build complete PM account evidence for the pure risk guard."""

from shared import evidence_tap as tap
import json
from .read_recovery import ExchangeReadUnavailable
import os
from decimal import Decimal

from .classic_continuity import KEY, accounted_transfers
from .risk import (RiskAssessment, RiskEvidence, RiskStatus, assess_risk,
                   beijing_day, beijing_day_start_ms)


class RiskTracker:
    def __init__(self, store, exchange, limits):
        self.store = store
        self.exchange = exchange
        self.limits = limits

    async def assess(self, now_ms: int) -> RiskAssessment:
        day = beijing_day(now_ms)
        start_ms = beijing_day_start_ms(now_ms)
        try:
            account = await self.exchange.account_info()
            equity = Decimal(str(account["accountEquity"]))
            income = await self.exchange.income(start_ms, now_ms)
            if any((not isinstance(row, dict) or row.get("asset") != "USDT"
                    or not isinstance(row.get("time"), int)
                    or not start_ms <= row["time"] <= now_ms)
                   for row in income):
                raise ValueError("invalid income evidence")
            transfers = [row for row in income if row.get("incomeType") == "TRANSFER"]
            continuity = None
            if getattr(self.exchange, "pm", True) is False:
                row = self.store.conn.execute("SELECT value FROM schema_meta WHERE key=?", (KEY,)).fetchone()
                required_pin = os.getenv("GRID_CLASSIC_RISK_CONTINUITY_SHA256")
                if required_pin and not row:
                    raise ValueError("required classic continuity is missing")
                if row:
                    continuity = json.loads(row[0])
                    if required_pin and continuity["manifest_sha256"] != required_pin:
                        raise ValueError("wrong classic continuity manifest")
                    identity = self.store.conn.execute(
                        "SELECT value FROM schema_meta WHERE key='account_identity'").fetchone()
                    if not identity or identity[0] != continuity["identity"]:
                        raise ValueError("classic continuity belongs to another wallet")
                    transfers = accounted_transfers(continuity, day, transfers)
                # 只有明确的交易盈亏或成本可计入回撤。其它资金变动需人工核对。
                for row in income:
                    amount = Decimal(str(row["income"]))
                    if not amount.is_finite() or row.get("incomeType") not in (
                            "TRANSFER", "REALIZED_PNL", "FUNDING_FEE", "COMMISSION"):
                        raise ValueError("unverified classic income adjustment")
            else:
                # Operator-reviewed internal settlements are scoped to this account journal.
                if transfers and self.store.conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='reviewed_settlement'"
                ).fetchone():
                    def reviewed(row):
                        return self.store.conn.execute(
                            "SELECT 1 FROM reviewed_settlement WHERE tran_id=? AND event_ms=? "
                            "AND asset=? AND amount=?",
                            (str(row.get("tranId")), row["time"], row["asset"], str(row.get("income")))
                        ).fetchone() is not None
                    transfers = [row for row in transfers if not reviewed(row)]
                unverified = []
                for row in transfers:
                    confirmation = (await self.exchange.confirm_internal_settlement(row)
                                    if hasattr(self.exchange, "confirm_internal_settlement") else None)
                    if not isinstance(confirmation, dict):
                        unverified.append(row)
                        continue
                    self.store.conn.execute("""CREATE TABLE IF NOT EXISTS reviewed_settlement(
                        tran_id TEXT PRIMARY KEY,event_ms INTEGER,asset TEXT,amount TEXT,
                        reason TEXT,reviewed_ms INTEGER)""")
                    self.store.conn.execute("INSERT OR IGNORE INTO reviewed_settlement VALUES(?,?,?,?,?,?)",
                        (str(row["tranId"]), row["time"], row["asset"], str(row["income"]),
                         json.dumps({"source":"confirmed_same_account_margin_to_futures",
                                     "counterparty":confirmation},sort_keys=True), now_ms))
                transfers = unverified
            checkpoint = self.store.latest_equity_checkpoint(day)
            if checkpoint is None and continuity and day == continuity["day"]:
                verified = True
                baseline = Decimal(continuity["baseline"])
                peak = Decimal(continuity["peak"])
            elif checkpoint is None:
                positions = await self.exchange.position()
                flat = (len(positions) == 1 and
                        Decimal(str(positions[0]["positionAmt"])) == 0)
                # Midday bootstrap is permitted only for an unused, flat
                # subaccount. Around midnight a running executor can roll its
                # baseline from an immediate equity snapshot.
                verified = (not transfers and
                            (now_ms - start_ms <= 60_000 or (flat and not income)))
                baseline = equity if verified else None
                peak = equity if verified else None
            else:
                verified = bool(checkpoint["baseline_verified"])
                baseline = Decimal(checkpoint["baseline_equity"])
                peak = Decimal(checkpoint["peak_equity"])
            # v6：峰值口径按当前风险周期切分，不再使用全表历史峰值缓存。
            cycle = self.store.current_risk_cycle()
            if cycle is not None:
                # 新周期同日已有旧 checkpoint，其 peak_equity 仍可能是旧历史峰值，
                # 绝不可用于新周期峰值；只取 cycle.initial_peak 与该 cycle 内 checkpoints 的最大值。
                cycle_peak = self.store.risk_cycle_peak(cycle["id"])
                peak = Decimal(cycle["initial_peak_equity"])
                if cycle_peak is not None:
                    peak = max(peak, cycle_peak)
                # P0-1 双保险：新周期 peak 必须 >= 当日 baseline，否则下次 assess_risk
                # 会返回 UNKNOWN_LOCKED("peak_below_baseline") 导致永久死锁。
                # baseline 仅在有效 >0 时纳入，避免混入旧 checkpoint/continuity/全表历史峰值。
                if baseline is not None and baseline.is_finite() and baseline > 0:
                    peak = max(peak, baseline)
            else:
                # 继承首周期/旧库：保持既有口径——checkpoint peak + continuity peak
                # + 全表 baseline_verified=1 最大 peak_equity。
                if peak is not None and continuity:
                    peak = max(peak, Decimal(continuity["peak"]))
                historical_peak = self.store.conn.execute(
                    "SELECT peak_equity FROM equity_checkpoint WHERE baseline_verified=1 "
                    "ORDER BY CAST(peak_equity AS NUMERIC) DESC LIMIT 1"
                ).fetchone()
                if peak is not None and historical_peak is not None:
                    peak = max(peak, Decimal(historical_peak[0]))
            evidence = RiskEvidence(
                observed_at_ms=now_ms, baseline_day=day,
                baseline_equity_usdt=baseline, peak_equity_usdt=peak,
                equity_usdt=equity, baseline_verified=verified,
                income_complete=True, transfer_count=len(transfers),
                income_window_start_ms=start_ms, income_window_end_ms=now_ms,
            )
            result = assess_risk(evidence, self.limits)
            if result.status != RiskStatus.UNKNOWN_LOCKED:
                # 当日 baseline 仍按北京时间日从 equity_checkpoint 取，不因新周期重置放宽；
                # 新周期只把峰值口径重置为当前权益。cycle_id 随当前周期写入。
                self.store.record_equity_checkpoint(
                    day, baseline, equity, result.next_peak_equity_usdt,
                    now_ms, verified=True,
                    transfer_fingerprint=(continuity["manifest_sha256"] if continuity and day == continuity["day"] else "none"),
                    cycle_id=(cycle["id"] if cycle is not None else None))
                tap.grid_point(self.store,self.exchange,self.limits,evidence,result)
            return result
        except ExchangeReadUnavailable:
            raise
        except Exception:
            return RiskAssessment(RiskStatus.UNKNOWN_LOCKED,
                                  ("equity_or_income_evidence_unavailable",))
