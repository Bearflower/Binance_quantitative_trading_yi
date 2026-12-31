# Locked-only release

This is a separate Compose project. Do not run a blanket compose up, down,
recreate or orphan cleanup. The executor keeps the canonical name
grid-custody-122 for host monitoring and the existing cold-start gate.
Only the verified gate may start it. The host release directory is
/var/lib/grid-locked157. The grid image is pinned by image ID and the
release binds the standalone execution/locked_resident.py read-only.
The mode has neither a trading database handle nor network access.
It delegates exclusive flock and heartbeat to the pinned v6 holder.
Signal and realtime run in private observation mode. They cannot publish
decisions to the live journal. The two snapshot readers in compose.json
are rollback reserves. Keep those reserves stopped while their business
counterparts are active. The local realtime reference is private and
never marks an external message SENT. NO_ACTIVE_REFERENCE is valid
only when the signal supplies no actionable numeric reference.

## Business roles

The release uses both compose.json and business.json. Inspect with
`docker compose --env-file business158/paths.env -f compose.json -f business.json --profile gate-only ps`.
Do not run a project-wide update. Stage credentials once with
`python3 -IB stage_business.py` in a protected directory. Never commit
the generated directory. Recheck the independent observer and account
binding. Verify every file mount including the WAL and SHM by inode after
startup and after a database reopen. Stop on replacement or ambiguity.
Only the notifier can update its notification DB. Both workers read
the execution DB read-only. The projector verifies existing rows and
inserts missing ones without rewriting history.

Before replacing a role verify ledger identity, receipts, backups, the
kernel lock, latest flat evidence and observer health. Check the release
manifest before running either worker with --check under the same mounts
and singleton lock as production. Check mode refuses any pending receipt
or missing PG row. Never send a probe through the live webhook.
Use one role at a time. Confirm the reserve stopped with restart disabled.
Verify business=true on a fresh pulse, no unknown deliveries and exact
projection counts. For rollback stop and fence that specific business
worker before bringing back its pinned snapshot reader. Keep live DBs,
WAL, receipts and unresolved delivery attempts intact. A snapshot reader
has no delivery or projection capability.

transfer.py.in is a site template. Replace each @...@ token only with
a separately approved 64-hex digest or container ID, and bind the rendered
file to the host release manifest. Never derive approvals from the process
being checked. resume_stream.py is pinned to this release and must be
reviewed again before any container recreation. Keep the recovery service
disabled for trading. The normal cold gate still requires an unowned lock.
The handoff callback is only used by the explicit guarded host controller.

The release directory contains a private inventory, frozen SQLite backups,
the site-specific transfer.py controller and release.sha256. Do not copy
the private inventory or credentials into Git. To inspect on the host run
sha256sum -c release.sha256 followed by python3 -IBu transfer.py check
inside the release directory. Check the independent custody watchdog,
real kernel lock owner and both ledger hashes. Recheck the read-only
account, orders, conditional orders, protection and exit history.
The extra grid-observe156-executor process is only the private stream
companion. Do not stop it as a duplicate order executor. Its boot unit
waits for the existing custody gate, checks the pinned container and
account, then uses an in-memory FIFO. It cannot restore a removed container.

For an approved rollback, require the same latest frozen-state comparison,
live flat checks and single ownership as forward. Run the site controller
with reverse only while all checks are valid and the reserve is stopped.
Check both new heartbeats, the kernel owner, alarm, current cursor, pending
IDs, daily and drawdown risk, and stream health again. The stream boot
unit pins the new holder and will deny automatic stream restoration under
the reserve. Revalidate it separately on rollback. Never reuse an old
gate, copy an old DB over live WAL, enable trading, or restart a second
holder. If the active owner is healthy and any check fails, leave it in
place. On a failed start with a free lock, the controller attempts a cold
gate for the original locked-only holder. A running but unverified candidate
requires inspection, not automatic removal.

Render resume_stream.py.in as resume_stream.py with the same approved
NEW_ID and the independently pinned STREAM_ID. Install observe.py at
the stream companion path /var/lib/grid-observe156/observe.py, only
with the executor argument. Maintain separate manifests for both paths.
For compose staging, copy strategies/grid/execution/locked_resident.py
and deployment/grid-custody/issue_gate.py into the host release directory.
Access to the private state, the existing holder/watch implementation
and the independent observer must be provisioned separately. These files
alone cannot authorize a cutover or enable trading.
