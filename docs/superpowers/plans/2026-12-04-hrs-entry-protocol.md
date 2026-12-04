# HRS Entry Protocol Implementation Plan

> For agentic workers: use executing-plans for task-by-task execution and requesting-code-review before integration.

**Goal:** Make prospective HRS entry coverage verifiable and durable, preserving historical unknowns and all existing admission limits.

**Architecture:** A mandatory HRS transport receipt enforces capture; an independently privileged host publisher certifies reviewed runtime intervals; the report reader validates those certificates against immutable inputs.

**Tech Stack:** Python asyncio/ContextVar, PostgreSQL, Docker inspection, systemd/AI Tuner 07:35 integration, GitHub Actions/GHCR.

## Task 1: Enforced transport receipt
- [ ] Add failing tests in tests/test_strategies/test_hrs_entry_capture.py for identity, task ownership, one use, fail-before-HTTP and protection/read paths.
- [ ] Implement strategies/hrs/entry_capture.py; integrate strategies/hrs/api_client.py, executor.py and reservation side in strategy.py.
- [ ] Verify the existing production-policy/execution/API tests and real PostgreSQL intent integration locally.

## Task 2: Independent certificate contract
- [ ] Add pure certificate tests in tests/test_allocation_remediation/test_entry_protocol.py, including false-empty and carried orders.
- [ ] Implement ai_tuner/allocation/entry_protocol.py and conservative v2 integration into activity_evidence.py; preserve deployed reader optimizations when aligning source.
- [ ] Add isolated PostgreSQL reviewer-role tests; register ACLs and an additive migration. No runtime-role DDL or unregistered grants.

## Task 3: Durable publisher
- [ ] Add failure-first host auditor tests for installed profile, runtime lifecycle/source/account checks, pending-order baseline, watermark bounds, idempotence and restart persistence.
- [ ] Implement scripts/hrs_entry_protocol.py and a host timer integrated with existing daily 07:35 reporting. No local Codex automation and no new messages.
- [ ] Persist installation anchor only after deployed-source verification. Publish only intervals justified by reviewed runtime evidence.

## Task 4: Release and acceptance
- [ ] Independent review; static/config checks; relevant local DB tests and production ACL audit.
- [ ] Capture fresh exact production bases. Use immutable scoped CI overlays preserving all concurrent changes; global deployment lock queue and unchanged policy/capital checks.
- [ ] Merge, build, deploy and independently verify all five layers and kline services.
- [ ] Exercise signed baseline and idempotent publisher against production, verify DB survival and read actual v2 report inputs. Record the first eligible full natural-day boundary rather than claiming historical completion.
- [ ] Write docs/handoffs and retain CI/runtime/report evidence. Any unresolved source gap remains explicitly blocked.
