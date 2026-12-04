"""Reuse the reviewed staged activation/rollback driver with a closed reader scope."""
import importlib.util
from pathlib import Path
import json
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    prepare = load('trial_activity_prepare', ROOT / 'deployment/trial-activity/prepare.py')
    plan = json.loads((ROOT / 'deployment/trial-activity/plan.json').read_text())
    prepare.validate(plan)
    driver = load('trial_activity_driver', ROOT / 'deployment/ai-tuner-risk-alerts/activate.py')
    original = driver.verify_predecessor
    def verify_predecessor(old, spec):
        driver.require(old['Id'] == spec['container_id'], 'reviewed predecessor container changed')
        original(old, spec)
    def verify_business(row, state):
        current = driver.inspect(row['new_id'])
        result = driver.run('docker', 'logs', '--since', current['State']['StartedAt'], row['new_id'])
        driver.require(bool(result.strip()), 'new instance has no business logs')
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
    driver.verify_business = verify_business
    driver.main()


if __name__ == '__main__':
    main()
