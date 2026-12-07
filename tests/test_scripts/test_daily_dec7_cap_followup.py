"""后续发布保留全部候选与保护源码，并原子安装安全诊断。"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / 'deployment/daily-dec7-cap-followup'


def load(name):
    spec = importlib.util.spec_from_file_location('cap_followup_' + name, RELEASE / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plan():
    return json.loads((RELEASE / 'plan.json').read_text())


def test_plan_only_replaces_cap_then_hrs_and_preserves_previous_overlays():
    p = plan()
    load('prepare').validate_plan(p)
    assert [r['name'] for r in p['services']] == ['market-cap', 'hrs']
    assert set(p['services'][0]['files']) == {'services/market_cap/assets.json'}
    assert set(p['services'][1]['files']) == {'services/market_cap/assets.json', 'scripts/hrs_entry_protocol_host.py', 'scripts/hrs_entry_protocol_publish.py'}
    assert all(p['services'][1]['files'][path] is None for path in ('scripts/hrs_entry_protocol_host.py', 'scripts/hrs_entry_protocol_publish.py'))
    hrs = p['services'][1]
    assert len(hrs['guard_files']) == 27
    assert hrs['guard_files']['strategies/grid/realtime/main.py'] == '1f75e83d3b120e2d8db286c51e38f1f7c62c49d2208e37d5e4c602974f79717c'
    assert hrs['guard_files']['ai_tuner/ops/grid_shadow_check.py'] == '83f0600b54499c11c206b917eb968313e23adf69701a61757179ef2d6f979de6'
    baseline = json.loads((ROOT/'deployment/daily-dec7/plan.json').read_text())
    old_hrs = next(r for r in baseline['services'] if r['name'] == 'hrs')
    assert all(hrs['guard_files'][k] == v for k, v in old_hrs['guard_files'].items())
    assert hrs['readonly_files_sha256'] == old_hrs['readonly_files_sha256']


@pytest.mark.parametrize('mutation', ['reverse', 'extra', 'overlay', 'base', 'drop_symbol', 'drop_required'])
def test_prepare_rejects_widened_scope_or_weakened_probe(mutation):
    p = plan()
    if mutation == 'reverse': p['services'].reverse()
    elif mutation == 'extra': p['services'].append(copy.deepcopy(p['services'][0]))
    elif mutation == 'overlay': p['services'][1]['files']['strategies/hrs/main.py'] = 'a'*64
    elif mutation == 'base': p['services'][0]['base_image'] = 'ghcr.io/bearflower/trading-market-cap:latest'
    elif mutation == 'drop_symbol': p['market_cap_probe']['symbols'].remove('1000XECUSDT')
    else: p['market_cap_probe']['required'].remove('AVAAIUSDT')
    with pytest.raises(ValueError): load('prepare').validate_plan(p)


def test_prepare_cas_checks_guards_and_overlays_only_assets(tmp_path):
    p = plan()
    asset = tmp_path/'services/market_cap/assets.json'
    asset.parent.mkdir(parents=True)
    asset.write_text('{}\n')
    for name in ('hrs_entry_protocol_host.py', 'hrs_entry_protocol_publish.py'):
        script = tmp_path/'scripts'/name
        script.parent.mkdir(exist_ok=True)
        script.write_text('pass\n')
    env = dict(GITHUB_SHA='a'*40,GITHUB_RUN_NUMBER='2',GITHUB_RUN_ID='8',GITHUB_RUN_ATTEMPT='1')
    load('prepare').prepare(tmp_path,tmp_path/'build',p,env)
    hrs = p['services'][1]
    dockerfile = (tmp_path/'build/hrs/Dockerfile').read_text()
    assert dockerfile.splitlines()[0] == 'FROM '+hrs['base_image']
    for path, sha in {**hrs['guard_files'], **hrs['files']}.items():
        if sha is not None:
            assert 'sha256sum /app/'+path in dockerfile and sha in dockerfile
    copies = [line for line in dockerfile.splitlines() if line.startswith('COPY ')]
    assert copies == ['COPY '+p+' /app/'+p for p in hrs['files']] + ['COPY VERSION /app/VERSION']
    assert 'RUN test ! -e /app/scripts/hrs_entry_protocol_host.py' in dockerfile
    assert 'RUN test ! -e /app/scripts/hrs_entry_protocol_publish.py' in dockerfile
    expected = json.loads((tmp_path/'build/hrs/expected.json').read_text())
    assert set(expected) == set(hrs['files'])


def test_followup_predecessor_requires_exact_daily7_verified_receipt_and_no_rollback(tmp_path):
    p = plan()
    receipt = dict(source=p['predecessor_release'], services=[dict(name=s['container'],new_id=s['id'],image=s['base_image'],files=s['files']) for s in p['services']])
    receipt['services'].append(dict(name='trading_system-grid-realtime',new_id='c'*64,image='protected'))
    folder=tmp_path/'.releases'/('daily-dec7-'+p['predecessor_release'])
    folder.mkdir(parents=True)
    raw=json.dumps(receipt).encode()
    (folder/'verified.json').write_bytes(raw)
    p['predecessor_receipt_sha256']=hashlib.sha256(raw).hexdigest()
    activate=load('activate')
    activate.verify_receipt(tmp_path,p)
    (folder/'rollback.json').write_text('{}')
    with pytest.raises(RuntimeError): activate.verify_receipt(tmp_path,p)
    (folder/'rollback.json').unlink()
    (folder/'verified.json').write_text('{}')
    with pytest.raises(RuntimeError): activate.verify_receipt(tmp_path,p)


def test_probe_union_keeps_missing_denominator_and_requires_all_six_real():
    p=plan(); probe=p['market_cap_probe']; symbols=probe['symbols']
    assert len(symbols)==37 and len(probe['required'])==6
    registry={s:dict(cg_id=s)for s in symbols}
    rows={s:dict(value=1,source='cache_hit',provider='coingecko',provider_asset_id=s,is_proxy=False,
                 missing_reason=None,as_of=999,available_at=1000)for s in symbols}
    rules=load('activate').quote_rules()
    def verify():
        return rules.verify_quotes(symbols,rows,registry,probe['required'],now=1001,max_age=3600,minimum=.95)
    assert verify()['requested_count']==37
    for required in probe['required']:
        original=rows[required].copy(); rows[required]['provider_asset_id']='wrong'
        with pytest.raises(RuntimeError):verify()
        rows[required]=original
    optional=[s for s in symbols if s not in probe['required']]
    for s in optional[:2]: rows[s]['missing_reason']='unavailable'
    with pytest.raises(RuntimeError):verify()


@pytest.mark.parametrize('change',[dict(is_proxy=True),dict(as_of=1002),dict(available_at=998)])
def test_followup_reuses_causal_real_quote_rules(change):
    rules=load('activate').quote_rules()
    row=dict(value=1,source='cache_hit',provider='coingecko',provider_asset_id='asset',is_proxy=False,
             missing_reason=None,as_of=999,available_at=1000)
    row.update(change)
    with pytest.raises(RuntimeError):
        rules.verify_quotes(['S'],{'S':row},{'S':dict(cg_id='asset')},['S'],now=1001,max_age=3600,minimum=.95)


def test_driver_callbacks_keep_original_consumer_identity_and_generation_gate(tmp_path, monkeypatch):
    from types import SimpleNamespace
    activate=load('activate');p=plan();hrs=p['services'][1]
    proofs=[];generations=[];commands=[]
    current=dict(Id=hrs['id'],State=dict(Running=True,StartedAt=hrs['started_at']))
    symbols=p['market_cap_probe']['symbols']
    rows={s:dict(value=1,source='cache_hit',provider='coingecko',provider_asset_id=s,is_proxy=False,
                 missing_reason=None,as_of=999,available_at=1000)for s in symbols}
    registry={s:dict(cg_id=s)for s in symbols}
    target=tmp_path/'services/market_cap/assets.json';target.parent.mkdir(parents=True);target.write_text(json.dumps(registry))
    host_module = load('install_host')
    original_load = activate.load
    monkeypatch.setattr(activate, 'load', lambda path, name: host_module if path.endswith('install_host.py') else original_load(path, name))
    monkeypatch.setattr(activate,'BUNDLE',tmp_path)
    rules=importlib.util.spec_from_file_location('real_daily7_rules', ROOT/'deployment/daily-dec7/business.py')
    real=importlib.util.module_from_spec(rules);rules.loader.exec_module(real)
    monkeypatch.setattr(activate,'quote_rules',lambda:real)
    def run(*args,**kwargs):
        commands.append((args,kwargs))
        assert args[:4]==('docker','exec','-i',hrs['id'])
        assert json.loads(kwargs['input_text'])==symbols
        assert 'SharedMarketCapClient' in args[-1]
        return json.dumps(dict(rows=rows,checked_at=1001))
    driver=SimpleNamespace(ROOT=tmp_path,verify_predecessor=lambda *a:None,
        require=activate.require,sources=lambda ident,expected:expected,inspect=lambda ident:current,
        run=run,write_private=lambda path,proof:proofs.append((path,proof)),
        registry_check=lambda value:None,register_retirements=lambda *a:None)
    day5=SimpleNamespace(generation=lambda d,ident,state:generations.append(ident))
    monkeypatch.setattr(activate, 'observe_generation', lambda *a:None)
    activate.configure_driver(driver,day5,p,'d'*40)
    assert driver.STATE_PREFIX=='daily-dec7-cap-followup-'
    driver.verify_business(dict(spec=p['services'][0],new_id='b'*64),tmp_path)
    assert commands and proofs[-1][1]['requested_count']==37
    assert proofs[-1][1]['natural_hrs_scan']is False
    assert proofs[-1][1]['consumer_id']==hrs['id']
    driver.verify_business(dict(spec=hrs,new_id='c'*64),tmp_path)
    assert generations==['c'*64]
    current['State']['StartedAt']='restarted'
    with pytest.raises(RuntimeError):driver.verify_business(dict(spec=p['services'][0],new_id='b'*64),tmp_path)
    assert len(commands)==1


def test_activation_rejects_grid_before_loading_any_driver(monkeypatch):
    activate=load('activate')
    monkeypatch.setattr(activate.sys,'argv',['activate.py','d'*40,json.dumps(dict(hrs='x',**{'market-cap':'y','grid-realtime':'z'})),'1','2','1'])
    with pytest.raises(RuntimeError,match='exact two-service'):
        activate.main()


def test_host_install_occurs_once_before_first_stop_and_rolls_back_before_containers(tmp_path, monkeypatch):
    from types import SimpleNamespace
    activate = load('activate'); p = plan(); events = []
    host = SimpleNamespace(stage=lambda *a: events.append('stage') or {'current':'private'},
                           activate=lambda r: events.append('switch'),
                           rollback=lambda r: events.append('restore_host'))
    original = activate.load
    monkeypatch.setattr(activate, 'load', lambda path, name: host if path.endswith('install_host.py') else original(path, name))
    driver = SimpleNamespace(ROOT=tmp_path, verify_predecessor=lambda *a:None,
        registry_check=lambda value:None, register_retirements=lambda *a:None,
        write_private=lambda *a:events.append('evidence'))
    day5 = SimpleNamespace(rollback=lambda *a:events.append('restore_containers') or [])
    activate.configure_driver(driver, day5, p, 'd'*40)
    assert hasattr(driver, 'before_stop'), 'host installation missing from locked activation'
    driver.before_stop({'spec':p['services'][0]})
    driver.before_stop({'spec':p['services'][1]})
    assert events.count('stage') == events.count('switch') == 1
    driver.rollback_targets([], [], tmp_path, 'd'*40)
    assert events.index('restore_host') < events.index('restore_containers')


@pytest.mark.parametrize('failure', [None, 'one_equal', 'negative', 'late_negative', 'stalled', 'restart', 'generation', 'boot'])
def test_ten_minute_business_hold_requires_same_clean_growing_generation(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace
    activate = load('activate'); clock = [0]; evidence = []
    monkeypatch.setattr(activate, 'time', SimpleNamespace(monotonic=lambda:clock[0], sleep=lambda seconds:clock.__setitem__(0,clock[0]+seconds)))
    def current(ident):
        return dict(Id=ident, RestartCount=int(failure == 'restart' and clock[0]>0),
                    State=dict(Running=True, OOMKilled=False, StartedAt='fixed', Health=dict(Status='healthy')))
    def query(*args, **kwargs):
        assert 'BEGIN READ ONLY' in kwargs['input_text']
        return json.dumps(dict(generation=2 if failure=='generation' and clock[0]>0 else 1,
                              profile_hash='hash',boots=2 if failure=='boot' and clock[0]>0 else 1,
                              event_time='2026-12-07T02:00:00Z',
                              observed=2 if failure=='stalled' or (failure=='one_equal' and clock[0]==30) else 2+int(clock[0]),
                              negative=int((failure=='negative' and clock[0]>0) or (failure=='late_negative' and clock[0]>=300))))
    driver = SimpleNamespace(inspect=current, run=query, require=activate.require,
                             write_private=lambda p,v:evidence.append(v))
    assert hasattr(activate, 'observe_generation'), 'continuous activation generation gate is missing'
    if failure not in (None, 'one_equal'):
        with pytest.raises(RuntimeError): activate.observe_generation(driver, 'a'*64, tmp_path)
        assert clock[0] == (300 if failure=='late_negative' else 90 if failure=='stalled' else 30) and not evidence
    else:
        activate.observe_generation(driver, 'a'*64, tmp_path)
        assert clock[0] == 600 and evidence[-1]['duration_seconds'] == 600
        assert len(evidence[-1]['samples']) == 21
