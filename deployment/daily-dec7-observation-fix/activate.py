"""单 HRS 调用侧修复，旧负证据保留，真实只读报告纳入发布连续验收。"""
import hashlib
import fcntl
import importlib.util
import json
from pathlib import Path
import sys
import time

REPORTING_LOCK = Path('/run/lock/trading-morning-reporting.lock')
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
    folder = root/'.releases'/plan['predecessor_state']
    require(not any((folder/name).exists() for name in ('blocked.json','pre-failure-verification.json','rollback.json','pre-rollback-verification.json')), 'drawdown predecessor did not complete cleanly')
    raw = (folder/'verified.json').read_bytes()
    require(hashlib.sha256(raw).hexdigest() == plan['predecessor_receipt_sha256'], 'verified drawdown receipt drift')
    receipt = json.loads(raw)
    require(receipt.get('source_sha') == plan['predecessor_release'] and receipt.get('status') == 'active'
            and receipt.get('state') == str(folder) and len(receipt.get('containers', [])) == 20,
            'complete active twenty-consumer predecessor required')
    actual = []
    for name, expected in sorted(plan['predecessor_consumer_receipts'].items()):
        path = folder/name
        require(path.is_file() and not path.is_symlink(), 'consumer receipt type drift')
        data = path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == expected, 'consumer receipt digest drift')
        row = json.loads(data)
        require(dict(line.split('=',1) for line in row['version'].splitlines()) == plan['predecessor_ci'], 'foreign consumer CI identity drift')
        actual.append(dict(name=name.removesuffix('-verified.json'), id=row['container_id'], image=row['image'], started_at=row['started_at'], files=row['hashes']))
    require(actual == plan['predecessor_services'] and len({r['id'] for r in actual}) == 20
            and {r['id'] for r in actual} == set(receipt['containers']), 'complete foreign consumer identities changed')
    spec, = plan['services']
    row = next(r for r in actual if r['name'] == spec['container'])
    require(row['files'] == plan['foreign_changed_files'] and all(spec['guard_files'].get(p) == h for p,h in row['files'].items()), 'foreign HRS risk source preservation changed')
    verify_watermark_receipt(root, plan, row)
    return receipt


def verify_watermark_receipt(root, plan, predecessor):
    """旧二十服务收据不变，新三目标完整收据证明真实接替链。"""
    contract = plan['watermark_successor']
    documents = {}
    for name in ('activation', 'release'):
        path = root/contract[name+'_path']
        require(path.is_file() and not path.is_symlink(), 'watermark receipt type drift')
        raw = path.read_bytes()
        require(hashlib.sha256(raw).hexdigest() == contract[name+'_sha256'], 'watermark receipt digest drift')
        documents[name] = json.loads(raw)
    activation, release = documents['activation'], documents['release']
    require(activation['source'] == release['source'] == contract['source']
            and activation['status'] == 'complete' and release['deploy_id'] == contract['ci']['DEPLOY_ID'], 'watermark successor did not complete')
    require(len(activation['targets']) == len(release['targets']) == len(contract['targets']) == 3
            and {r['name'] for r in activation['targets']} == {r['name'] for r in release['targets']} == {'hrs','ai-tuner','execution-facts'}, 'complete three-target watermark receipt required')
    for target in contract['targets']:
        actual = next(r for r in activation['targets'] if r['name'] == target['name'])
        built = next(r for r in release['targets'] if r['name'] == target['name'])
        require(actual == dict(name=target['name'],new_id=target['id'],old_id=target['old_id'],image=target['image_id'],started=target['started_at'],phase='healthy'), 'watermark activated identity drift')
        require(built['container'] == target['container'] and built['image'] == target['image']
                and built['old_id'] == target['old_id'] and built['hashes'] == target['hashes']
                and built['source'] == contract['source'] and built['deploy_id'] == contract['ci']['DEPLOY_ID'], 'watermark build identity drift')
    spec, = plan['services']
    target = next(r for r in contract['targets'] if r['name'] == 'hrs')
    built = next(r for r in release['targets'] if r['name'] == 'hrs')
    require((target['old_id'],built['base']) == (predecessor['id'],predecessor['image'])
            and (target['id'],target['image'],target['started_at']) == (spec['id'],spec['base_image'],spec['started_at'])
            and target['hashes'] == plan['watermark_changed_files']
            and all(spec['guard_files'].get(p) == h for p,h in target['hashes'].items()), 'verified drawdown to watermark source chain drift')
    return activation


