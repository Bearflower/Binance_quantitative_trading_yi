# HRS evidence close release

This release overlays only `protection_observer.py` and `acceptance_report.py`
onto two independently pinned HRS images. `plan.json` is a reviewed production
snapshot; refresh its exact image, source, and production permission-manifest
pins before approving the release. It does not grant database permissions or
change business configuration except the reviewed 4–8 MiB protection source
budget. Release provenance variables and labels are updated to the new SHA.

CI runs matching tests on pull requests. To release, tag the reviewed main commit
as `codex/hrs-evidence-close-*` and dispatch this workflow on that tag with
`expected_sha` equal to the full commit SHA. The workflow rejects SHA mismatches
and commits outside main ancestry. Both matrix entries use the same GHCR HRS
repository with separate tags and digest artifacts.

Local preparation (from repository root):

```sh
python3 deployment/hrs-evidence-close/prepare.py
```

Required environment: `GITHUB_SHA`, `GITHUB_RUN_NUMBER`, `GITHUB_RUN_ID`, and
`GITHUB_RUN_ATTEMPT`. Output: `.hrs-evidence-build/{hrs,hrs-acceptance}/`.
Existing output directories are rejected.

Activation interface (CI transfers one bundle first):

```text
python3 deployment/hrs-evidence-close/activate.py SOURCE_SHA IMAGES_JSON RUN_NUMBER RUN_ID ATTEMPT
```

`IMAGES_JSON` has exactly `hrs` and `hrs-acceptance` keys, each an immutable
`ghcr.io/bearflower/trading-hrs@sha256:…` reference. Both candidates are created
without starting, then checked offline before either predecessor is stopped.
Commands, configuration snapshots, image identity, VERSION, running file hashes,
startup logs, permission audit results and rollback details are private evidence
under `/root/trading_system/.releases/hrs-evidence-close-SOURCE_SHA/`.
The production permission manifest is checked independently from the bundled
repository manifest and is never overwritten by this tool.

Existing SHA staging/evidence directories and candidate names are collisions,
not permission to overwrite prior evidence. Re-runs fail safely and require
review of the retained evidence. Failed candidates remain stopped with restart
disabled; verified predecessors or failed candidates are registered in the
existing inspection retirement inventory. Historical containers are not deleted.
No production backtests, compose-wide activation, database writes, risk unlocks,
or notifications are performed.

Each service also requires these reviewed runtime pins:

```json
{
  "runtime_fingerprint": "64-hex digest from runtime_fingerprint(docker_inspect)",
  "readonly_config_sha256": {
    "/absolute/host/read-only-config-source": "64-hex digest"
  }
}
```

Generate them with the read-only `runtime_fingerprint(old)` and
`config_mount_hashes(old)` functions exported by `activate.py`. Every read-only
bind or structured mount source is included. Files hash `file-v1\0` followed by
raw bytes. Directories hash `directory-v1\0` followed by a canonical sorted JSON
manifest (`sort_keys=True`, separators `(',', ':')`), listing relative paths,
entry types, and file SHA256 values. Symlinks and nonregular entries are rejected.
Writable data contents are excluded. `memory`, `command`, and exact existing
budget-key presence/values in `current_budget_env` are also enforced.

The runtime and read-only content pins are checked immediately before candidate
creation, before activation of either service, and immediately before each old
instance is stopped. Protected services retain the complete running set,
identity, image, runtime configuration, start time, OOM flag, and restart count.

Rollback isolates each cleanup/restoration step. It only enables/restarts an old
instance after confirming its successor is stopped and has restart disabled.
A stopped candidate whose name cannot be moved does not prevent attempts to
restore the old restart policy and start the old ID; incomplete name restoration
is still a hard failure. Unknown candidate state blocks restoration of that old
writer. Old health, original runtime/restart policy, restart count and business
logs receive bounded verification and private evidence. Any failed rollback
step or retirement-inventory failure is reported as a hard failure.

Rollback also checks the reviewed read-only source hashes before restoring an old
instance's automatic restart policy or starting it. Changed or unreadable shared
configuration blocks both actions and produces a hard failure; sources are never
overwritten. Candidate cleanup and old-name restoration still run independently.
After an allowed restoration, health verification checks those hashes again.
