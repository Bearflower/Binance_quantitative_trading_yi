"""单 HRS 调用侧修复，旧负证据保留，真实只读报告纳入发布连续验收。"""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time

BUNDLE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BUNDLE))


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, BUNDLE/path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    return module


def require(value, message):
    if not value:
        raise RuntimeError(message)


def verify_receipt(root, plan):
    folder = root/'.releases'/('daily-dec7-cap-followup-' + plan['predecessor_release'])
    require(not (folder/'rollback.json').exists() and not (folder/'pre-rollback-verification.json').exists(), 'predecessor rolled back')
    raw = (folder/'verified.json').read_bytes()
    require(hashlib.sha256(raw).hexdigest() == plan['predecessor_receipt_sha256'], 'verified f7 receipt drift')
    receipt = json.loads(raw)
    require(receipt.get('source') == plan['predecessor_release'] and len(receipt.get('services', [])) == 2,
            'complete f7 predecessor receipt required')
    actual = [dict(name=r['name'], id=r['new_id'], image=r['image'], started_at=r['started_at'], files=r['files']) for r in receipt['services']]
    require(actual == plan['predecessor_services'], 'f7 predecessor identities or sources changed')
    for spec in plan['services']:
        row = next(r for r in receipt['services'] if r['name'] == spec['container'])
        require((row['new_id'], row['image'], row['started_at']) == (spec['id'], spec['base_image'], spec['started_at']),
                'HRS target is not the verified f7 predecessor')
        expected = {**spec['guard_files'], **spec['files']}
        require(all(expected.get(path) == sha for path, sha in row['files'].items()), 'published f7 HRS source drift')
    return receipt


def run_observation(driver, state, index):
    code = """import importlib.util,json,sys,datetime
sys.path.insert(0,'/root/trading_system')
spec=importlib.util.spec_from_file_location('release_observation_runner','/root/inspection/morning-reporting/runner.py')
runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
module=runner.configure_observation('hrs_observation')
report=module.read_mode_report(datetime.datetime.now(datetime.timezone.utc))
assert isinstance(report,dict) and set(report['modes'])=={'standard','emm','semi_emm','lv_rm','unknown'}
print(json.dumps(dict(ok=True,mode_count=len(report['modes']),report='configured_readonly_mode_report')))
"""
    proof = json.loads(driver.run('python3', '-B', '-c', code, timeout=120))
    require(proof == dict(ok=True, mode_count=5, report='configured_readonly_mode_report'), 'configured readonly observation report failed')
    driver.write_private(state/('observation-report-' + str(index) + '.json'), proof)

def observe_generation(driver, ident, state):
    """发布验收窗口内绑定同一新进程及代，负证据立即交给统一回退。"""
    require(len(ident) == 64 and all(c in '0123456789abcdef' for c in ident), 'invalid generation runtime identity')
    sql = """BEGIN READ ONLY;
SELECT json_build_object('generation',a.generation,'profile_hash',a.profile_hash,
 'boots',(SELECT count(*) FROM trading.entry_protocol_boot_claim b WHERE b.account_id=a.account_id AND b.slot_id=a.slot_id AND b.generation=a.generation),
 'event_time',(SELECT max(e.event_time) FROM trading.entry_protocol_runtime_event e WHERE e.account_id=a.account_id AND e.slot_id=a.slot_id AND e.generation=a.generation AND kind='observed'),
 'observed',(SELECT count(*) FROM trading.entry_protocol_runtime_event e WHERE e.account_id=a.account_id AND e.slot_id=a.slot_id AND e.generation=a.generation AND kind='observed'),
 'negative',(SELECT count(*) FROM trading.entry_protocol_runtime_event e WHERE e.account_id=a.account_id AND e.slot_id=a.slot_id AND e.generation=a.generation AND kind IN('missing','source_denied','continuity_gap')))
FROM trading.entry_protocol_runtime_admission a WHERE a.container_id='""" + ident + "' AND a.account_id='default'; COMMIT;"
    started = time.monotonic()
    initial = driver.inspect(ident)
    boot = initial['State']['StartedAt']
    samples = []
    last_progress = started
    reports = 0
    while True:
        if reports == 0 or (reports == 1 and time.monotonic() - started >= 300):
            run_observation(driver, state, reports + 1)
            reports += 1
        current = driver.inspect(ident)
        require(current['Id'] == ident and current['State']['StartedAt'] == boot
                and current['State']['Running'] and not current['State']['OOMKilled']
                and current['RestartCount'] == 0 and current['State']['Health']['Status'] == 'healthy',
                'new HRS runtime changed during continuity hold')
        raw = driver.run('docker', 'exec', '-i', 'trading_system-postgres', 'psql', '-XqAt',
                         '-v', 'ON_ERROR_STOP=1', '-U', 'trading_migration_admin', '-d', 'trading_platform', input_text=sql)
        rows = [json.loads(line) for line in raw.splitlines() if line.startswith('{')]
        require(len(rows) == 1, 'new HRS admission is not unique')
        row = rows[0]
        require(row['boots'] == 1 and row['negative'] == 0 and row['observed'] >= 2,
                'new HRS generation produced negative or missing continuity evidence')
        elapsed = time.monotonic() - started
        if not samples:
            last_progress = time.monotonic()
        if samples:
            require((row['generation'], row['profile_hash']) == (samples[0]['generation'], samples[0]['profile_hash'])
                    and row['observed'] >= samples[-1]['observed'], 'new HRS generation changed or observations regressed')
            if row['observed'] > samples[-1]['observed']:
                last_progress = time.monotonic()
            require(time.monotonic() - last_progress < 90, 'new HRS observations stalled for acceptance window')
        samples.append(dict(row, elapsed_seconds=round(elapsed, 3)))
        if elapsed >= 600:
            require(row['observed'] > samples[0]['observed'], 'new HRS observations did not advance')
            driver.write_private(state/'hrs-continuity-10min.json', dict(container_id=ident, started_at=boot,
                                 duration_seconds=elapsed, samples=samples, observation_reports=reports))
            return
        time.sleep(min(30, 600 - elapsed))


