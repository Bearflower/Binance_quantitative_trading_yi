"""Read the latest grid observation without starting a feed or migrating the DB."""
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def healthy(path: Path, now_ms=None, *, silence_ms=5000) -> bool:
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
            row = db.execute("""
                SELECT c.observed_at_ms, c.audit_ok, c.feed_healthy, c.storage_degraded
                FROM queue_audit_checkpoint c
                WHERE c.instance_id = (
                    SELECT instance_id FROM queue_audit_instance
                    WHERE rowid = (SELECT MAX(rowid) FROM queue_audit_instance)
                      AND stopped_at_ms IS NULL
                )
                ORDER BY c.observed_at_ms DESC LIMIT 1
            """).fetchone()
    except (sqlite3.Error, OSError):
        return False
    if now_ms is None:
        now_ms = time.time_ns() // 1_000_000
    return bool(row and type(row[0]) is int and 0 <= now_ms - row[0] <= silence_ms
                and row[1:] == (1, 1, 0))


def main() -> int:
    import yaml
    config = Path(__file__).resolve().parents[1] / "config.yaml"
    profile = yaml.safe_load(config.read_text(encoding="utf-8"))["realtime_alert"]
    limit = profile["health"]["max_silence_seconds"] * 1000
    return 0 if healthy(Path(profile["storage"]["path"]), silence_ms=limit) else 1


if __name__ == "__main__":
    raise SystemExit(main())
