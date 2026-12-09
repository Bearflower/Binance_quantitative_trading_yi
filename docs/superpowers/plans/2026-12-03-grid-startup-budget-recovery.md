# Grid startup and request recovery plan

Goal: preserve existing epoch and protected position across bounded temporary GET failures, without permitting unreconciled trading or hiding actual loss of visibility.

Approved scope: user requested completion of budget waits and startup WS/reconciliation handoff, tests then deployment.

- [ ] Reproduce pre-WS startup reconciliation and optional receipt quota competition in local tests.
- [ ] Separate continuous socket collection from trading-ready. Persist order messages before in-memory buffering. Keep socket during typed transient reconciliation retries; drain durable events after reconciliation. Actual disconnect/overflow remains strict. Updated 2026-12-09: an actual stream disconnect is not strict when local protection is verified and protection evidence plus the risk baseline are <=90s old within GRID_READ_STREAM_GRACE_SECONDS (default 15); it downgrades to PAUSE (ordinary orders cancelled, native stop and position kept). Overflow, unverifiable protection, stale evidence or risk baseline, and downtime beyond the grace remain strict.
- [ ] Start socket collection before first reconcile; gate service ticks until connection startup has completed its first attempt. Never mark ready before successful reconcile. Existing bounded read hold deadline and native-stop prerequisites remain.
- [ ] Admit recovery as a complete weighted batch, skip optional account receipts during startup/holds, and retain critical headroom in receipt reads. Keep local1200/IP1800 limits and hard Retry-After.
- [ ] Add bounded non-secret budget diagnostics; test transient failures, fills during bootstrap, restart persistence, queue overflow/disconnect, quota reservation, hard exits and two-check recovery.
- [ ] Review independently; full grid/dashboard tests, compile/diff/config checks, production PG permission audit. No server backtests.
- [ ] CI image build on exact live base, scoped compose rollout, five-layer plus original-epoch/fills/orders/protection business acceptance. Reject any unexpected technical exit, even if healthy.
- [ ] Record verified live reads/PG and evidence. Roll back on failure.