def configure_driver(driver, day5, plan, source):
    rules = load('deployment/daily-dec7/business.py', 'observation_fix_mount_rules')
    state = driver.ROOT/'.releases'/('daily-dec7-observation-fix-' + source)
    driver.PLAN_RELATIVE = 'deployment/daily-dec7-observation-fix/plan.json'
    driver.STATE_PREFIX = 'daily-dec7-observation-fix-'
    host = load('deployment/daily-dec7-observation-fix/install_host.py', 'observation_fix_host')
    host_state = {}
    original_stop = getattr(driver, 'before_stop', lambda row: None)
    def before_stop(row):
        if 'receipt' not in host_state:
            host_state['receipt'] = host.stage(BUNDLE, plan['host_diagnostics'], source, state)
            host.activate(host_state['receipt'])
            driver.write_private(state/'host-diagnostics.json', host_state['receipt'])
        original_stop(row)
    driver.before_stop = before_stop
    original = driver.verify_predecessor

    def verify(old, spec):
        # 在三把部署锁内复核完整 f7 发布凭据，再允许停止唯一 HRS 目标。
        verify_receipt(driver.ROOT, plan)
        for prior in plan['predecessor_services']:
            if prior['name'] != spec['container']:
                current = driver.inspect(prior['name'])
                require(current['Id'] == prior['id'] and current['State']['StartedAt'] == prior['started_at'] and current['State']['Running'], 'protected f7 market-cap predecessor changed')
        day5.check_predecessor(old, spec)
        original(old, spec)
        driver.require(old['State']['StartedAt'] == spec['started_at'], 'predecessor process restarted')
        driver.require(driver.sources(old['Id'], spec['guard_files']) == spec['guard_files'], 'preserved predecessor source drift')
    driver.verify_predecessor = verify

    def candidate(body, old, spec, metadata, source):
        rules.verify_mounts(body, spec)
        return body
    driver.prepare_candidate = candidate

    def business(row, state):
        spec = row['spec']
        driver.require(driver.sources(row['new_id'], spec['guard_files']) == spec['guard_files'], 'preserved runtime guard drift')
        if spec['name'] == 'hrs':
            day5.generation(driver, row['new_id'], state)
            observe_generation(driver, row['new_id'], state)
            return
    driver.verify_business = business

    original_registry = driver.registry_check
    def registry(value):
        for row in getattr(driver, '_rollback_rows', []):
            if row.get('rollback_replacement') and not any(e['id'] == row['old']['Id'] for e in value['entries']):
                sys.path.insert(0, '/root/inspection')
                from inspection_container_inventory import lifecycle_entry
                value['entries'].append(lifecycle_entry(driver.inspect(row['old']['Id']), successor=row['spec']['container'],
                    lifecycle='retired', reason='原镜像已由新启动身份恢复，原 boot 历史保留', evidence=str(state/'rollback.json')))
        return original_registry(value)
    driver.registry_check = registry
    retire = driver.register_retirements
    driver.register_retirements = lambda rows, state, success: retire(
        rows if success else [r for r in rows if not r.get('removed_unused_candidate')], state, success)
    def rollback(rows, activated, state, source):
        driver._rollback_rows = rows
        failures = []
        if 'receipt' in host_state:
            try:
                host.rollback(host_state['receipt'])
            except Exception as exc:
                failures.append(dict(component='host-diagnostics', error_type=type(exc).__name__, error=str(exc)))
        failures.extend(day5.rollback(driver, rows, activated, state, source))
        return failures
    driver.rollback_targets = rollback
    return driver


def main():
    source, images_json, number, run_id, attempt = sys.argv[1:]
    images = json.loads(images_json)
    require(set(images) == {'hrs'}, 'exact single HRS scope required')
    plan = json.loads((BUNDLE/'deployment/daily-dec7-observation-fix/plan.json').read_text())
    load('deployment/daily-dec7-observation-fix/prepare.py', 'observation_fix_prepare').validate_plan(plan)
    day5 = load('deployment/daily-dec5/activate.py', 'observation_fix_daily5')
    driver = configure_driver(day5.load_driver(), day5, plan, source)
    sys.argv = [sys.argv[0], source, images['hrs'], images['hrs'], number, run_id, attempt]
    driver.main(images=images)


if __name__ == '__main__':
    main()
