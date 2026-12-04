import hashlib
import importlib.util
import json
from pathlib import Path
import runpy

ROOT=Path(__file__).resolve().parents[2]


def test_prepare_pins_all_three_bases_and_new_module_absence(monkeypatch,tmp_path):
    plan=json.loads((ROOT/'deployment/daily-remediation/plan.json').read_text())
    spec=importlib.util.spec_from_file_location('daily_prepare',ROOT/'deployment/daily-remediation/prepare.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    module.prepare(ROOT,tmp_path,plan,dict(GITHUB_SHA='a'*40,GITHUB_RUN_NUMBER='5',GITHUB_RUN_ID='123',GITHUB_RUN_ATTEMPT='1'))
    assert {p.name for p in tmp_path.iterdir()}=={'aggressive','hrs','hrs-acceptance'}
    for spec in plan['services']:
        folder=tmp_path/spec['name']
        dockerfile=(folder/'Dockerfile').read_text()
        assert dockerfile.startswith('FROM '+spec['base_image']+'\n')
        assert 'DEPLOY_ID=00000501' in (folder/'VERSION').read_text()
        expected=json.loads((folder/'expected.json').read_text())
        for path,old in spec['files'].items():
            assert expected[path]==hashlib.sha256((ROOT/path).read_bytes()).hexdigest()
            assert ('test ! -e /app/'+path in dockerfile) if old is None else old in dockerfile


def test_runtime_and_config_drift_rejected_before_candidate(tmp_path,monkeypatch):
    import pytest
    spec=importlib.util.spec_from_file_location('daily_activate',ROOT/'deployment/daily-remediation/activate.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    monkeypatch.setattr(module,'runtime_fingerprint',lambda row:'fingerprint')
    config=tmp_path/'config';config.write_text('original')
    plan=dict(id='old',runtime_fingerprint='fingerprint',readonly_files_sha256={str(config):hashlib.sha256(b'original').hexdigest()})
    body=object()
    assert module.prepare_candidate(body,{'Id':'old'},plan,None,None) is body
    with pytest.raises(RuntimeError,match='runtime drift'):
        module.prepare_candidate(body,{'Id':'unexpected'},plan,None,None)
    config.write_text('changed')
    with pytest.raises(RuntimeError,match='config drift'):
        module.prepare_candidate(body,{'Id':'old'},plan,None,None)


def test_host_reporter_rollback_preserves_exact_previous_content(tmp_path,monkeypatch):
    spec=importlib.util.spec_from_file_location('daily_activate_host',ROOT/'deployment/daily-remediation/activate.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    live=tmp_path/'live';bundle=tmp_path/'bundle';state=tmp_path/'state';state.mkdir()
    relative='ai_tuner/ops/hrs_observation.py'
    for root,content in ((live,b'old=1\n'),(bundle,b'new=2\n')):
        target=root/relative;target.parent.mkdir(parents=True);target.write_bytes(content)
    monkeypatch.setattr(module,'ROOT',live);monkeypatch.setattr(module,'BUNDLE',bundle)
    module.install_host_reporters(dict(host_files={relative:hashlib.sha256(b'old=1\n').hexdigest()}),state)
    assert (live/relative).read_bytes()==b'new=2\n'
    module.restore_host_reporters(state)
    assert (live/relative).read_bytes()==b'old=1\n'
