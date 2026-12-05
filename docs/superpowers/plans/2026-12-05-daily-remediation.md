# December5 inspection remediation

Isolated worktree based on current e8ad4331. Original dirty checkout untouched; no GUI/browser use.

## Findings
- Grid was independently fixed during this investigation by explicit user-authorized absolute15USDT daily/30USDT peak loss controls(e8ad4331,CI47520830945). Verified actualFLAT/ALLOW, nativeflat and no orders/stops. Discarded the unpublished standby-health prototype; no grid changes are included here.
- HRS source diagnostics/producer retirement were repaired byPR90(bbcaf5c5). A remaining exact source issue was captured: an equity snapshot asof12:49:57.780 committed12:51:30; at report12:52:19 the newest visible source was141s old, genuinely outside120s. Split stale/noncausal diagnostics; bounded new-snapshot retry only for stale, no age widening; cycle includes processingtime.
- HRS finances also had fills:FOXCONNUSDT because the rolling2day collector never proved newly observed symbols from classic cutoverNov25. A GET-only signed-ledger-verified backfill genuinely collected0old/3recent fills across2windows; cursor proof persisted. Never infer empty history from first trade/listing time.
- XAU changes exactly match approved UID release4a33ee71; current report normal with original6duplicates/6gaps retained. No XAUcode edits.

## Implementation and gates
- [x] Failing tests then collector bounded2historical windows/run; historicalfact discovery and pendingrotation; persistent actualexportercursor regression. Live collection continues while historical gaps remain explicit.
- [x] HRS strict120s unchanged;3attempt maximum; income .25/.75s and exact stale5/20s retries; noncausal/hash failures never retried. Safe host diagnostic allowlists aligned. Cadence subtracts processingtime.
- [x] Independent review and matching tests with isolated PostgreSQL:673passed10skipped before final additional rollback test;10release safety tests pass. FreshACL1371objects0issues.
- [x] Scoped release prepared for facts collector/HRS/acceptance plus2hostdiagnostics. Exact IDs/images/runtime/ROconfig/11HRSguardpins. Recheck collector idle immediatelybeforestop; preserve HRSboot identity on partialfailure and restore terminatedHRSimages in a fresh admitted process. Neverstarted own staging objects removed only with exactzero-start/finish/PID/restart proof retained and withoutvolumes; started predecessors retained.
- [ ] Immutable main/CI/GHCR publication, guarded production rollout, five-layer/source/native/own-generation verification and guardedhostinstallation.
- [ ] Refresh4affected reportsections plus logs; preserve remaining historical/financial/qualification gates and write completion handoff.
