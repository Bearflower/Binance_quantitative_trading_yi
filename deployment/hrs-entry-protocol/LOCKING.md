# Account-fence contention repair, 2026-12-06

The publisher and HRS equity service share the account advisory fence (namespace
7183). PostgreSQL incident logs show a session-lock acquisition timeout. Local
replays of production evidence identified repeated inventory reconstruction and
certificate validation inside this fence. Increasing timeouts would leave the
underlying contention in place.

The publisher now uses three transactions:

1. Read the complete observation snapshot in one MVCC statement outside the
   account fence. Inside the first transaction, audit constraints and compare
   exact counts of boundaries, admissions and events. On drift, retry before
   inspecting Docker. Otherwise obtain a fresh database clock, observe the
   actual process lifecycle and commit its evidence.
2. Acquire the account fence and audit runtime and append-only constraints.
   Commit, then read one complete input snapshot in a single MVCC statement
   outside the fence before validating or building proofs.
3. Reacquire the same fence, repeat both audits, and compare the counts of all
   five input sets with the captured arrays. Insert only if every count matches.

The five sets are protocol facts (all five relevant kinds), admissions, boots,
lifecycle events and transports. These counts use the same account and kind
predicates as the snapshot, without a time cutoff. A late contrary observation
or an insert with a lower identifier therefore invalidates the candidate too.
Drift returns WAITING; it never publishes a proof for the old prefix. Matching
existing certificates are also validated outside the fence and rechecked before
returning UNCHANGED.

This relies on audited append-only tables and the managed writers holding the
same outer account fence through their actual commit. The legacy initializer is
permitted only before a protocol capture boundary exists. Arbitrary SQL writers
outside that contract are not supported. Real PostgreSQL tests cover each input
set, lower identifiers, contrary observations, writer blocking and immutable
UPDATE/DELETE/TRUNCATE protection. The count and audit queries still hold the
fence. Full JSON snapshot SQL and
decoding now run outside it as well; Docker observation and evidence appends
remain serialized inside the first transaction.

The automatic scheduling cursor fully validates the unique latest certificate
for the current eligible generation on every call. An invalid latest certificate
or ambiguous maximum end blocks publication; it never falls back to an older
one. Old certificates are not inputs to a new interval proof. Readers still
validate each requested historical interval independently, and the new proof
still receives every raw late negative observation. Selecting a cursor therefore
does not certify all earlier history. This avoids repeating an ever-growing
number of identical full-prefix replays every 30 seconds.

Equity validation builds one owned-fill replay context per invocation. It binds
to strict source types, the account, temporal parameters and Decimal settings,
then reuses only identical fill prefixes. No state survives the refresh. Decimal
quantum, boolean/integer collisions and daylight-saving folds have regression
coverage. The original public path and numerical bounds remain equivalent.

All original account locks, lock timeouts, admission guards, financial gates and
negative evidence remain in effect. Duplicate stopped observations may be
suppressed only after terminal-stop proof and complete descriptor equality;
historical rows are retained. A new process generation starts through ordinary
deployment, never by clearing a prior generation's denial.

Deployment pins actual predecessor images, container identities and file hashes.
HRS receives the four equity modules; the acceptance reporter retains its own
compatible helper versions. The host publisher must also be switched to the
reviewed release bundle, while leaving its 30-second timer unchanged. Container
rebuilds alone do not update that host process.
