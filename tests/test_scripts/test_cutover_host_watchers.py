import hashlib
import io
from pathlib import Path
import zipfile

import pytest

from scripts import cutover_host_watchers as installer


def test_pack_contains_only_reviewed_host_sources(tmp_path):
    target = tmp_path / "watchers.pyz"
    installer.package(Path(__file__).resolve().parents[2], target)
    with zipfile.ZipFile(target) as archive:
        assert set(archive.namelist()) == {"__main__.py", *installer.manifest("all")}
        assert len(installer.manifest("all")) == 14
        assert installer.manifest("dashboard") == {
            installer.MONTHLY: (".deploy_tmp/dashboard-monthly-facts-host.py", installer.MONTHLY_HASH)
        }


def test_apply_and_retry_are_atomic_per_file_and_preserve_unrelated_data(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "AI_DEPENDENCIES", {})
    entries = [(name, ("old=yes\n#"+name).encode(), ("new=yes\n#"+name).encode()) for name in ('a', 'b')]
    originals = {name: hashlib.sha256(old).hexdigest() for name, old, _ in entries}
    monkeypatch.setattr(installer, "AI_SOURCES", originals)
    (tmp_path/".deploy_tmp").mkdir()
    ops = tmp_path / "ai_tuner/ops"
    ops.mkdir(parents=True)
    separate = tmp_path / ".env"
    separate.write_bytes(b"existing")
    memory = io.BytesIO()
    with zipfile.ZipFile(memory, "w") as archive:
        for name, old, new in entries:
            target = ops/f"{name}.py"
            target.write_bytes(old)
            target.chmod(0o640)
            archive.writestr(f"ai_tuner/ops/{name}.py", new)
    with zipfile.ZipFile(memory) as archive:
        assert len(installer.install(archive, tmp_path, "ai", False)["changes"]) == 2
        swap = installer.replace
        def fail(dest, body):
            if dest.name == "b.py" and body.startswith(b"new"):
                raise OSError("write")
            swap(dest, body)
        with monkeypatch.context() as local:
            local.setattr(installer, "replace", fail)
            with pytest.raises(OSError):
                installer.install(archive, tmp_path, "ai", True)
        assert all((ops/f"{name}.py").read_bytes() == old for name, old, _ in entries)
        assert installer.install(archive, tmp_path, "ai", True)["applied"]
        assert not installer.install(archive, tmp_path, "ai", True)["changes"]
        assert all((ops/f"{name}.py").stat().st_mode & 0o777 == 0o640 for name, _, _ in entries)
        (ops/"a.py").write_bytes(b"changed on host")
        with pytest.raises(ValueError, match="新修订"):
            installer.install(archive, tmp_path, "ai", True)
    assert separate.read_bytes() == b"existing"


def test_missing_optional_host_source_is_created_and_rolled_back(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, 'AI_DEPENDENCIES', {})
    monkeypatch.setattr(installer, 'AI_SOURCES', {'morning_split': None})
    (tmp_path / '.deploy_tmp').mkdir()
    ops = tmp_path / 'ai_tuner/ops'
    ops.mkdir(parents=True)
    z = io.BytesIO()
    with zipfile.ZipFile(z, 'w') as archive:
        archive.writestr('ai_tuner/ops/morning_split.py', b'value = 1\n')
    with zipfile.ZipFile(z) as archive:
        assert installer.install(archive, tmp_path, 'ai', False)['changes'] == ['ai_tuner/ops/morning_split.py']
        assert installer.install(archive, tmp_path, 'ai', True)['applied']
        assert (ops / 'morning_split.py').read_bytes() == b'value = 1\n'
        assert not installer.install(archive, tmp_path, 'ai', True)['changes']
        (ops / 'morning_split.py').write_bytes(b'third = 1\n')
        with pytest.raises(ValueError, match='新修订'):
            installer.install(archive, tmp_path, 'ai', True)


def test_checked_dependencies_and_current_predecessors(tmp_path):
    from scripts.release_inputs import COMMON
    assert not set(COMMON).intersection(installer.manifest('all'))
    assert 'trading-server-inspection' in installer.AI_TIMERS
    assert installer.AI_SOURCES['hrs_acceptance'].startswith('24e96d7b')
    assert installer.AI_SOURCES['inspection_log_severity'].startswith('80d60f3e')
    # 本轮改动文件的 AI_SOURCES 必须是生产宿主旧版本哈希（升级前置条件），
    # 不能填成候选文件哈希，否则 inspect 会报「宿主已有新修订」阻断发布。
    production_old = {
        'morning_split': 'c3e003ea',
        'container_inventory': 'eb3d8ca2',
        'mtpcs_entry_probe': 'de789e84',
        'mtpcs_observation': 'ac79c403',
        'mtpcs_order_archive': '83e56fd9',
        'mtpcs_shadow_summary': '587c623a',
    }
    root = Path(__file__).resolve().parents[2]
    for name, prefix in production_old.items():
        assert installer.AI_SOURCES[name].startswith(prefix)
        current = installer.digest((root / f'ai_tuner/ops/{name}.py').read_bytes())
        assert installer.AI_SOURCES[name] != current
    ops=tmp_path/'ai_tuner/ops'
    ops.mkdir(parents=True)
    for name in installer.AI_DEPENDENCIES:
        (ops/(name+'.py')).write_bytes(b'unreviewed')
    with pytest.raises(ValueError,match='依赖'):
        installer.inspect(None,tmp_path,'ai')


