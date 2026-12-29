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

## 2026-12-13 本地观察快照

第一阶段在同一条 MVCC 语句中返回每个槽位、代次按事件时刻排序的最后一次存活记录，以及全部其他生命周期记录。事件时间相同时用 id 决定顺序。最大存活时刻足以回答最近何时存活、终止后是否有存活这两个问题。停机、缺失、来源拒绝、连续性缺口仍逐行读取。校验唯一哨兵、原始事件总数、非存活记录数、存活分组数与返回行身份，围栏内仍按原始总数检查迟交。健康或身份不合格后的首次恢复延长负证据到该健康点。随后可继续观察。

第二阶段完整输入、每次调用对最近证书的重新验算和第三阶段提交前校验保持原样。第一阶段的投影不进入签发摘要。此改动减少传输和 Python 物化，数据库计数、分组和第二阶段历史校验仍有随历史增长的成本。
