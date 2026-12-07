"""后继发布必须冻结 drawdown pin 并区分语义验证链与实际配置来源。"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT=Path(__file__).resolve().parents[2]


def load():
    path=ROOT/'deployment/daily-dec7-observation-fix/pins.py'
    assert path.exists(), 'active drawdown pin continuation gate missing'
    spec=importlib.util.spec_from_file_location('observation_pins',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def fixture(tmp_path):
    module=load();project=tmp_path/'project';state=tmp_path/'state';state.mkdir();(project/'.deploy_tmp').mkdir(parents=True)
    semantic=tmp_path/'semantic.yml';semantic.write_text('services: {}\n')
    foreign=tmp_path/'foreign.images.json';foreign.write_text('{}')
    actual=tmp_path/'historical.yml';actual.write_text('services: {}\n')
    digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    value=dict(source_sha='f'*40,status='active',compose_validation_only=True,compose_files=[str(semantic),str(foreign)],
        overlay=str(foreign),overlay_sha256=digest(foreign),consumer_compose_stacks={'trading_system-hrs':dict(files=[str(actual)],hashes={str(actual):digest(actual)},missing=[],successor_overlay=str(foreign))})
    pin=project/'.deploy_tmp/hrs-drawdown-budget-active.json';pin.write_text(json.dumps(value))
    old=project/'.deploy_tmp/ledger-risk-active.json';old.write_text('{}')
    contract=dict(active_pin_hashes={p.name:digest(p) for p in (pin,old)},drawdown_source='f'*40,
                  compose_file_hashes={str(p):digest(p) for p in (semantic,foreign)})
    return module,project,state,contract,value


def test_freeze_requires_exact_all_pins_and_drawdown_source(tmp_path):
    m,project,state,contract,value=fixture(tmp_path)
    assert m.freeze(project,contract)==value
    (project/'.deploy_tmp/unreviewed-active.json').write_text('{}')
    with pytest.raises(RuntimeError):m.freeze(project,contract)


def test_overlay_appends_both_chains_without_modifying_foreign_pin(tmp_path):
    m,project,state,contract,value=fixture(tmp_path);calls=[];writes=[]
    before=dict(services={'hrs-strategy':dict(image='old',restart='no',environment={'PRIVATE':'hidden'})})
    def run(*args,**kwargs):
        calls.append(args);assert args[:3]==('docker','compose','--profile') and '*' in args
        after=copy.deepcopy(before)
        if str(state/'compose.images.json') in args:after['services']['hrs-strategy']['image']='new-digest'
        return json.dumps(after)
    def write(p,v):p.write_text(json.dumps(v));writes.append((p,v))
    driver=SimpleNamespace(ROOT=project,run=run,write_private=write)
    continuation=m.stage(driver,state,'a'*40,'new-digest',contract)
    assert continuation['compose_validation_only'] is True
    assert continuation['compose_files']==value['compose_files']+[str(state/'compose.images.json')]
    chain=continuation['consumer_compose_stacks']['trading_system-hrs']
    assert chain['files']==value['consumer_compose_stacks']['trading_system-hrs']['files']
    assert chain['successor_overlay']==value['overlay'] and chain['scoped_successor_overlay']==str(state/'compose.images.json')
    assert continuation['configuration_reconstruction_proven'] is False
    m.commit(driver,continuation,contract)
    assert (project/'.deploy_tmp/hrs-drawdown-budget-active.json').read_text()==json.dumps(value)
    m.rollback(driver,continuation,contract)
    assert not (project/'.deploy_tmp/daily-dec7-observation-fix-active.json').exists()


def test_render_semantic_drift_rejected_and_no_active_pin_written(tmp_path):
    m,project,state,contract,value=fixture(tmp_path)
    def run(*args,**kwargs):
        return json.dumps(dict(services={'hrs-strategy':dict(image='wrong',restart='no',environment={'X':str(len(args))})}))
    driver=SimpleNamespace(ROOT=project,run=run,write_private=lambda p,v:p.write_text(json.dumps(v)))
    with pytest.raises(RuntimeError):m.stage(driver,state,'a'*40,'new-digest',contract)
    assert not (project/'.deploy_tmp/daily-dec7-observation-fix-active.json').exists()


@pytest.mark.parametrize('change',['foreign_pin','semantic','actual_source'])
def test_commit_rechecks_each_frozen_input_and_never_overwrites_foreign(tmp_path,change):
    m,project,state,contract,value=fixture(tmp_path)
    before=dict(services={'hrs-strategy':dict(image='old',restart='no')})
    def run(*args,**kwargs):
        out=copy.deepcopy(before)
        if str(state/'compose.images.json') in args:out['services']['hrs-strategy']['image']='new'
        return json.dumps(out)
    driver=SimpleNamespace(ROOT=project,run=run,write_private=lambda p,v:p.write_text(json.dumps(v)))
    proof=m.stage(driver,state,'a'*40,'new',contract)
    if change=='foreign_pin':target=project/'.deploy_tmp/hrs-drawdown-budget-active.json'
    elif change=='semantic':target=Path(value['compose_files'][0])
    else:target=Path(value['consumer_compose_stacks']['trading_system-hrs']['files'][0])
    target.write_text('concurrent foreign bytes')
    with pytest.raises(RuntimeError):m.commit(driver,proof,contract)
    assert target.read_text()=='concurrent foreign bytes' and not (project/'.deploy_tmp'/m.NAME).exists()


def test_rollback_refuses_to_delete_a_modified_scoped_pin(tmp_path):
    m,project,state,contract,value=fixture(tmp_path)
    proof=dict(overlay=str(state/'compose.images.json'),overlay_sha256='unused')
    target=project/'.deploy_tmp'/m.NAME;target.write_text('other release')
    proof['_owned_active_sha256']='original hash'
    with pytest.raises(RuntimeError):m.rollback(SimpleNamespace(ROOT=project),proof,contract)
    assert target.read_text()=='other release'
