from pathlib import Path
import sqlite3

import pytest
import yaml

from scripts.ops.four_strategy import candidate
from strategies.grid.realtime import queue_audit
from strategies.grid.realtime.reference_store import connect, ensure_schema


def test_candidate_checks_real_grid_and_bounds_swap():
    original = yaml.safe_load(Path('docker-compose.yml').read_text())
    svc = candidate(original, shared_egress=True)['services']['grid-realtime']
    assert svc['healthcheck']['test'] == [
        'CMD', 'python', '-IB', '/app/strategies/grid/realtime/runtime_health.py']
    assert svc['mem_limit'] == svc['memswap_limit'] == '320m'
    assert 'memswap_limit' not in original['services']['grid-realtime']


def test_liveness_requires_current_instance_and_recent_observation(tmp_path):
    from strategies.grid.realtime.runtime_health import healthy
    path = tmp_path / 'grid.sqlite3'
    assert not healthy(path, 5000) and not path.exists()
    db = connect(str(path), 1000)
    ensure_schema(db)
    a = queue_audit.QueueAudit(db, 'old', 1000)
    a.checkpoint(2000, 0, feed_healthy=True, storage_degraded=False)
    assert healthy(path, 7000)
    assert not healthy(path, 7001)
    assert not healthy(path, 1999)
    a.close(3000)
    assert not healthy(path, 3001)
    b = queue_audit.QueueAudit(db, 'new', 3100)
    assert not healthy(path, 3101)
    b.checkpoint(3200, 0, feed_healthy=True, storage_degraded=False)
    assert healthy(path, 3201)
    db.close()


@pytest.mark.parametrize('flag', ['audit_ok', 'feed_healthy', 'storage_degraded'])
def test_failed_evidence_is_unhealthy(tmp_path, flag):
    from strategies.grid.realtime.runtime_health import healthy
    path = tmp_path / 'grid.sqlite3'
    with sqlite3.connect(path) as db:
        ensure_schema(db)
        a = queue_audit.QueueAudit(db, 'live', 1000)
        flags = dict(audit_ok=True, feed_healthy=True, storage_degraded=False)
        flags[flag] = not flags[flag]
        a.checkpoint(2000, 0, **flags)
        assert not healthy(path, 2001)


def test_isolated_health_command_uses_actual_profile(tmp_path):
    import subprocess
    import sys
    from strategies.grid.realtime import runtime_health
    import time
    script = tmp_path / 'realtime/runtime_health.py'
    script.parent.mkdir()
    script.write_bytes(Path(runtime_health.__file__).read_bytes())
    path = tmp_path / 'grid.sqlite3'
    profile = yaml.safe_load(Path('strategies/grid/config.yaml').read_text())
    profile['realtime_alert']['storage']['path'] = str(path)
    (tmp_path / 'config.yaml').write_text(yaml.safe_dump(profile))
    cmd = [sys.executable, '-IB', str(script)]
    assert subprocess.run(cmd).returncode == 1
    assert not path.exists()
    db = connect(str(path), 1000)
    ensure_schema(db)
    stamp = time.time_ns() // 1_000_000
    q = queue_audit.QueueAudit(db, 'test', stamp)
    q.checkpoint(stamp, 0, feed_healthy=True, storage_degraded=False)
    assert subprocess.run(cmd).returncode == 0
    q.close(stamp + 1)
    assert subprocess.run(cmd).returncode == 1
    db.close()
