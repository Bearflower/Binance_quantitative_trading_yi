"""Scoped release must preserve per-service production differences."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]

def load(name):
    spec = importlib.util.spec_from_file_location('trial_' + name, ROOT / 'deployment/trial-activity' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_exact_patch_matches_main_and_preserves_other_runtime_changes():
    module = load('patch')
    main = (ROOT / 'ai_tuner/allocation/activity_evidence.py').read_text()
    assert main.count(module.NEW) == 1
    old = main.replace(module.NEW, module.OLD)
    assert module.patch(old) == main
    assert module.patch('# production-specific optimization\n' + old) == '# production-specific optimization\n' + main
    for invalid in (main, old + module.OLD, ''):
        with pytest.raises(ValueError):
            module.patch(invalid)


def test_build_uses_exact_base_patch_instead_of_overwriting_production_reader(tmp_path):
    module = load('prepare')
    plan = json.loads((ROOT / 'deployment/trial-activity/plan.json').read_text())
    module.prepare(ROOT, tmp_path / 'build', plan, dict(
        GITHUB_SHA='a'*40, GITHUB_RUN_NUMBER='3', GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='42'))
    for spec in plan['services']:
        folder = tmp_path / 'build' / spec['name']
        dockerfile = (folder / 'Dockerfile').read_text()
        assert 'FROM ' + spec['base_image'] in dockerfile
        assert 'COPY ai_tuner/' not in dockerfile
        assert spec['files'][module.FILE] in dockerfile and spec['after_sha256'] in dockerfile
        assert json.loads((folder / 'expected.json').read_text()) == {module.FILE: spec['after_sha256']}
        assert 'DEPLOY_ID=00000301' in (folder / 'VERSION').read_text()


def test_patch_rejects_wrong_hash_without_touching_source(tmp_path):
    target = tmp_path / 'reader.py'
    target.write_text('original')
    result = subprocess.run([sys.executable, str(ROOT/'deployment/trial-activity/patch.py'),
                             str(target), '0'*64, '1'*64, str(tmp_path/'output.py')], capture_output=True)
    assert result.returncode != 0
    assert target.read_text() == 'original'

@pytest.mark.parametrize('stdout,stderr,valid', [('', 'business started\n', True),
                                               ('business started\n', '', True), ('', '', False)])
def test_business_logs_include_stderr(monkeypatch, stdout, stderr, valid):
    from types import SimpleNamespace
    module = load('activate')
    def require(condition, message):
        if not condition:
            raise RuntimeError(message)
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout=stdout, stderr=stderr))
    driver = SimpleNamespace(inspect=lambda _: {'State': {'StartedAt': 'start'}}, require=require)
    if valid:
        module.verify_business(driver, {'new_id': 'candidate'}, None)
    else:
        with pytest.raises(RuntimeError, match='no business logs'):
            module.verify_business(driver, {'new_id': 'candidate'}, None)


def test_patch_writes_build_output_without_overwriting_original(tmp_path):
    import hashlib
    module = load('patch')
    main = (ROOT / 'ai_tuner/allocation/activity_evidence.py').read_text()
    original = main.replace(module.NEW, module.OLD)
    target, output = tmp_path/'root-owned-source.py', tmp_path/'build-output.py'
    target.write_text(original)
    target.chmod(0o444)
    subprocess.run([sys.executable, str(ROOT/'deployment/trial-activity/patch.py'), str(target),
                    hashlib.sha256(original.encode()).hexdigest(), hashlib.sha256(main.encode()).hexdigest(),
                    str(output)], check=True)
    assert target.read_text() == original
    assert output.read_text() == main


def test_build_preserves_base_user_without_elevating_runtime(tmp_path):
    module = load('prepare')
    plan = json.loads((ROOT / 'deployment/trial-activity/plan.json').read_text())
    module.prepare(ROOT, tmp_path / 'build', plan, dict(
        GITHUB_SHA='a'*40, GITHUB_RUN_NUMBER='3', GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='42'))
    for spec in plan['services']:
        dockerfile = (tmp_path/'build'/spec['name']/'Dockerfile').read_text()
        assert dockerfile.count('FROM ' + spec['base_image']) == 2
        assert 'USER ' not in dockerfile
        assert 'COPY --from=patched /tmp/trial-activity-result.py /app/' + module.FILE in dockerfile

@pytest.mark.parametrize('has_proof', [False, True])
def test_wait_for_lock_only_retries_before_any_production_proof(tmp_path, monkeypatch, has_proof):
    module = load('activate')
    state = tmp_path/'release'
    calls=[]
    def activate():
        calls.append(1)
        state.mkdir()
        if len(calls)==1:
            if has_proof:
                (state/'protected.json').write_text('{}')
            raise BlockingIOError('lock busy')
        return 'done'
    monkeypatch.setattr(module.time, 'sleep', lambda _: None)
    if has_proof:
        with pytest.raises(BlockingIOError):
            module.activate_when_available(activate, state, timeout=1)
        assert len(calls)==1
    else:
        assert module.activate_when_available(activate, state, timeout=1)=='done'
        assert len(calls)==2
        assert state.with_name(state.name+'-lock-waits.jsonl').is_file()


def test_lock_wait_has_deadline_and_retains_reason(tmp_path, monkeypatch):
    module=load('activate')
    state=tmp_path/'release'
    ticks=iter([0,2])
    monkeypatch.setattr(module.time, 'monotonic', lambda:next(ticks))
    def activate():
        state.mkdir()
        raise BlockingIOError('busy')
    with pytest.raises(TimeoutError,match='deployment_lock_wait_expired'):
        module.activate_when_available(activate,state,timeout=1)
    assert not state.exists()
    assert 'lock_busy_before_activation' in state.with_name(state.name+'-lock-waits.jsonl').read_text()


def test_workflow_leaves_time_for_lock_queue_and_rollback():
    import yaml
    document=yaml.safe_load((ROOT/'.github/workflows/trial-activity-release.yml').read_text())
    assert document['jobs']['activate']['timeout-minutes'] >= 45
