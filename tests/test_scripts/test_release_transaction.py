"""本地文件制品与隔离命令演练，不调用容器或生产脚本。"""
import hashlib
from pathlib import Path
import subprocess

import pytest
from scripts import release_transaction as tx
from scripts.render_remote_deploy import render_remote_deploy


def put(root,data):
    sha=hashlib.sha256(data.encode()).hexdigest()
    (root/'objects'/sha).write_text(data)
    return sha


@pytest.fixture
def release(tmp_path):
    for folder in ('live','objects'):
        (tmp_path/folder).mkdir()
    changes=[]
    for name in ['hrs','ai-tuner','grid']:
        before = put(tmp_path, 'old.'+name)
        after = put(tmp_path, 'new.'+name)
        (tmp_path/'live'/name).write_text(before)
        changes.append(tx.Change(name,before,after))
    return tmp_path, tx.Plan('full','a'*40,'DEADBEEF','keep',tuple(changes))


def actual(path):
    return {p.name:p.read_text() for p in (path/'live').iterdir()}


def test_local_commit_and_no_replay(release):
    root,plan=release
    backend=tx.DirectoryRuntime(root)
    assert tx.run(root,plan,backend)=='committed'
    assert actual(root)=={c.name:c.after for c in plan.changes}
    assert tx.run(root,plan,backend)=='committed'
    with pytest.raises(tx.Blocked):
        tx.run(root,tx.Plan('full','b'*40,plan.deploy_id,'keep',plan.changes),backend)


def test_missing_or_corrupt_artifact_cannot_touch_prior(release):
    root,plan=release
    prior=actual(root)
    (root/'objects'/plan.changes[-1].after).write_text('tampered')
    with pytest.raises(tx.Blocked):
        tx.run(root,plan,tx.DirectoryRuntime(root))
    assert actual(root)==prior


@pytest.mark.parametrize('step',[0,1,2])
def test_lost_activation_ack_compensates_in_reverse_order(release,step):
    root,plan=release
    prior=actual(root)
    reverted=[]
    class Backend(tx.DirectoryRuntime):
        def activate(self,item):
            super().activate(item)
            if item==plan.changes[step]:
                raise OSError('ack')
        def revert(self,item):
            reverted.append(item.name)
            super().revert(item)
    with pytest.raises(tx.Blocked):
        tx.run(root,plan,Backend(root))
    assert actual(root)==prior
    assert reverted==[c.name for c in reversed(plan.changes[:step+1])]
    assert tx.run(root,plan,Backend(root))=='rolled_back'


def test_crash_before_ack_recovers_without_second_activation(release):
    root,plan=release
    prior=actual(root)
    class Crash(tx.DirectoryRuntime):
        def activate(self,item):
            super().activate(item)
            raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        tx.run(root,plan,Crash(root))
    with pytest.raises(tx.Blocked):
        tx.run(root,tx.Plan('full','b'*40,'DEADCAFE','keep',plan.changes),Crash(root))
    assert tx.run(root,plan,Crash(root))=='rolled_back'
    assert actual(root)==prior


def test_foreign_replacement_never_reverted(release):
    root,plan=release
    class Drift(tx.DirectoryRuntime):
        def activate(self,item):
            (root/'live'/item.name).write_text('f'*64)
            raise ValueError()
    with pytest.raises(tx.Blocked):
        tx.run(root,plan,Drift(root))
    with pytest.raises(tx.Blocked):
        tx.run(root,plan,tx.DirectoryRuntime(root))
    assert actual(root)['hrs']=='f'*64


@pytest.mark.parametrize('mode',sorted(tx.MODES))
def test_every_rendered_mode_is_journaled_and_not_repeated(tmp_path,mode):
    template=tmp_path/'template'
    template.write_text('''#!/bin/bash
set -e
cd /root/trading_system
mkdir -p .deploy_tmp
exec 9>.deploy_tmp/compose_deploy.lock
flock() { :; }
flock -n 9 || exit 1
DEPLOY_MODE="__DEPLOY_MODE__"
COMMIT_SHA="__COMMIT_SHA__"
DEPLOY_ID="__DEPLOY_ID__"
FUNDING_DEPLOY_ACTION="__FUNDING_DEPLOY_ACTION__"
echo "$DEPLOY_MODE" >> events
'''.replace('/root/trading_system',str(tmp_path)))
    script=tmp_path/'run.sh'
    render_remote_deploy(source=template,output=script,mode=mode,commit_sha='a'*40,
                         deploy_id='01234567',funding_action='keep')
    for _ in range(2):
        subprocess.run(['bash',str(script)],cwd=tmp_path,check=True)
    assert (tmp_path/'events').read_text()==mode+'\n'