def test_three_upgrade_paths_old_new_repeat_unknown(tmp_path, monkeypatch):
    """显式覆盖三类升级路径：旧版升级、新版重复安装、未知版本拒绝。"""
    monkeypatch.setattr(installer, 'AI_DEPENDENCIES', {})
    old = b'old = 1\n'
    new = b'new = 1\n'
    monkeypatch.setattr(installer, 'AI_SOURCES', {'a': installer.digest(old)})
    (tmp_path / '.deploy_tmp').mkdir()
    ops = tmp_path / 'ai_tuner/ops'
    ops.mkdir(parents=True)
    dest = ops / 'a.py'
    dest.write_bytes(old)
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w') as z:
        z.writestr('ai_tuner/ops/a.py', new)
    with zipfile.ZipFile(archive) as z:
        # 1) 旧版升级：识别待更新
        changes = installer.install(z, tmp_path, 'ai', False)
        assert changes['changes'] == ['ai_tuner/ops/a.py']
        assert installer.install(z, tmp_path, 'ai', True)['applied']
        assert dest.read_bytes() == new
        # 2) 新版重复安装：幂等无变更
        assert installer.install(z, tmp_path, 'ai', True)['changes'] == []
        # 3) 未知版本拒绝：不得覆盖宿主新修订
        dest.write_bytes(b'unknown = 1\n')
        with pytest.raises(ValueError, match='新修订'):
            installer.install(z, tmp_path, 'ai', True)
        assert dest.read_bytes() == b'unknown = 1\n'


def test_deterministic_package_and_pinned_invocation(tmp_path):
    import subprocess
    import sys
    from scripts.render_remote_deploy import render_remote_deploy
    root=Path(__file__).resolve().parents[2]
    out=tmp_path/'remote.sh'
    pkg=tmp_path/'watch.pyz'
    installer.package(root,pkg)
    assert installer.bundle(root)==pkg.read_bytes()
    render_remote_deploy(source=root/'scripts/remote_deploy_runtime.sh',output=out,
                         mode='full',commit_sha='a'*40,deploy_id='FACEBEEF',funding_action='rotate')
    runtime=out.read_text()
    assert installer.digest(pkg.read_bytes()) in runtime
    assert 'python3 "$ACCOUNT_MODE_DIR/cutover-host-watchers.pyz"' not in runtime
    loader=runtime.split("<<'PY_WATCHERS'\n")[1].split('\nPY_WATCHERS')[0]
    with zipfile.ZipFile(pkg,'w') as z:
        z.writestr('__main__.py','raise SystemExit(0)')
    r=subprocess.run([sys.executable,'-I','-',str(pkg),'--check'],input=loader,capture_output=True,text=True)
    assert r.returncode!=0 and '制品摘要' in r.stderr


def test_host_install_does_not_overwrite_a_concurrent_revision(tmp_path,monkeypatch):
    monkeypatch.setattr(installer,'AI_DEPENDENCIES',{})
    monkeypatch.setattr(installer,'AI_SOURCES',{'a':installer.digest(b'old=1')})
    p=tmp_path/'ai_tuner/ops/a.py'
    p.parent.mkdir(parents=True)
    (tmp_path/'.deploy_tmp').mkdir()
    p.write_bytes(b'old=1')
    z=io.BytesIO()
    with zipfile.ZipFile(z,'w') as archive:
        archive.writestr('ai_tuner/ops/a.py',b'new=1')
    def conflict(dest,body):
        dest.write_bytes(b'third=1')
        raise RuntimeError('conflict')
    monkeypatch.setattr(installer,'replace',conflict)
    with zipfile.ZipFile(z) as archive, pytest.raises(RuntimeError):
        installer.install(archive,tmp_path,'ai',True)
    assert p.read_bytes()==b'third=1'


def test_restart_failure_keeps_durable_timer_record_for_retry(tmp_path,monkeypatch):
    import subprocess
    root=tmp_path.resolve()
    (root/'.deploy_tmp').mkdir()
    monkeypatch.setattr(installer,'HOST',root)
    monkeypatch.setattr(installer,'AI_SOURCES',{})
    monkeypatch.setattr(installer,'AI_DEPENDENCIES',{})
    active={'trading-daily-digest.timer'}
    calls=[]
    def show(args,**kw):
        if args[2].endswith('.service'):
            return 'inactive'
        return 'LoadState=loaded\nActiveState='+('active' if args[2] in active else 'inactive')
    def command(args,**kw):
        calls.append(args[1:])
        if args[1]=='stop':
            active.clear()
        elif len(calls)==2:
            raise subprocess.CalledProcessError(1,args)
        else:
            active.update(args[2:])
    monkeypatch.setattr(installer.subprocess,'check_output',show)
    monkeypatch.setattr(installer.subprocess,'run',command)
    with pytest.raises(subprocess.CalledProcessError):
        with installer.quiesce(installer.AI_TIMERS,root):
            pass
    assert not active
    with pytest.raises(RuntimeError):
        installer.install(None,root,'ai',False)
    assert not installer.install(None,root,'ai',True)['changes']
    assert active=={'trading-daily-digest.timer'}
    assert len(calls)==3
