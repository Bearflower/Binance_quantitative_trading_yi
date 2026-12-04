"""Reuse the reviewed staged activation/rollback driver with a closed reader scope."""
import importlib.util
from pathlib import Path
import json
import sys
import subprocess
import time
import os
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def verify_business(driver, row, state):
    current = driver.inspect(row['new_id'])
    result = subprocess.run(['docker', 'logs', '--since', current['State']['StartedAt'], row['new_id']],
                            text=True, capture_output=True, timeout=30, check=True)
    driver.require(bool((result.stdout + '\n' + result.stderr).strip()), 'new instance has no business logs')


def activate_when_available(activate, state, *, timeout=600):
    """Queue only a proven pre-activation lock failure; never replay a mutation."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return activate()
        except BlockingIOError:
            # The reused driver writes protected/predecessor evidence after
            # acquiring all deployment locks. Anything present means this is
            # not a safe pre-activation retry, including rollback evidence.
            if not state.is_dir() or any(state.iterdir()):
                raise
            log = state.with_name(state.name + '-lock-waits.jsonl')
            with log.open('a') as handle:
                os.chmod(log, 0o600)
                handle.write(json.dumps(dict(reason='lock_busy_before_activation',
                                             at=datetime.now(timezone.utc).isoformat())) + '\n')
                handle.flush()
                os.fsync(handle.fileno())
            state.rmdir()  # only our verified-empty attempt; reason is durable
            if time.monotonic() >= deadline:
                raise TimeoutError('deployment_lock_wait_expired') from None
            time.sleep(5)


def main():
    prepare = load('trial_activity_prepare', ROOT / 'deployment/trial-activity/prepare.py')
    plan = json.loads((ROOT / 'deployment/trial-activity/plan.json').read_text())
    prepare.validate(plan)
    driver = load('trial_activity_driver', ROOT / 'deployment/ai-tuner-risk-alerts/activate.py')
    original = driver.verify_predecessor
    def verify_predecessor(old, spec):
        driver.require(old['Id'] == spec['container_id'], 'reviewed predecessor container changed')
        original(old, spec)
    driver.PLAN_RELATIVE = 'deployment/trial-activity/plan.json'
    driver.STATE_PREFIX = 'trial-activity-'
    def source_path(spec, path):
        driver.require(path == prepare.FILE, 'unexpected source path')
        candidate = ROOT / 'release-candidates' / (spec['name'] + '.py')
        import hashlib
        driver.require(hashlib.sha256(candidate.read_bytes()).hexdigest() == spec['after_sha256'], 'candidate artifact hash mismatch')
        return candidate
    driver.source_path = source_path
    driver.verify_predecessor = verify_predecessor
    driver.verify_business = lambda row, state: verify_business(driver, row, state)
    state = driver.ROOT / ".releases" / (driver.STATE_PREFIX + sys.argv[1])
    activate_when_available(driver.main, state)


if __name__ == '__main__':
    main()
