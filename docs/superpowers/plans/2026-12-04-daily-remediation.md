# Dec 4 daily inspection remediation

The user requested fixing the attached Dec4 report. Preserve real trading/risk history; background-only GUI restriction applies, and no browser operation is needed. Original dirty workspace untouched; isolated codex/daily-remediation-20261204.

- [x] Read original report, independently inspect live services, journal policy and exact order/flat evidence.
- [x] Identify ghost aggressive ETH reservation: native LIMIT FILLED, exact client/qty match, symbol/account flat and no orders/algos. Existing RiskPolicyStore.reconcile already proves safe release but is invoked only on prospective entry; protective recovery skips flat reservations.
- [x] Identify journal alert fixed3GiB inconsistent with persistent8GiB/21day policy and5GiB free floor. Preserve all logs, evaluate actual configured budget, explicitly report remaining14day accumulation dates.
- [x] Identify misleading HRS4/5 label combining financially RECONCILED and engineeringREADY. Keep fixed first5 unchanged, show financial and engineering separately and identify real protection failure.
- [x] Identify old research mode reader not consuming official proven finances; use exact lifecycle identity join to current authoritative report, no new PNL method or zero-fill unknowns.
- [x] Observe transient IncomeIntegrityBlocked during two-phase writer at report boundary; zero durable pending/conflicted rows and fresh actualgate ready. Retry only that transient condition using NEW read-only snapshots; retain fail-closed output for real unresolved attempts and all other errors.
- [x] Add failing tests, implement periodic GET-only flat reservation reconciliation, authoritative research lifecycle projection and clear report statuses; preserve risk gates and sample criteria.
- [x] Apply exact existing reconciler under its original account lock after fresh native proof; preserve audit/native facts, no order writes.
- [ ] Test matching suites, real PostgreSQL where relevant, static/config/source-sync checks if needed, production permission audit. Independent code review.
- [ ] Scope build to aggressive strategy + HRS + acceptance reporter; host reporters installed with source/hash/rollback guards. Preserve all currently deployed overlays and ROI receipt pins. Publish main→CI→GHCR only reviewed files; deployment global locks and five-layer verification incl kline-monitor.
- [ ] Re-run actual read-only reports, verify no ghost reservations, policy-based log status, canonical grouped net and unchanged genuine PEPE/P1-gap/risk-lock/holdout failures. Save evidence and handoff.

Validation: 131 matching tests passed with isolated local PostgreSQL; another3 release behavior tests passed. Permission audit1365objects0issues. Exact native order reconciled using unchangedRiskPolicyStore+GET-onlyclient; unreleased0 andHRSdrawdownlatch unchanged. Independent review cleared blockers; freshness follows900secondcadence with20minthreshold. Preserved production-only host heartbeat/inventory andpermit progress code when merging hostfiles.
