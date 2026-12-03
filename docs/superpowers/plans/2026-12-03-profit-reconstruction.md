# Profit Reconstruction Implementation Plan

> Execute inline using executing-plans; no delegation. User has approved the design in chat.

**Goal:** Restore conservative profit advice from reviewed net-asset originals without changing native anchors, historical losses or risk locks.
**Architecture:** Private SHA-pinned bundle → strict reconstruction reader → cashflow-adjusted interval assessment → existing profit consumer/outbox. Separate ATH key; preserve native path. Narrow immutable runtime overlays for actual AI/HRS production bases.
**Tech Stack:** Python Decimal, pytest, existing PostgreSQL read-only facts, Docker/GitHub Actions.

- [x] Inspect original closing fills, transferred SOL scope, classic-flat proof and live risk observation. Build private evidence bundle and verify source hashes. Reject unresolved position/cash bridge.
- [x] Add failing tests for interval carry loss, deposit/withdraw neutralization, realized-only cap, upper-peak handling, identity/hash/time/source corruption, stale/current income mismatch, and old native behavior.
- [x] Implement `ai_tuner/allocation/profit_reconstruction.py` strict bundle and observation assessment; never write raw anchors or risk tables.
- [x] Integrate opted-in reader into `profit_extraction_job.py`, precise labelled skip/advice, separate monotone reconstructed peak, current available cap. Run targeted and related regression.
- [ ] Prepare actual AI/HRS base-pinned release and runtime receipt read-only mount; verify no source drift, compile/tests/config/permissions. Commit/push only this change, CI build, five-layer deploy under global lock, verify new process business output and financial guards.
- [ ] Record exact SHA, CI run, evidence/MD5, receipt hash and remaining genuine research/risk conditions in report and handoff.

Validation before build:72 targeted passed including isolated PostgreSQL;2500 broad passed/135 environment-dependent skipped; production permissions1365objects zeroissues; independent reviewer approved source and release adapter. Private receiptSHA941da6c1384700acb66e57ef64b32d8b1eb4f6c768c6eccdf96035e529672854.
