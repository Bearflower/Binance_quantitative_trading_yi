import hashlib
import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT / 'deployment/grid-executor-risk-evidence-release'
PLAN = json.loads((RELEASE / 'plan.json').read_text())
FILES = {
    'strategies/grid/execution/engine.py',
    'strategies/grid/execution/main.py',
    'strategies/grid/execution/risk_evidence.py',
}
# 只读核对得到的基座镜像内旧哈希；缺失文件必须是 None。
PREDECESSOR = {
    'strategies/grid/execution/engine.py': '6edf08b60355a95d6df5b4174643d5f3efe9ed3bff27897690f0bb838af90267',
    'strategies/grid/execution/main.py': 'c609eba04757dca70f15bd56835bfcfb86dcf896ab6848b6c458e6924a4db732',
    'strategies/grid/execution/risk_evidence.py': None,
}
NEW = {
    'strategies/grid/execution/engine.py': '8965b08c5b5de1c2543eabd746410861255b2877c06ab9104cbc6ba54032b5b4',
    'strategies/grid/execution/main.py': '181d9456aff615b7533b440772978a9df9d5332518e0b4bc3b237540f9cbcdb7',
    'strategies/grid/execution/risk_evidence.py': '81e4f7082f6e8a70f55880ae8eb6e9041d185a86f211db86a486ba946da8f720',
}


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, RELEASE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def reviewed_source(tmp_path):
    # 用不可变提交验证原始发布，工作树可能已包含后续网格保护修复。
    revision = '1a7ee32dd5e6c048c411b4649cd795e3e37f0b1f'
    root = tmp_path / 'reviewed'
    for path in FILES:
        data = subprocess.check_output(['git', '--no-lazy-fetch', 'show', f'{revision}:{path}'], cwd=ROOT)
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    return root


def test_prepare_rejects_drift_before_creating_layer(reviewed_source, tmp_path):
    prepare = load('grid_executor_prepare_drift', 'prepare.py')
    (reviewed_source / 'strategies/grid/execution/main.py').write_bytes(b'# drift')
    with pytest.raises(ValueError, match='source drift'):
        prepare.prepare(reviewed_source, tmp_path, PLAN, {})
    assert not (tmp_path / 'grid').exists()


def test_plan_is_exact_single_executor_scope_and_hashes_are_real(reviewed_source):
    assert PLAN['services'][0]['name'] == 'grid'
    assert PLAN['services'][0]['container'] == 'trading_system-grid-executor'
    assert PLAN['services'][0]['base_image'] == (
        'ghcr.io/bearflower/trading-grid@sha256:f6ff1497ba48028dfbce83cca70678ad9590a1e5aad0600f9bd49650e8779ad2')
    assert PLAN['services'][0]['files'] == PREDECESSOR
    assert PLAN['permission_manifest_sha256'] == hashlib.sha256(
        (ROOT / 'database/postgres/permissions.json').read_bytes()).hexdigest()
    assert set(PLAN['services'][0]['files']) == FILES
    assert {path: hashlib.sha256((reviewed_source / path).read_bytes()).hexdigest() for path in FILES} == NEW


def test_prepare_emits_predecessor_guards_and_ci_version(tmp_path, reviewed_source):
    prepare = load('grid_executor_prepare', 'prepare.py')
    env = dict(GITHUB_RUN_NUMBER='7', GITHUB_RUN_ATTEMPT='3', GITHUB_RUN_ID='999', GITHUB_SHA='b' * 40)
    prepare.prepare(reviewed_source, tmp_path, PLAN, env)
    folder = tmp_path / 'grid'
    dockerfile = (folder / 'Dockerfile').read_text()
    assert dockerfile.splitlines()[0] == 'FROM ' + PLAN['services'][0]['base_image']
    for path, previous in PREDECESSOR.items():
        if previous is None:
            assert 'RUN test ! -e /app/' + path in dockerfile
        else:
            assert 'RUN test "$(sha256sum /app/' + path + ' | cut -d\' \' -f1)" = ' + previous in dockerfile
        assert 'COPY ' + path + ' /app/' + path in dockerfile
    deploy_id = f'{(7 << 8) | 3:08X}'
    assert (folder / 'VERSION').read_text().splitlines() == [
        'GIT_SHA=' + 'b' * 40, 'DEPLOY_ID=' + deploy_id, 'BUILD_RUN_ID=999', 'BUILD_RUN_ATTEMPT=3']
    assert json.loads((folder / 'expected.json').read_text()) == NEW


@pytest.mark.parametrize('mutate', [
    lambda plan: plan['services'].append(dict(plan['services'][0])),
    lambda plan: plan['services'][0].update(base_image='ghcr.io/bearflower/trading-ai-tuner@sha256:' + 'f' * 64),
    lambda plan: plan['services'][0]['files'].update({'strategies/grid/execution/extra.py': None}),
    lambda plan: plan.update(permission_manifest_sha256='0' * 64),
])
def test_prepare_rejects_scope_expansion(mutate):
    prepare = load('grid_executor_prepare_reject', 'prepare.py')
    plan = json.loads(json.dumps(PLAN))
    mutate(plan)
    with pytest.raises(ValueError):
        prepare.validate_plan(plan)


def test_activate_image_mapping_is_single_grid():
    activate = load('grid_executor_activate', 'activate.py')
    image = 'ghcr.io/bearflower/trading-grid@sha256:' + 'a' * 64
    assert activate.release_images(PLAN, image) == {'grid': image}
    with pytest.raises(RuntimeError):
        activate.release_images(PLAN, image, images={'ai-tuner': image})
    with pytest.raises(RuntimeError):
        activate.release_images(PLAN, None)
