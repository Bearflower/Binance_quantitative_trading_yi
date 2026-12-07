"""Replace only market-cap and HRS after the verified December 7 release."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

BUNDLE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BUNDLE))


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, BUNDLE/path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def quote_rules():
    return load('deployment/daily-dec7/business.py', 'cap_followup_quote_rules')


def require(value, message):
    if not value:
        raise RuntimeError(message)


def verify_receipt(root, plan):
    previous = plan['predecessor_release']
    folder = root/'.releases'/('daily-dec7-' + previous)
    require(not (folder/'rollback.json').exists() and not (folder/'pre-rollback-verification.json').exists(), 'predecessor rolled back')
    raw = (folder/'verified.json').read_bytes()
    require(hashlib.sha256(raw).hexdigest() == plan['predecessor_receipt_sha256'], 'predecessor verified receipt drift')
    receipt = json.loads(raw)
    require(receipt.get('source') == previous, 'wrong predecessor release')
    entries = receipt.get('services', [])
    names = [r['name'] for r in entries]
    require(len(names) == 3 and set(names) == {'trading_system-market-cap', 'trading_system-grid-realtime', 'trading_system-hrs'}, 'predecessor three-service receipt incomplete')
    for spec in plan['services']:
        row = next(r for r in entries if r['name'] == spec['container'])
        require(row['new_id'] == spec['id'] and row['image'] == spec['base_image'], 'predecessor successor identity mismatch')
        expected = {**spec['guard_files'], **spec['files']}
        require(all(expected.get(p) == sha for p, sha in row['files'].items()), 'predecessor published source mismatch')
    return receipt


def configure_driver(driver, day5, plan, source):
    rules = quote_rules()
    state = driver.ROOT/'.releases'/('daily-dec7-cap-followup-' + source)
    driver.PLAN_RELATIVE = 'deployment/daily-dec7-cap-followup/plan.json'
    driver.STATE_PREFIX = 'daily-dec7-cap-followup-'
    original = driver.verify_predecessor

    def verify(old, spec):
        # Recheck the same verified predecessor while the base driver's three
        # deployment locks are held, before any target is stopped.
        verify_receipt(driver.ROOT, plan)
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
            return
        hrs = next(s for s in plan['services'] if s['name'] == 'hrs')
        before = driver.inspect(hrs['container'])
        driver.require(before['Id'] == hrs['id'] and before['State']['Running']
                       and before['State']['StartedAt'] == hrs['started_at'], 'original HRS consumer not running unchanged')
        code = """import asyncio,json,sys,time; from shared.market_cap_client import market_cap_from_env,SharedMarketCapClient
async def main():
 symbols=json.load(sys.stdin);client=market_cap_from_env();assert isinstance(client,SharedMarketCapClient)
 try:
  rows=await client.get_batch_market_caps_with_provenance(symbols)
  print(json.dumps(dict(rows={s:vars(p)for s,p in rows.items()},checked_at=time.time())))
 finally:await client.close()
asyncio.run(main())"""
        probe = plan['market_cap_probe']
        raw = json.loads(driver.run('docker', 'exec', '-i', hrs['id'], 'python', '-B', '-c', code,
                                    input_text=json.dumps(probe['symbols'])))
        after = driver.inspect(hrs['container'])
        driver.require(after['Id'] == hrs['id'] and after['State']['Running']
                       and after['State']['StartedAt'] == hrs['started_at'], 'original HRS changed during quote probe')
        registry = json.loads((BUNDLE/'services/market_cap/assets.json').read_text())
        proof = rules.verify_quotes(probe['symbols'], raw['rows'], registry, probe['required'],
                                    now=raw['checked_at'], max_age=probe['max_age_seconds'], minimum=probe['minimum'])
        proof.update(checked_at=raw['checked_at'], consumer_id=hrs['id'],
                     probe_type='real_public_quotes_through_unchanged_HRS_consumer', natural_hrs_scan=False)
        driver.write_private(state/'market-cap-business.json', proof)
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
        return day5.rollback(driver, rows, activated, state, source)
    driver.rollback_targets = rollback
    return driver


def main():
    source, images_json, number, run_id, attempt = sys.argv[1:]
    images = json.loads(images_json)
    require(set(images) == {'market-cap', 'hrs'}, 'exact two-service scope required')
    plan = json.loads((BUNDLE/'deployment/daily-dec7-cap-followup/plan.json').read_text())
    load('deployment/daily-dec7-cap-followup/prepare.py', 'cap_followup_prepare').validate_plan(plan)
    day5 = load('deployment/daily-dec5/activate.py', 'cap_followup_daily5')
    driver = configure_driver(day5.load_driver(), day5, plan, source)
    sys.argv = [sys.argv[0], source, images['market-cap'], images['hrs'], number, run_id, attempt]
    driver.main(images=images)


if __name__ == '__main__':
    main()