def verify_successor_runtimes(driver, plan):
    from scripts.deploy_full_regression import runtime_fingerprint
    for target in plan['watermark_successor']['targets']:
        current = driver.inspect(target['container'])
        require(current['Id'] == target['id'] and current['Image'] == target['image_id']
                and current['State']['StartedAt'] == target['started_at'] and current['State']['Running']
                and current['RestartCount'] == 0 and current['State']['Health']['Status'] == 'healthy'
                and runtime_fingerprint(current) == target['runtime_fingerprint'], 'watermark successor runtime drift')
        require(driver.sources(target['id'],target['hashes']) == target['hashes'], 'watermark successor source drift')
        version = dict(line.split('=',1) for line in driver.run('docker','exec',target['id'],'cat','/app/VERSION').splitlines())
        require(version == plan['watermark_successor']['ci'], 'watermark successor CI identity drift')


def run_observation(driver, state, index):
    ops_sha = hashlib.sha256((BUNDLE/'ai_tuner/ops/hrs_observation.py').read_bytes()).hexdigest()
    shim_sha = hashlib.sha256((BUNDLE/'deployment/daily-dec7-observation-fix/legacy_report_entry.py').read_bytes()).hexdigest()
    code = """import importlib.util,json,sys,datetime,hashlib
from pathlib import Path
sys.path.insert(0,'/root/trading_system')
spec=importlib.util.spec_from_file_location('release_observation_runner','/root/inspection/morning-reporting/runner.py')
runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
module=runner.configure_observation('hrs_observation')
assert hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()==OPS_SHA
folder=Path('/root/trading_system/.releases/hrs-mode-report/fba781ac7bdceae3834801ce0d92e7ad427ce157')
helper=folder/'release/hrs-observer/activate.py'
assert hashlib.sha256(helper.read_bytes()).hexdigest()==SHIM_SHA
now=datetime.datetime.now(datetime.timezone.utc)
start=(now-datetime.timedelta(days=7)).isoformat();end=now.isoformat()
def safe(report):
 assert isinstance(report,dict) and set(report['modes'])=={'standard','emm','semi_emm','lv_rm','unknown'}
 canonical=json.loads(module.output(['docker','exec','trading_system-hrs-acceptance','cat','/app/logs/hrs-acceptance.json']))
 assert canonical.get('account_id')=='default' and canonical.get('database_snapshot_coherent') is True
 text,issues=module.canonical_modes(report,canonical,datetime.datetime.now(datetime.timezone.utc))
 return dict(mode_count=5,canonical_guard_exercised=True,canonical_issue_count=len(issues),account_id=report['account_id'],
  generated_at=report['generated_at'],start_inclusive=report['start_inclusive'],end_exclusive=report['end_exclusive'],
  sealed_source_sha256=module.REPORT_PACKET_HASHES['mode_report.py'],report_runtime_id=module.REPORT_RUNTIME_ID,
  report_runtime_started_at=module.REPORT_RUNTIME_STARTED_AT,report_runtime_image=module.REPORT_RUNTIME_IMAGE)
daily=safe(module.read_mode_report(now))
legacy=safe(json.loads(module.output(['python3','-B',str(helper),str(folder),module.REPORT_PACKET_REVISION,
 '--report-start',start,'--report-end',end],timeout=135)))
assert legacy['start_inclusive']==start and legacy['end_exclusive']==end
print(json.dumps(dict(report='configured_and_official_readonly_mode_reports',daily=daily,legacy=legacy)))
""".replace('OPS_SHA', repr(ops_sha)).replace('SHIM_SHA', repr(shim_sha))
    proof = json.loads(driver.run('python3', '-B', '-c', code, timeout=240))
    require(proof.get('report') == 'configured_and_official_readonly_mode_reports' and all(
            proof.get(kind, {}).get('mode_count') == 5 and proof[kind].get('canonical_guard_exercised') is True
            for kind in ('daily', 'legacy')), 'configured or official readonly report evidence missing')
    driver.write_private(state/('observation-report-' + str(index) + '.json'), proof)


