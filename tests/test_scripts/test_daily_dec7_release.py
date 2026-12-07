"""发布门禁必须保持完整分母、身份、真实时效及精确三服务范围。"""
import copy
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location('dec7_' + name, ROOT / 'deployment/daily-dec7' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_quote_gate_retains_missing_symbols_in_denominator():
    module = load('business')
    registry = {f'S{i}': {'cg_id': f'id{i}'} for i in range(33)}
    rows = {s: dict(value=1, source='cache_hit', provider='coingecko',
                   provider_asset_id=a['cg_id'], is_proxy=False, missing_reason=None,
                   as_of=999, available_at=1000) for s, a in registry.items()}
    proof = module.verify_quotes(list(registry), rows, registry, ['S0', 'S1'],
                                 now=1001, max_age=3600, minimum=.95)
    assert proof['fresh_count'] == proof['requested_count'] == 33
    original = copy.deepcopy(rows)
    rows['S0']['missing_reason'] = 'quote_unavailable'
    with pytest.raises(RuntimeError):
        module.verify_quotes(list(registry), rows, registry, ['S0', 'S1'], now=1001, max_age=3600, minimum=.95)
    rows = original
    rows['S31']['missing_reason'] = rows['S32']['missing_reason'] = 'asset_identity_unverified'
    with pytest.raises(RuntimeError):
        module.verify_quotes(list(registry), rows, registry, ['S0', 'S1'], now=1001, max_age=3600, minimum=.95)


@pytest.mark.parametrize('change', [dict(is_proxy=True), dict(provider_asset_id='same-name-wrong-id'),
                                  dict(as_of=1002), dict(value=float('nan')),
                                  dict(source='oi_proxy'), dict(available_at=998)])
def test_required_new_asset_cannot_pass_as_proxy_wrong_identity_or_future(change):
    module = load('business')
    row = dict(value=1, source='cache_hit', provider='coingecko', provider_asset_id='asset',
               is_proxy=False, missing_reason=None, as_of=999, available_at=1000)
    row.update(change)
    with pytest.raises(RuntimeError):
        module.verify_quotes(['PAIR'], {'PAIR': row}, {'PAIR': {'cg_id': 'asset'}}, ['PAIR'],
                             now=1001, max_age=3600, minimum=.95)


def test_prepare_rejects_expanded_or_missing_scope(tmp_path):
    module = load('prepare')
    services = [dict(name=n, base_image='base@sha256:' + 'a'*64,
                     files={'code.py': 'b'*64}) for n in ['hrs', 'market-cap', 'grid-realtime']]
    (tmp_path / 'code.py').write_text('value=1\n')
    env = dict(GITHUB_SHA='c'*40, GITHUB_RUN_NUMBER='1', GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='7')
    module.prepare(tmp_path, tmp_path / 'build', dict(services=services), env)
    assert 'DEPLOY_ID=00000101' in (tmp_path / 'build/hrs/VERSION').read_text()
    with pytest.raises(ValueError):
        module.prepare(tmp_path, tmp_path / 'bad', dict(services=services[:2]), env)


def test_candidate_files_cannot_be_masked_by_parent_or_exact_bind():
    module = load('business')
    spec = dict(files={'services/market_cap/assets.json': 'a'*64})
    safe = dict(HostConfig=dict(Binds=['/cache:/data:rw']))
    module.verify_mounts(safe, spec)
    for target in ['/app', '/app/services', '/app/services/market_cap/assets.json']:
        body = copy.deepcopy(safe)
        body['HostConfig']['Binds'].append('/old:' + target + ':ro')
        with pytest.raises(RuntimeError):
            module.verify_mounts(body, spec)
    with pytest.raises(RuntimeError):
        module.verify_mounts(dict(HostConfig=dict(Mounts=[{'Target': '/app/services/market_cap'}])), spec)


@pytest.mark.parametrize('receipt_failure', [False, True])
def test_host_install_preserves_exact_scope_and_rolls_back_receipt_failure(tmp_path, monkeypatch, receipt_failure):
    import hashlib
    module = load('install_host')
    root, bundle, state = [tmp_path/name for name in ('root', 'bundle', 'state')]
    state.mkdir()
    (state/'verified.json').write_text('{}')
    assert module.EXPECTED == {'ai_tuner/ops/grid_shadow_check.py'}
    relative = next(iter(module.EXPECTED))
    target, source = root/relative, bundle/relative
    target.parent.mkdir(parents=True)
    source.parent.mkdir(parents=True)
    target.write_text('old=1\n')
    source.write_text('new=2\n')
    plan = dict(host_files={relative:hashlib.sha256(target.read_bytes()).hexdigest()})
    original = module.replace
    def replace(path, data, mode):
        if receipt_failure and path.name == 'host-install.json':
            raise OSError('回执写入失败')
        original(path, data, mode)
    monkeypatch.setattr(module, 'replace', replace)
    if receipt_failure:
        with pytest.raises(OSError):
            module.install(root, bundle, state, plan)
        assert target.read_text() == 'old=1\n'
    else:
        assert module.install(root, bundle, state, plan)
        assert target.read_text() == 'new=2\n'
