"""Deployment adapter must preserve runtime and only add pinned read-only facts."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[2]


def load():
    spec=importlib.util.spec_from_file_location('profit_release',ROOT/'deployment/profit-reconstruction/activate.py')
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m


def old_and_spec(m,tmp_path,name='hrs'):
    f=tmp_path/'config';f.write_text('frozen config')
    old={'Id':'old','Config':{'Env':[],'Labels':{}},'HostConfig':{},'NetworkSettings':{'Networks':{}}}
    spec=dict(name=name,id='old',runtime_fingerprint=m.runtime_fingerprint(old),readonly_files_sha256={str(f):hashlib.sha256(f.read_bytes()).hexdigest()})
    return old,spec


def test_runtime_drift_blocks_before_candidate_mutation(tmp_path):
    m=load();old,spec=old_and_spec(m,tmp_path);old['Config']['Env']=['CHANGED=yes']
    with pytest.raises(RuntimeError,match='runtime drift'):m.prepare_candidate({},old,spec,{},'a'*40)


def test_readonly_config_content_drift_blocks(tmp_path):
    m=load();old,spec=old_and_spec(m,tmp_path);(tmp_path/'config').write_text('changed')
    with pytest.raises(RuntimeError,match='readonly config drift'):m.prepare_candidate({},old,spec,{},'a'*40)


def test_hrs_has_no_receipt_or_environment_mutation(tmp_path):
    m=load();old,spec=old_and_spec(m,tmp_path);body={'untouched':True};assert m.prepare_candidate(body,old,spec,{},'a'*40) is body


def test_ai_gets_only_the_reviewed_readonly_bundle_and_two_pins(tmp_path):
    m=load();old,spec=old_and_spec(m,tmp_path,'ai-tuner')
    helpers=importlib.util.spec_from_file_location('profit_test_helpers',ROOT/'tests/test_ai_tuner_mvp/test_profit_reconstruction.py')
    h=importlib.util.module_from_spec(helpers);helpers.loader.exec_module(h)
    p=h.receipt();docs=h.original_documents(p)
    # Production adapter deliberately pins the reviewed main UID, never grid.
    uid='84233b39ff2a954c317969484a2aade2920deeab4567c82ca21c751f4601d0d3'
    p=json.loads(json.dumps(p).replace(h.UID,uid));docs=json.loads(json.dumps(docs).replace(h.UID,uid))
    folder=tmp_path/'evidence';folder.mkdir()
    for k,e in p['evidence'].items():
        f=folder/e['path'];f.write_text(json.dumps(docs[k]));e['sha256']=hashlib.sha256(f.read_bytes()).hexdigest()
    f=folder/'receipt.json';f.write_text(json.dumps(p));sha=hashlib.sha256(f.read_bytes()).hexdigest()
    m.PLAN=dict(receipt_source=str(folder),receipt_sha256=sha)
    body={'Env':[f'BINANCE_CLASSIC_CUTOVER_MS={h.CUT}','EXISTING=frozen'],'HostConfig':{'Binds':[]}}
    original=copy.deepcopy(body)
    new=m.prepare_candidate(body,old,spec,{},'a'*40)
    assert body==original
    env=dict(e.split('=',1) for e in new['Env'])
    assert env['EXISTING']=='frozen' and env['PROFIT_RECONSTRUCTION_SHA256']==sha
    assert new['HostConfig']['Binds']==[str(folder)+':/app/profit_reconstruction:ro']
    bad=copy.deepcopy(body);bad['HostConfig']['Binds']=['/elsewhere:/app/profit_reconstruction:rw']
    with pytest.raises(RuntimeError,match='mount already exists'):m.prepare_candidate(bad,old,spec,{},'a'*40)
