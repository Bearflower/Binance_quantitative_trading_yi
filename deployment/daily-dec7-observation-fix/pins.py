"""冻结全部前任 active pins，仅追加单 HRS 镜像 overlay 与独立后继 pin。"""
import copy
import hashlib
import json
from pathlib import Path

NAME = 'daily-dec7-observation-fix-active.json'
DRAWDOWN = 'hrs-drawdown-budget-active.json'


def require(value, message):
    if not value:
        raise RuntimeError(message)


def sha(path):
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), 'pinned source type drift')
    return hashlib.sha256(path.read_bytes()).hexdigest()


def active_hashes(project):
    return {p.name: sha(p) for p in (Path(project)/'.deploy_tmp').glob('*active.json')}


def freeze(project, contract):
    require(DRAWDOWN in contract['active_pin_hashes'], 'active drawdown predecessor required')
    require(active_hashes(project) == contract['active_pin_hashes'], 'concurrent active pin drift')
    value = json.loads((Path(project)/'.deploy_tmp'/DRAWDOWN).read_text())
    require(value['status'] == 'active' and value['source_sha'] == contract['drawdown_source']
            and value['compose_validation_only'] is True, 'drawdown predecessor identity drift')
    files = value['compose_files']
    require(files and len(files) == len(set(files)) and set(files) == set(contract['compose_file_hashes']),
            'semantic compose chain incomplete')
    for path, expected in contract['compose_file_hashes'].items():
        require(Path(path).is_absolute() and sha(path) == expected, 'semantic compose source drift')
    require(files[-1] == value['overlay'] and sha(value['overlay']) == value['overlay_sha256'], 'foreign overlay drift')
    stack = value['consumer_compose_stacks']['trading_system-hrs']
    require(stack['files'] and stack['successor_overlay'] == value['overlay'], 'actual consumer overlay provenance missing')
    require(set(stack['files']) == set(stack['hashes']) | set(stack['missing']), 'actual consumer provenance incomplete')
    for path in stack['files']:
        require(Path(path).is_absolute(), 'actual consumer source path is not absolute')
        if path in stack['missing']:
            require(not Path(path).exists(), 'missing historical compose source changed')
        else:
            require(sha(path) == stack['hashes'][path], 'actual consumer compose source drift')
    return value


def render(driver, files):
    args = ['docker', 'compose', '--profile', '*', '--project-directory', str(driver.ROOT),
            '--env-file', str(driver.ROOT/'.env')]
    for path in files:
        args += ['-f', path]
    # 原始渲染包含环境，只在内存比较，不写收据或日志。
    return json.loads(driver.run(*args, 'config', '--format', 'json'))


def stage(driver, state, source, image, contract):
    foreign = freeze(driver.ROOT, contract)
    path = state/'compose.images.json'
    require(not path.exists(), 'scoped overlay already exists')
    overlay = dict(services={'hrs-strategy': dict(image=image, restart='no')})
    driver.write_private(path, overlay)
    before = render(driver, foreign['compose_files'])
    after = render(driver, foreign['compose_files']+[str(path)])
    expected = copy.deepcopy(before)
    require('hrs-strategy' in expected['services'], 'HRS missing from semantic baseline')
    expected['services']['hrs-strategy'].update(overlay['services']['hrs-strategy'])
    require(after == expected, 'compose semantics changed outside single HRS image/restart')
    freeze(driver.ROOT, contract)
    stacks = copy.deepcopy(foreign['consumer_compose_stacks'])
    stacks['trading_system-hrs']['scoped_successor_overlay'] = str(path)
    return dict(source_sha=source, status='active', compose_validation_only=True,
                configuration_reconstruction_proven=False,
                prior_pin_hashes=dict(contract['active_pin_hashes']),
                compose_files=foreign['compose_files']+[str(path)], overlay=str(path), overlay_sha256=sha(path),
                consumer_compose_stacks=stacks,
                actual_runtime_preserved_by='exact predecessor Config/HostConfig/network clone')


def commit(driver, proof, contract):
    freeze(driver.ROOT, contract)
    require(sha(proof['overlay']) == proof['overlay_sha256'], 'scoped overlay drift')
    target = driver.ROOT/'.deploy_tmp'/NAME
    require(not target.exists() and not target.is_symlink(), 'scoped active pin already exists')
    driver.write_private(target, proof)
    proof['_owned_active_sha256'] = sha(target)


def rollback(driver, proof, contract):
    target = driver.ROOT/'.deploy_tmp'/NAME
    if target.exists() or target.is_symlink():
        require(proof.get('_owned_active_sha256') == sha(target), 'scoped active pin rollback CAS drift')
        current = active_hashes(driver.ROOT)
        current.pop(NAME)
        require(current == contract['active_pin_hashes'], 'concurrent foreign pin rollback drift')
        target.unlink()
    freeze(driver.ROOT, contract)
