"""保留现生产宿主包，只以 CAS 原子切换两份诊断源码。"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import uuid

SCRIPTS = ('scripts/hrs_entry_protocol_host.py',)
OBSERVATION = 'ai_tuner/ops/hrs_observation.py'


def require(value, message):
    if not value:
        raise RuntimeError(message)


def snapshot(root):
    """不跟随软链，不排除字节码或其他文件；任一漂移均阻断安装。"""
    root = Path(root)
    require(root.is_dir() and not root.is_symlink(), 'host source directory type drift')
    rows = {}
    for path in sorted([root, *root.rglob('*')]):
        info = path.lstat()
        row = dict(mode=stat.S_IMODE(info.st_mode), uid=info.st_uid, gid=info.st_gid)
        if path.is_symlink():
            row.update(kind='symlink', target=os.readlink(path))
        elif path.is_file():
            row.update(kind='file', sha256=hashlib.sha256(path.read_bytes()).hexdigest())
        elif path.is_dir():
            row.update(kind='directory')
        else:
            raise RuntimeError('special host source file')
        rows['.' if path == root else path.relative_to(root).as_posix()] = row
    return rows


def tree_digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def check_link(current, target):
    require(Path(current).is_symlink() and os.readlink(current) == target, 'host current symlink CAS drift')


def check_tree(target, digest):
    require(tree_digest(snapshot(target)) == digest, 'host source tree drift')


def stage(bundle, plan, source, state):
    require(bool(re.fullmatch('[a-f0-9]{40}', source)), 'invalid host source revision')
    require(set(plan['files']) == set(SCRIPTS), 'exact diagnostic host scope required')
    observation = plan['observation']
    check_observation(observation, observation['sha256'])
    compile((Path(bundle)/OBSERVATION).read_bytes(), OBSERVATION, 'exec')
    current, old = plan['current'], plan['expected_target']
    check_link(current, old)
    before = snapshot(old)
    require(tree_digest(before) == plan['tree_sha256'], 'host source tree drift')
    for path, sha in plan['files'].items():
        require(before[path]['kind'] == 'file' and before[path]['sha256'] == sha, 'host script drift')
        compile((Path(bundle)/path).read_bytes(), path, 'exec')
    parent = Path(plan['destination_parent'])
    require(parent.resolve() == Path(old).parent.resolve(), 'host clone must be sibling of immutable source')
    parent.mkdir(parents=True, exist_ok=True)
    candidate = parent/('diagnostics-' + source)
    require(not candidate.exists() and not candidate.is_symlink(), 'host candidate already exists')
    try:
        shutil.copytree(old, candidate, symlinks=True)
        # copy2 保留权限与时间；另保留原始属主，避免整包复制改变权限语义。
        for path, row in before.items():
            target = candidate if path == '.' else candidate/path
            info = target.lstat()
            if (info.st_uid, info.st_gid) != (row['uid'], row['gid']):
                os.chown(target, row['uid'], row['gid'], follow_symlinks=False)
        require(snapshot(candidate) == before, 'host copy changed preserved bytes')
        for path, row in before.items():
            if row['kind'] == 'symlink':
                resolved = (Path(old)/path).resolve()
                expected_target = candidate/resolved.relative_to(Path(old).resolve()) if resolved.is_relative_to(Path(old).resolve()) else resolved
                require((candidate/path).resolve() == expected_target, 'host relative symlink resolution changed')
        expected = {path: dict(row) for path, row in before.items()}
        for path in SCRIPTS:
            target = candidate/path
            target.write_bytes((Path(bundle)/path).read_bytes())
            expected[path]['sha256'] = hashlib.sha256(target.read_bytes()).hexdigest()
        require(snapshot(candidate) == expected, 'host diagnostic overlay widened scope')
        check_tree(old, plan['tree_sha256'])
        check_link(current, old)
        backup = Path(state)/'hrs-observation-before.py'
        with backup.open('xb') as stream:
            stream.write(Path(observation['path']).read_bytes())
        backup.chmod(0o600)
        require(hashlib.sha256(backup.read_bytes()).hexdigest() == observation['sha256'], 'observation backup drift')
        next_source = Path(state)/'hrs-observation-next.py'
        with next_source.open('xb') as stream:
            stream.write((Path(bundle)/OBSERVATION).read_bytes())
        next_source.chmod(0o600)
        check_observation(observation, observation['sha256'])
        legacy = stage_legacy(bundle, plan['legacy_report'], state) if 'legacy_report' in plan else None
        return dict(legacy_report=legacy, observation=dict(observation, backup=str(backup), next_source=str(next_source),
                    next_sha256=hashlib.sha256(next_source.read_bytes()).hexdigest()), current=current, old_target=old, new_target=str(candidate),
                    old_digest=plan['tree_sha256'], new_digest=tree_digest(expected),
                    files={p:expected[p]['sha256'] for p in SCRIPTS})
    except BaseException:
        shutil.rmtree(candidate)
        raise


def swap(current, expected, target):
    temporary = Path(current).with_name('.diagnostic-link-' + uuid.uuid4().hex)
    try:
        temporary.symlink_to(target)
        check_link(current, expected)
        os.replace(temporary, current)
        check_link(current, target)
    finally:
        temporary.unlink(missing_ok=True)


def check_observation(spec, expected):
    path = Path(spec['path'])
    require(path.is_file() and not path.is_symlink(), 'observation source type drift')
    info = path.stat()
    require(stat.S_IMODE(info.st_mode) == spec['mode'] and info.st_uid == spec['uid'] and info.st_gid == spec['gid']
            and hashlib.sha256(path.read_bytes()).hexdigest() == expected, 'observation source CAS drift')


def replace_observation(spec, expected, source, desired):
    data = Path(source).read_bytes()
    require(hashlib.sha256(data).hexdigest() == desired, 'observation staged source drift')
    temporary = Path(spec['path']).with_name('.hrs-observation-' + uuid.uuid4().hex)
    try:
        with temporary.open('xb') as stream:
            stream.write(data)
            os.fchmod(stream.fileno(), spec['mode'])
            if (temporary.stat().st_uid, temporary.stat().st_gid) != (spec['uid'], spec['gid']):
                os.fchown(stream.fileno(), spec['uid'], spec['gid'])
            stream.flush()
            os.fsync(stream.fileno())
        check_observation(spec, expected)
        os.replace(temporary, spec['path'])
        check_observation(spec, desired)
    finally:
        temporary.unlink(missing_ok=True)


def check_sidecar(spec):
    path = Path(spec['sidecar'])
    require(path.is_file() and not path.is_symlink(), 'legacy sealed sidecar unavailable')
    info = path.stat()
    require(info.st_uid == spec['uid'] and info.st_gid == spec['gid'] and not stat.S_IMODE(info.st_mode) & 0o002
            and hashlib.sha256(path.read_bytes()).hexdigest() == spec['sha256'], 'legacy sealed sidecar drift')


def stage_legacy(bundle, spec, state):
    check_observation(spec, spec['sha256'])
    helper = Path(spec['path'])
    sidecar = helper.with_name('activate.legacy-' + spec['sha256'] + '.py')
    require(str(sidecar) == spec['sidecar'], 'legacy sidecar path scope changed')
    if sidecar.exists() or sidecar.is_symlink():
        check_sidecar(spec)
    source = Path(bundle)/'deployment/daily-dec7-observation-fix/legacy_report_entry.py'
    compile(source.read_bytes(), str(source), 'exec')
    backup = Path(state)/'legacy-helper-before.py'
    with backup.open('xb') as stream:
        stream.write(helper.read_bytes())
    backup.chmod(0o600)
    require(hashlib.sha256(backup.read_bytes()).hexdigest() == spec['sha256'], 'legacy helper backup drift')
    staged = Path(state)/'legacy-helper-next.py'
    with staged.open('xb') as stream:
        stream.write(source.read_bytes())
    staged.chmod(0o600)
    return dict(spec, backup=str(backup), next_source=str(staged), next_sha256=hashlib.sha256(staged.read_bytes()).hexdigest(), sidecar_created=False)


def ensure_sidecar(spec):
    target = Path(spec['sidecar'])
    if target.exists() or target.is_symlink():
        check_sidecar(spec)
        return
    data = Path(spec['backup']).read_bytes()
    require(hashlib.sha256(data).hexdigest() == spec['sha256'], 'legacy sealed backup drift')
    # 不覆盖已存在的封存副本；只记录本次真实创建的文件。
    with target.open('xb') as stream:
        spec['sidecar_created'] = True
        stream.write(data)
        os.fchmod(stream.fileno(), spec['mode'])
        if (target.stat().st_uid, target.stat().st_gid) != (spec['uid'], spec['gid']):
            os.fchown(stream.fileno(), spec['uid'], spec['gid'])
        stream.flush()
        os.fsync(stream.fileno())
    check_sidecar(spec)


def current_version(spec):
    actual = hashlib.sha256(Path(spec['path']).read_bytes()).hexdigest()
    require(actual in (spec['sha256'], spec['next_sha256']), 'host source rollback CAS drift')
    check_observation(spec, actual)
    return actual


def activate(receipt):
    check_tree(receipt['old_target'], receipt['old_digest'])
    check_tree(receipt['new_target'], receipt['new_digest'])
    check_link(receipt['current'], receipt['old_target'])
    ops, legacy = receipt['observation'], receipt.get('legacy_report')
    check_observation(ops, ops['sha256'])
    if legacy:
        check_observation(legacy, legacy['sha256'])
    try:
        if legacy:
            ensure_sidecar(legacy)
        replace_observation(ops, ops['sha256'], ops['next_source'], ops['next_sha256'])
        if legacy:
            replace_observation(legacy, legacy['sha256'], legacy['next_source'], legacy['next_sha256'])
        swap(receipt['current'], receipt['old_target'], receipt['new_target'])
    except BaseException:
        rollback(receipt)
        raise


def rollback(receipt):
    check_tree(receipt['old_target'], receipt['old_digest'])
    current = Path(receipt['current'])
    require(current.is_symlink() and os.readlink(current) in (receipt['old_target'], receipt['new_target']),
            'host current symlink CAS drift')
    ops, legacy = receipt['observation'], receipt.get('legacy_report')
    actual = current_version(ops)
    legacy_actual = current_version(legacy) if legacy else None
    if legacy and legacy['sidecar_created'] and not legacy.get('sidecar_removed'):
        check_sidecar(legacy)
    # 在任何回退写入之前一次核完三处 CAS，拒绝覆盖另一发布的状态。
    if legacy and legacy_actual == legacy['next_sha256']:
        replace_observation(legacy, legacy_actual, legacy['backup'], legacy['sha256'])
    if actual == ops['next_sha256']:
        replace_observation(ops, actual, ops['backup'], ops['sha256'])
    if os.readlink(current) == receipt['new_target']:
        swap(receipt['current'], receipt['new_target'], receipt['old_target'])
    if legacy and legacy['sidecar_created'] and not legacy.get('sidecar_removed'):
        check_sidecar(legacy)
        Path(legacy['sidecar']).unlink()
        legacy['sidecar_removed'] = True
