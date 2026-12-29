"""验证版本文件只能在同一把锁和摘要范围内变更。"""
from pathlib import Path
import subprocess
import pytest

from scripts import release_inputs as files
from scripts.render_remote_deploy import render_remote_deploy


@pytest.fixture
def staged(tmp_path):
    stage=tmp_path/'.deploy_tmp'/'inputs-ABCD0001'
    for name in files.COMMON+('database/postgres/init-scripts/01-a.sql',):
        for root, content in [(tmp_path,'prior'),(stage,'next')]:
            path=root/name
            path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            path.write_text(content)
    return tmp_path,stage


def test_unverified_last_input_never_changes_any_target(staged):
    root,stage=staged
    manifest=files.inventory(stage,'full')
    (stage/'database/postgres/init-scripts/01-a.sql').write_text('bad')
    with pytest.raises(ValueError):
        files.install(root,'ABCD0001',manifest)
    assert all((root/name).read_text()=='prior' for name in manifest)


def test_reverse_rollback_on_partial_file_failure(staged,monkeypatch):
    root,stage=staged
    manifest=files.inventory(stage,'full')
    write=files.replace_file
    def fail(path,content,mode):
        if path==root/files.COMMON[2] and content==b'next':
            raise OSError()
        write(path,content,mode)
    monkeypatch.setattr(files,'replace_file',fail)
    with pytest.raises(OSError):
        files.install(root,'ABCD0001',manifest)
    assert all((root/name).read_text()=='prior' for name in manifest)


def test_scope_and_installation_boundary(staged):
    root,stage=staged
    template=root/'source'
    template.write_text(f"""#!/bin/bash
set -e
cd {root}
mkdir -p .deploy_tmp
exec 9>.deploy_tmp/compose_deploy.lock
flock() {{ :; }}
flock -n 9 || exit 1
DEPLOY_MODE="__DEPLOY_MODE__"
COMMIT_SHA="__COMMIT_SHA__"
DEPLOY_ID="__DEPLOY_ID__"
FUNDING_DEPLOY_ACTION="__FUNDING_DEPLOY_ACTION__"
test "$(cat docker-compose.yml)" = prior
# RELEASE EFFECTS
test "$(cat docker-compose.yml)" = next
""")
    target=root/'deploy'
    render_remote_deploy(source=template,output=target,commit_sha='a'*40,mode='full',
                         deploy_id='ABCD0001',funding_action='keep',inputs_root=stage)
    subprocess.run(['bash',str(target)],cwd=root,check=True)
    assert all((root/name).read_text()=='next' for name in files.inventory(stage,'full'))
    assert files.inventory(stage,'ai-tuner-trial')=={}
    assert len(files.inventory(stage,'calibrated-first-create'))==len(files.COMMON)


def test_ci_stages_host_inputs_before_render():
    workflow=Path('.github/workflows/deploy.yml').read_text()
    block=workflow.split('上传 docker-compose.yml（scp）')[1].split('生成并上传远程部署脚本')[0]
    for live in ['INSTALL_COMPOSE','/root/trading_system/scripts/', '/root/trading_system/$f',
                 '/root/trading_system/database/postgres/', '/root/trading_system/ai_tuner/ops/']:
        assert live not in block
    assert '--inputs-root' in workflow and '.deploy_tmp/inputs-' in block


def test_retire_only_old_known_terminal_backups(staged):
    from scripts.release_transaction import journal
    root,stage=staged
    manifest=files.inventory(stage,'full')
    with journal(root) as db:
        for i,phase in enumerate(['committed','apply','verify','undo','rolled_back','committed','committed'],1):
            key=f'ABCD{i:04d}'
            if i>1:
                import shutil
                shutil.copytree(stage,stage.with_name('inputs-'+key))
            for name in manifest:
                (root/name).write_text('prior')
            files.install(root,key,manifest)
            db.execute('INSERT INTO releases VALUES(?,?,?,0)',(key,'{}',phase))
        (stage/'foreign').write_text('keep')
        altered=stage.with_name('inputs-ABCD0005')/files.COMMON[0]
        altered.write_text('different')
        for _ in range(2):
            files.retire_inputs(root,db)
        assert (stage/'foreign').read_text()=='keep'
        assert not (stage/files.COMMON[0]).exists()
        assert altered.read_text()=='different'
        assert db.execute("SELECT COUNT(*) FROM files WHERE id='ABCD0001' AND old IS NULL "
                          "AND oldhash IS NOT NULL AND newhash IS NOT NULL").fetchone()==(len(manifest),)
        for i in (2,3,4,6,7):
            key=f'ABCD{i:04d}'
            assert (stage.with_name('inputs-'+key)/files.COMMON[0]).read_text()=='next'
            assert db.execute('SELECT old FROM files WHERE id=?',(key,)).fetchone()==(b'prior',)
