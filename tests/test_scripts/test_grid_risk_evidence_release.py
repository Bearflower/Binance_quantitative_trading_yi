import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / 'deployment/grid-risk-evidence-release'
PLAN = json.loads((RELEASE / 'plan.json').read_text())
FILES = {
    'ai_tuner/adapters/grid_adapter.py',
    'ai_tuner/ops/grid_execution_check.py',
    'ai_tuner/ops/grid_shadow_check.py',
    'ai_tuner/prompts/grid_user.txt',
    'ai_tuner/research/grid_risk_replay.py',
    'ai_tuner/research/grid_weekly_evidence.py',
}
# 只读核对得到的基座镜像内旧哈希；缺失文件必须是 None。
PREDECESSOR = {
    'ai_tuner/adapters/grid_adapter.py': 'e341de8c093d3b5241d4efdc568bb5c12e8d902a2d2fe5d18426599b4d9bef1b',
    'ai_tuner/ops/grid_execution_check.py': None,
    'ai_tuner/ops/grid_shadow_check.py': '766e53e5c595f0dd471411a9ddc4f755fb3c5ba630c854e1c44ce5d60a11e0d3',
    'ai_tuner/prompts/grid_user.txt': '07d4a1e65088feb3d6993e58ce92ccaab2b581e0414c4dee0e497b7a1b2f8ad3',
    'ai_tuner/research/grid_risk_replay.py': None,
    'ai_tuner/research/grid_weekly_evidence.py': None,
}
NEW = {
    'ai_tuner/adapters/grid_adapter.py': 'daaafae8ffb6b08fa974eca2907c4d22a7088f361e3131e780eb0c075c3b2f08',
    'ai_tuner/ops/grid_execution_check.py': '5e8727377d24936e258499fde1629a2815ee590d2583e6f3232c95fd146e41bb',
    'ai_tuner/ops/grid_shadow_check.py': '09f7187990e26daf1a8fe48e9b6596fc5fa150a53dbcec89d0b73970b9523feb',
    'ai_tuner/prompts/grid_user.txt': 'a301df8759a80231b69df14ba37c8dc11d9befb26c8e23cfa1ee886585ac1241',
    'ai_tuner/research/grid_risk_replay.py': '73ed2083e4305d4f5f45137329c30d7f1944af9b3518216c4b1875d90cfd97ba',
    'ai_tuner/research/grid_weekly_evidence.py': 'f7f685be6f187c977d94a3c310a7a13690c7e3cf0c575207b4323d04d10b08dc',
}


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, RELEASE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def reviewed_source(tmp_path):
    # A historical image overlay must only accept the original reviewed sources.
    revision = '7cd8e231d099700de825b9c46d0018d3ad835df6'
    root = tmp_path / 'reviewed'
    for path in FILES:
        data = subprocess.check_output(['git', '--no-lazy-fetch', 'show', f'{revision}:{path}'], cwd=ROOT)
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    return root


def test_changed_adapter_cannot_enter_historical_release(reviewed_source, tmp_path):
    prepare = load('grid_risk_evidence_drift', 'prepare.py')
    (reviewed_source / 'ai_tuner/adapters/grid_adapter.py').write_bytes(b'# drift')
    with pytest.raises(ValueError, match='source drift'):
        prepare.prepare(reviewed_source, tmp_path, PLAN, {})
    assert not (tmp_path / 'ai-tuner').exists()


def test_plan_is_exact_single_ai_tuner_scope_and_hashes_are_real(reviewed_source):
    assert PLAN['services'][0]['name'] == 'ai-tuner'
    assert PLAN['services'][0]['container'] == 'ai-tuner'
    assert PLAN['services'][0]['base_image'] == (
        'ghcr.io/bearflower/trading-ai-tuner@sha256:4ec88375362129bd20e233c49fb57fa2c4e73f4b1a9b4d0b8e0ff8850ee64814')
    assert PLAN['services'][0]['files'] == PREDECESSOR
    assert PLAN['permission_manifest_sha256'] == hashlib.sha256(
        (ROOT / 'database/postgres/permissions.json').read_bytes()).hexdigest()
    assert set(PLAN['services'][0]['files']) == FILES
    assert {path: hashlib.sha256((reviewed_source / path).read_bytes()).hexdigest() for path in FILES} == NEW


def test_prepare_emits_predecessor_guards_and_ci_version(tmp_path, reviewed_source):
    prepare = load('grid_risk_evidence_prepare', 'prepare.py')
    env = dict(GITHUB_RUN_NUMBER='123', GITHUB_RUN_ATTEMPT='2', GITHUB_RUN_ID='456', GITHUB_SHA='a' * 40)
    prepare.prepare(reviewed_source, tmp_path, PLAN, env)
    folder = tmp_path / 'ai-tuner'
    dockerfile = (folder / 'Dockerfile').read_text()
    assert dockerfile.splitlines()[0] == 'FROM ' + PLAN['services'][0]['base_image']
    for path, previous in PREDECESSOR.items():
        if previous is None:
            assert 'RUN test ! -e /app/' + path in dockerfile
        else:
            assert 'RUN test "$(sha256sum /app/' + path + ' | cut -d\' \' -f1)" = ' + previous in dockerfile
        assert 'COPY ' + path + ' /app/' + path in dockerfile
    assert 'LABEL org.opencontainers.image.revision=' + 'a' * 40 in dockerfile
    deploy_id = f'{(123 << 8) | 2:08X}'
    assert (folder / 'VERSION').read_text().splitlines() == [
        'GIT_SHA=' + 'a' * 40, 'DEPLOY_ID=' + deploy_id, 'BUILD_RUN_ID=456', 'BUILD_RUN_ATTEMPT=2']
    assert json.loads((folder / 'expected.json').read_text()) == NEW


@pytest.mark.parametrize('mutate', [
    lambda plan: plan['services'].append(dict(plan['services'][0])),
    lambda plan: plan['services'][0].update(base_image='ghcr.io/bearflower/trading-hrs@sha256:' + 'f' * 64),
    lambda plan: plan['services'][0]['files'].update({'ai_tuner/extra.py': None}),
    lambda plan: plan.update(permission_manifest_sha256='0' * 64),
])
def test_prepare_rejects_scope_expansion(mutate):
    prepare = load('grid_risk_evidence_prepare_reject', 'prepare.py')
    plan = json.loads(json.dumps(PLAN))
    mutate(plan)
    with pytest.raises(ValueError):
        prepare.validate_plan(plan)


def test_activate_image_mapping_is_single_ai_tuner():
    activate = load('grid_risk_evidence_activate', 'activate.py')
    image = 'ghcr.io/bearflower/trading-ai-tuner@sha256:' + 'a' * 64
    assert activate.release_images(PLAN, image) == {'ai-tuner': image}
    with pytest.raises(RuntimeError):
        activate.release_images(PLAN, image, images={'hrs': image})
    with pytest.raises(RuntimeError):
        activate.release_images(PLAN, None)
