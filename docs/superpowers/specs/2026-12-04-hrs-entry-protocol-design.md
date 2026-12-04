# HRS enforced entry protocol and continuous evidence

Scope follows the accepted 2026-11-18 evidence design and the user's instruction to complete continuous coverage. No policy relaxation, sizing change, automatic renewal or order generation is included.

## Existing evidence gap

Reservations and signed order observations persist today, but only manually reviewed November 19 scan intervals have protocol facts. Scan counts and empty positions cannot certify a complete day. The December 3 report remains an historical unknown unless independent original evidence becomes available; no backdating is permitted.

## Chosen design

1. Enforce HRS ordinary new-risk transport through a task-local, one-use receipt read from the immutable submitting intent. Bind account/client identity, symbol, side, quantity, type and limit price; release the context on every exit. A rejected/missing receipt never reaches HTTP. Read calls, cancellations and explicitly reduce-only/close-position protection remain usable without entry admission. Unsupported entry algorithms, batches and amendments are denied. Existing late policy authorization and unknown-order reconciliation remain in force.
2. Bind the receipt inside the existing reserved executor. Persist entry side in the immutable reservation geometry. A capture failure is marked as denied before transport using the existing submission-attempt bookkeeping; occupancy is not guessed away.
3. Publish version-2 protocol facts from a separate host auditor, never from trading_user. Register the reviewed code profile and initial signed pending-order baseline after actual guard deployment. A dedicated NOLOGIN reviewer role may append only protocol_window facts and read their inputs, using a host-only administrative connection followed by SET ROLE. Declare and audit every privilege in permissions.json.
4. The auditor verifies source fingerprints and managed Docker lifecycles, including retained predecessors, against the installed profile. Unknown/deleted producers, account-key mismatch, missing lifecycle evidence, unsafe mounts, failed DB capture audit or unreviewed execution code block publication. Host runtime inventory completeness is an explicit operational trust boundary, tied to the managed deployment/retirement registry, not inferred from absent signals. Interval certificates start after the installation anchor and end at observed facts; never in the future.
5. A v2 symbol scope is the complete set of durable HRS entry intents in the interval. The reader independently recomputes its count, digest and symbols from immutable facts and verifies the profile anchor and publisher. Empty intent scope is valid only under this enforced, reviewed transport contract. Carry-in orders, missing observations, unmatched account fills and all per-order fill coverage checks remain independently mandatory. Legacy protocol semantics remain unchanged.
6. Persist certificates in PostgreSQL, publisher profile/state outside containers, and raw/runtime receipt hashes in each certificate. Repeated runs are idempotent. Reboots, missing inputs and partial scans cannot manufacture zero activity. Future image changes with execution-profile drift cause a visible publication denial until reviewed; unchanged approved execution profiles can continue across rebuilds.

## Alternatives

Manual daily declarations perpetuate the missing-proof problem. Unrestricted runtime self-attestation would defeat role separation. Full native exchange exports can supplement historical reconstruction but do not establish the pre-submit protocol; they are not the ongoing certificate authority.

## Acceptance

- No untracked HRS entry write can reach a synthetic transport; exact submitted intent succeeds once.
- Wrong identity, side, size, price, type, account/client, child task, reused or expired context, absent/bad capture and missing audit fail closed.
- Existing stop-loss, take-profit, reduce-only close, cancellation and public reads remain usable under entry denial.
- Reviewer cannot insert intents/capture boundaries or mutate facts; business role cannot certify protocol.
- Bad profile, gap, source drift, orphan runtime, missing retained predecessor, pending legacy entry uncertainty and conflicting facts remain BLOCKED_DATA.
- An installed v2 interval with no intents and no other evidence gaps can prove zero; declaration alone cannot.
- Before deployment: matching tests/config checks and production ACL audit. After deployment: independent five layers, kline monitor, unchanged policies/capital, idempotent durable publication and real report-reader verification.
- Engineering completion is separate from the first complete future natural-day observation. Historical December 3 remains explicitly unknown.

## Review refinements before certification implementation

A clean container snapshot is NOT historical completeness. Add append-only runtime admissions, lifecycle events and exclusive boot claims. Every permitted reviewed producer must commit its one-process claim before new-risk eligibility. Copied slots cannot bootstrap a second process; a live process must reject a changed generation. Rearm requires a stopped predecessor with restart disabled. Gaps, unexpected restarts and unknown/deleted producers terminate the certified interval; no later clean snapshot may bridge them. Certificates are scoped to this explicit trusted managed-host/credential discipline, never advertised as independent full-account export proof.

The publisher takes the same account advisory fence (hashtextextended(account,7183)) as risk-intent writers, then establishes its read snapshot AFTER acquiring the lock. MAX(id) alone is not a committed horizon. Reader recomputation rejects input drift. Scope includes the full immutable HRS intent prefix and unresolved carry-ins, not only reservations created during the report window. Strict transport booleans and protective shapes are mandatory.

### Durable producer and transport attribution

Tables: runtime_admission (reviewer-only append, slot/generation/container/profile/credential/start binding); boot_claim (business append once per slot/generation, committed before eligibility); runtime_event (reviewer-only append); transport_receipt (business append once per client intent, immutable link to source fact and admitted boot). Prefix all names with trading.entry_protocol_. New admissions require a stopped, restart-disabled predecessor. No live process may follow a changed generation. Host observations do not constitute startup authority; the mandatory guard refuses new-risk transport without the committed runtime and receipt ledger. Reads/protection remain available. Approved managed-host/credential discipline is an explicit trust scope; arbitrary legacy/raw-credential code is not silently called covered.

Certificate version hrs_entry_protocol_v2: account_id, strategy_ids=['hrs'], capture_boundary_id, profile_hash, baseline_digest, trust_scope='managed_hrs_runtime_admission_v2', symbol_scope='captured_intent_prefix', start_ms,end_ms,cutoff_ms, horizon_method='account_advisory_7183', reviewed_by, all_entry_paths_before_submit=true,symbol_universe_complete=true, symbols, intent_count,intent_sha256, runtime_sha256, transport_count,transport_sha256, source_id. source_id is entry-protocol-v2:sha256: plus canonical SHA256 of payload excluding source_id. cutoff >= end + 120000ms and <= certificate observation. Initial anchor is prospective. Prefix membership uses immutable HRS intent+legacy facts visible by cutoff, including old carry-ins, not only created-in-window rows. Runtime prefix includes admissions/admitted_at, boots/claimed_at and events/observed_at plus immutable transport receipts/admitted_at. Reader independently recomputes all prefix digests and rejects negative continuity evidence overlapping the interval even if learned later. Empty intent scope requires the complete v2 admission/boot/transport/profile baseline contract; legacy empty universes remain invalid. Per-order signatures, quantities, fills, missing/unknown carry-ins and unmatched account facts still independently block completion.