def protocol_check(driver, state, contract):
    proof = json.loads(driver.run('python3', '-B', str(BUNDLE/'deployment/daily-dec7-observation-fix/evidence.py'),
        input_text=json.dumps(dict(check='protocol', protocol=contract['protocol'])), timeout=60))
    require(proof['protocol']['profile_hash'] == contract['protocol']['profile_hash'], 'frozen profile readback drift')
    driver.write_private(state/'protocol-before.json', proof)


def generation_evidence(driver, ident, state, contract):
    proof = json.loads(driver.run('python3', '-B', str(BUNDLE/'deployment/daily-dec7-observation-fix/evidence.py'),
        input_text=json.dumps(dict(container_id=ident, protocol=contract['protocol'], risk_state=contract['risk_state'])), timeout=120))
    require(proof['certificate']['container_id'] == ident and proof['certificate']['profile_hash'] == contract['protocol']['profile_hash']
            and proof['equity']['allowed'] is contract['risk_state']['allowed'], 'new generation evidence identity drift')
    driver.write_private(state/'generation-settled-evidence.json', proof)
    return proof


def observe_generation(driver, ident, state, *, contract=None):
    """发布验收窗口内绑定同一新进程及代，负证据立即交给统一回退。"""
    require(len(ident) == 64 and all(c in '0123456789abcdef' for c in ident), 'invalid generation runtime identity')
    sql = """BEGIN READ ONLY;
SELECT json_build_object('generation',a.generation,'profile_hash',a.profile_hash,'slot',a.slot_id,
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
        if contract is not None:
            require(row['profile_hash'] == contract['protocol']['profile_hash'] and row['slot'] == contract['protocol']['slot'], 'new generation left frozen protocol')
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
            if contract is not None:
                evidence = generation_evidence(driver, ident, state, contract)
                require(evidence['certificate']['generation'] == row['generation'], 'certificate generation differs from observed boot')
                tail_raw = driver.run('docker', 'exec', '-i', 'trading_system-postgres', 'psql', '-XqAt', '-v', 'ON_ERROR_STOP=1',
                    '-U', 'trading_migration_admin', '-d', 'trading_platform', input_text=sql)
                tail = [json.loads(line) for line in tail_raw.splitlines() if line.startswith('{')]
                require(len(tail) == 1 and tail[0]['negative'] == 0 and tail[0]['boots'] == 1
                        and tail[0]['generation'] == row['generation'] and tail[0]['profile_hash'] == row['profile_hash']
                        and tail[0]['slot'] == row['slot'] and tail[0]['observed'] >= row['observed'], 'late HRS generation evidence drift')
                live = driver.inspect(ident)
                require(live['Id'] == ident and live['State']['StartedAt'] == boot and live['RestartCount'] == 0
                        and live['State']['Running'] and not live['State']['OOMKilled']
                        and live['State']['Health']['Status'] == 'healthy', 'HRS runtime changed during certificate verification')
                samples.append(dict(tail[0], elapsed_seconds=round(time.monotonic()-started, 3)))
            driver.write_private(state/'hrs-continuity-10min.json', dict(container_id=ident, started_at=boot,
                                 duration_seconds=elapsed, samples=samples, observation_reports=reports))
            return
        time.sleep(min(30, 600 - elapsed))


def verify_flat_image(driver, plan, source, image, ci_version):
    module = load('scripts/flatten_release_image.py', 'observation_flatten_bindings')
    folder = BUNDLE/'release-candidates'
    receipt = json.loads((folder/'hrs-flatten-receipt.json').read_text())
    proof = json.loads((folder/'hrs-flatten-proof.json').read_text())
    spec, = plan['services']
    expected = {p:hashlib.sha256((BUNDLE/p).read_bytes()).hexdigest() for p in spec['files']}
    module.validate_observation_receipt(receipt)
    require(receipt['source'] == source and receipt['base'] == spec['base_image'] and receipt['ci_version'] == ci_version
            and receipt['deploy_id'] == ci_version['DEPLOY_ID'] and receipt['hashes'] == expected
            and receipt['guards'] == spec['guard_files'], 'flat CI build receipt does not match reviewed source/base/guards')
    require(proof.get('profile') == 'daily-dec7-observation-fix' and image == proof.get('flat_repo_digest')
            and image != proof.get('parent_repo_digest') and proof.get('source') == source
            and proof.get('base_repo_digest') == spec['base_image']
            and proof.get('target_tag') == module.REPOSITORY+':daily-dec7-observation-fix-'+source+'-'+ci_version['BUILD_RUN_ID']+'-'+ci_version['BUILD_RUN_ATTEMPT']+'-hrs-flat',
            'activation must select the exact flattened CI successor')
    refs = {name:proof[name+'_repo_digest'] for name in ('parent','base','flat')}
    require(all(module.repo_digest(ref) for ref in refs.values()), 'immutable HRS flatten references required')
    inspected = {}
    for name, ref in refs.items():
        driver.run('docker','pull',ref,timeout=300)
        rows = json.loads(driver.run('docker','image','inspect',ref))
        require(len(rows) == 1, 'ambiguous flattened image metadata')
        inspected[name] = rows[0]
    module.validate_flatten_proof(proof, receipt, parent_inspect=inspected['parent'], base_inspect=inspected['base'],
                                 flat_inspect=inspected['flat'], profile='daily-dec7-observation-fix')
    return dict(source=source, profile=proof['profile'], base=refs['base'], parent=refs['parent'], image=refs['flat'],
                actual_daemon_image_ids={k:v['Id'] for k,v in inspected.items()}, flat_config_id=proof['flat_image_id'],
                parent_config_id=proof['parent_image_id'], base_config_id=proof['base_image_id'],
                tree_sha256=proof['tree_sha256'], flat_diff_id=proof['flat_diff_id'], deploy_id=proof['deploy_id'],
                source_hashes=proof['source_hashes'], preserved_guards_sha256=proof['preserved_guards_sha256'])


def configure_driver(driver, day5, plan, source, image, ci_version):
    rules = load('deployment/daily-dec7/business.py', 'observation_fix_mount_rules')
    state = driver.ROOT/'.releases'/('daily-dec7-observation-fix-' + source)
    driver.PLAN_RELATIVE = 'deployment/daily-dec7-observation-fix/plan.json'
    driver.STATE_PREFIX = 'daily-dec7-observation-fix-'
    host = load('deployment/daily-dec7-observation-fix/install_host.py', 'observation_fix_host')
    host_state = {}
    pin_rules = load('deployment/daily-dec7-observation-fix/pins.py', 'observation_pin_rules')
    continuation = {}
    original_stop = getattr(driver, 'before_stop', lambda row: None)
    def before_stop(row):
        pin_rules.freeze(driver.ROOT, plan['active_pin_contract'])
        protocol_check(driver, state, plan)
        if 'receipt' not in host_state:
            host_state['receipt'] = host.stage(BUNDLE, plan['host_diagnostics'], source, state)
            host.activate(host_state['receipt'])
            driver.write_private(state/'host-diagnostics.json', host_state['receipt'])
        original_stop(row)
    driver.before_stop = before_stop
    original = driver.verify_predecessor

    def verify(old, spec):
        # 在三把部署锁内复核完整历史 drawdown 与 watermark 接替凭据，再允许停止唯一 HRS 目标。
        pin_rules.freeze(driver.ROOT, plan['active_pin_contract'])
        verify_receipt(driver.ROOT, plan)
        verify_successor_runtimes(driver, plan)
        driver.write_private(state/'flatten-verification.json', verify_flat_image(driver, plan, source, image, ci_version))
        for name, prior in plan.get('protected_predecessors', {}).items():
            current = driver.inspect(name)
            require(current['Id'] == prior['id'] and current['State']['StartedAt'] == prior['started_at']
                    and current['Image'] == prior['image_id'] and current['State']['Running'], 'reviewed protected runtime changed')
            if prior.get('files'):
                require(driver.sources(prior['id'], prior['files']) == prior['files'], 'protected runtime source changed')
        day5.check_predecessor(old, spec)
        original(old, spec)
        driver.require(old['State']['StartedAt'] == spec['started_at'], 'predecessor process restarted')
        driver.require(driver.sources(old['Id'], spec['guard_files']) == spec['guard_files'], 'preserved predecessor source drift')
    driver.verify_predecessor = verify

    def candidate(body, old, spec, metadata, source):
        rules.verify_mounts(body, spec)
        continuation['proof'] = pin_rules.stage(driver, state, source, image, plan['active_pin_contract'])
        return body
    driver.prepare_candidate = candidate

    def business(row, state):
        spec = row['spec']
        driver.require(driver.sources(row['new_id'], spec['guard_files']) == spec['guard_files'], 'preserved runtime guard drift')
        if spec['name'] == 'hrs':
            day5.generation(driver, row['new_id'], state)
            observe_generation(driver, row['new_id'], state, contract=plan)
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
    def retire_with_pin(rows, state, success):
        result = retire(rows if success else [r for r in rows if not r.get('removed_unused_candidate')], state, success)
        if success:
            continuation['proof'].update(state=str(state), containers=[r['new_id'] for r in rows],
                protocol=dict(capture_boundary_id=plan['protocol']['boundary_id'], profile_hash=plan['protocol']['profile_hash'],
                              baseline_digest=plan['protocol']['baseline_digest'], slot=plan['protocol']['slot']),
                services=[dict(name=r['spec']['container'],id=r['new_id'],image=r['image'],started_at=r['started_at'],files=r['expected'],version=r['version']) for r in rows])
            pin_rules.commit(driver, continuation['proof'], plan['active_pin_contract'])
        return result
    driver.register_retirements = retire_with_pin
    def rollback(rows, activated, state, source):
        driver._rollback_rows = rows
        failures = []
        if 'proof' in continuation:
            try:
                pin_rules.rollback(driver, continuation['proof'], plan['active_pin_contract'])
            except Exception as exc:
                failures.append(dict(component='scoped-active-pin', error_type=type(exc).__name__, error=str(exc)))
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
    require(all(key in plan for key in ('active_pin_contract', 'protocol', 'risk_state')), 'actual foreign successor pins/profile/risk snapshot required before activation')
    load('deployment/daily-dec7-observation-fix/prepare.py', 'observation_fix_prepare').validate_plan(plan)
    day5 = load('deployment/daily-dec5/activate.py', 'observation_fix_daily5')
    ci_version = dict(GIT_SHA=source,DEPLOY_ID=f'{(int(number)<<8)|int(attempt):08X}',BUILD_RUN_ID=run_id,BUILD_RUN_ATTEMPT=attempt)
    driver = configure_driver(day5.load_driver(), day5, plan, source, images['hrs'], ci_version)
    sys.argv = [sys.argv[0], source, images['hrs'], images['hrs'], number, run_id, attempt]
    # 沿用晨报 runner 的顺序：先报表锁，再由 driver 取三把部署锁；覆盖完整验收及回退。
    with REPORTING_LOCK.open('a') as reporting_lock:
        fcntl.flock(reporting_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        driver.main(images=images)


if __name__ == '__main__':
    main()