def test_unattempted_target_swapped_to_candidate_must_not_be_reverted(release):
    root,plan=release
    class Interference(tx.DirectoryRuntime):
        def activate(self,item):
            super().activate(item)
            second=plan.changes[1]
            (root/'live'/second.name).write_text(second.after)
    with pytest.raises(tx.Blocked):
        tx.run(root,plan,Interference(root))
    assert actual(root)['ai-tuner']==plan.changes[1].after
    assert actual(root)['hrs']==plan.changes[0].before


def render_stub(tmp_path,deploy_id,body):
    source=tmp_path/'template.sh'
    source.write_text(f"""#!/bin/bash
set -e
cd {tmp_path}
mkdir -p .deploy_tmp
exec 9>.deploy_tmp/compose_deploy.lock
flock() {{ :; }}
flock -n 9 || exit 1
DEPLOY_MODE="__DEPLOY_MODE__"
COMMIT_SHA="__COMMIT_SHA__"
DEPLOY_ID="__DEPLOY_ID__"
FUNDING_DEPLOY_ACTION="__FUNDING_DEPLOY_ACTION__"
{body}
""")
    path=tmp_path/(deploy_id+'.sh')
    render_remote_deploy(source=source,output=path,mode='full',commit_sha='b'*40,
                         deploy_id=deploy_id,funding_action='keep')
    return path


def test_failed_preflight_is_not_an_unknown_activation(tmp_path):
    path=render_stub(tmp_path,'DEADBEEF','exit 33\n# RELEASE EFFECTS\necho unexpected >> events')
    assert subprocess.run(['bash',str(path)]).returncode==33
    assert not (tmp_path/'events').exists()
    follow=render_stub(tmp_path,'DEADCAFE','echo once >> events')
    assert subprocess.run(['bash',str(follow)]).returncode==0


def test_failed_external_write_blocks_replay_and_other_releases(tmp_path):
    path=render_stub(tmp_path,'DEADBEEF','echo once >> events\nexit 255')
    assert subprocess.run(['bash',str(path)]).returncode==255
    assert subprocess.run(['bash',str(path)]).returncode!=0
    other=render_stub(tmp_path,'DEADCAFE','echo duplicate >> events')
    assert subprocess.run(['bash',str(other)]).returncode!=0
    assert (tmp_path/'events').read_text()=='once\n'


def test_tampered_script_never_starts(tmp_path):
    path=render_stub(tmp_path,'DEADBEEF','echo once >> events')
    path.write_text(path.read_text().replace('echo once','echo twice'))
    assert subprocess.run(['bash',str(path)]).returncode!=0
    assert not (tmp_path/'events').exists()


@pytest.mark.parametrize('replacement',['true # flock -n 9','flock -n 9 || exit 1\nflock -n 9 || exit 1','flock -n 9 || true'])
def test_ambiguous_lock_rejected(tmp_path,replacement):
    from scripts.render_remote_deploy import RenderError
    render_stub(tmp_path,'DEADBEEF','true')
    template=tmp_path/'template.sh'
    template.write_text(template.read_text().replace('flock -n 9 || exit 1',replacement))
    with pytest.raises(RenderError):
        render_remote_deploy(source=template,output=tmp_path/'bad',mode='full',commit_sha='a'*40,
                             deploy_id='DEADBEEF',funding_action='keep')


@pytest.mark.parametrize('change',['delete','stale','fake_success'])
def test_lost_external_receipt_never_means_no_effects(tmp_path,change):
    path=render_stub(tmp_path,'DEADBEEF','echo first >> events\nexit 255')
    assert subprocess.run(['bash',str(path)]).returncode==255
    active=tmp_path/'.release-transactions'/'active'
    if change=='delete':
        active.unlink()
    elif change=='stale':
        active.write_text(hashlib.sha256(b'initial').hexdigest())
    else:
        active.write_text(active.read_text().removeprefix('pending-'))
    assert subprocess.run(['bash',str(path)]).returncode!=0
    other=render_stub(tmp_path,'DEADCAFE','echo duplicate >> events')
    assert subprocess.run(['bash',str(other)]).returncode!=0
    assert (tmp_path/'events').read_text()=='first\n'
