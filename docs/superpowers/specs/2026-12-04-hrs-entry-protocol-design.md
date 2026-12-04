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
