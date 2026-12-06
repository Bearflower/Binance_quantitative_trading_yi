import importlib.util
import json
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[2]


def load(name):
    spec = importlib.util.spec_from_file_location('latency_' + name, ROOT / 'deployment/collector-latency' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_exact_two_immutable_overlays_with_ci_version(tmp_path):
    module = load('prepare')
    services = [dict(name=name, base_image='base@sha256:' + 'a'*64,
                     files={'code.py': 'b'*64}) for name in ('hrs', 'aggtrade-collector')]
    (tmp_path / 'code.py').write_text('value=1\n')
    env = dict(GITHUB_SHA='c'*40, GITHUB_RUN_NUMBER='2', GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='7')
    module.prepare(tmp_path, tmp_path / 'build', dict(services=services), env)
    assert 'DEPLOY_ID=00000201' in (tmp_path / 'build/hrs/VERSION').read_text()
    assert 'sha256sum /app/code.py' in (tmp_path / 'build/aggtrade-collector/Dockerfile').read_text()
    with pytest.raises(ValueError):
        module.prepare(tmp_path, tmp_path / 'bad', dict(services=services[:1]), env)


@pytest.mark.parametrize('receipt_failure', [False, True])
def test_one_host_source_is_atomic_including_receipt(tmp_path, monkeypatch, receipt_failure):
    import hashlib
    module = load('install_host')
    root, bundle, state = [tmp_path / name for name in ('root', 'bundle', 'state')]
    state.mkdir()
    (state / 'verified.json').write_text('{}')
    plan = dict(host_files={})
    for relative in module.EXPECTED:
        target = root / relative
        target.parent.mkdir(parents=True)
        target.write_text('old=1\n')
        source = bundle / relative
        source.parent.mkdir(parents=True)
        source.write_text('new=2\n')
        plan['host_files'][relative] = hashlib.sha256(target.read_bytes()).hexdigest()
    replace = module.replace
    def injected(path, data, mode):
        if receipt_failure and path.name == 'host-install.json':
            raise OSError('receipt unavailable')
        replace(path, data, mode)
    monkeypatch.setattr(module, 'replace', injected)
    if receipt_failure:
        with pytest.raises(OSError):
            module.install(root, bundle, state, plan)
        assert (root / relative).read_text() == 'old=1\n'
    else:
        assert module.install(root, bundle, state, plan)
        assert (root / relative).read_text() == 'new=2\n'
