# Protected exchange read recovery implementation plan

Approved direction: user requested implementation after epoch16 investigation. No grid-rule, sizing, leverage or hard-risk changes.

Goal: classify only known transient GET failures, pause a protected active epoch without liquidating, recover the same epoch after two independent successful checks; preserve all confirmed danger exits.

Architecture: typed read-only exception at grid API boundary; propagate it past generic handlers; central service boundaries persist a protected hold and any interrupted raw event. A separate recovery module owns recent protection evidence, immutable 180s deadline and two-check recovery. Full reconcile records verified native close-all stop identity. A hard exit is persisted before its first awaited read so it cannot turn back into a hold.

- [ ] Read-only live account/order/stop proof; record current images and source hashes.
- [ ] Write failing GET-vs-POST and protected-hold/restart/recovery/hard-exit tests.
- [ ] Add read error classification, evidence/hold/event persistence, bounded recovery.
- [ ] Integrate engine, risk tracker, trailing propagation and service boundaries; no hidden false success.
- [ ] Run grid execution/dashboard regression suite, static/config/source checks and PG permission audit.
- [ ] CI build over exact live pinned images; preserve concurrent work and inspect compose identity uniqueness before mutation.
- [ ] Deploy only verified task changes; five-layer checks, real account reconciliation and PG projection proof.

Parameters: protection evidence <=90s old at first hold; first-failure deadline180s; >=5s between two full successful reconciliations, fresh risk ALLOW, stream ready, same epoch/journal digest. No active epoch cannot submit until a successful read but need not create an artificial liquidation. Unverified/expired/side-mismatched protection, unknown writes, confirmed foreign activity, invalid risk data, hard risk or expired hold retain the existing locked/exit paths. Raw interrupted events are persisted before returning, deduplicated and capped; replay before resume. Native stops remain unchanged during a read hold. Existing venue opening orders can still fill during API cooldown, so fills and stop direction must be checked.

Only read network timeouts/connection failures, explicit quota and server errors qualify. Authentication/validation errors and uncertain POST/DELETE never qualify. Retry-After and the existing budget remain authoritative. Health must expose deferred reads instead of calling them normal trading.

Review refinement: if user-stream fill visibility is unavailable, a protected hold additionally requires ZERO active ordinary orders. The current grid limits are not reduce-only; they can reopen exposure after the native close-all stop executes and expires, even when their initial sign envelope appears safe. Stream loss while an unsafe book exists persists a strict exit and attempts cleanup. Incomplete cumulative executions and uncertain order intents cannot prove coverage. A newly prepared reverse draft is discarded only when this call has not reached its POST.

Updated 2026-12-09: a stream disconnect no longer forces a strict exit when local protection is independently verified. While protection evidence and the risk baseline are <=90s old and downtime is within GRID_READ_STREAM_GRACE_SECONDS (default 15), the protected hold downgrades to PAUSE: cancel ordinary orders, keep the native stop, keep the position. LOCK with `exchange reads unavailable without verified protection` (READ_UNPROTECTED) and liquidation remain only for unverifiable protection, evidence or risk baseline older than 90s, or downtime beyond the grace. Every LOCK logs ERROR with predicate, kind, api_code, endpoint, http_status, stream_ready, collecting, downtime, active orders, position, evidence age and risk age; a PAUSE downgrade logs INFO.
