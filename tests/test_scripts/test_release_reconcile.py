"""外部结果不明时仅核对已发生事实，不重新执行脚本。"""
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import subprocess
import time

import pytest
from scripts import release_reconcile as reconcile
from scripts.release_transaction import Blocked


def digest(label):
    return hashlib.sha256(label.encode()).hexdigest()


def signature(key,role,data):
    return hmac.new(key,role.encode()+b'\x00'+reconcile.encode(data),hashlib.sha256).hexdigest()


@pytest.fixture
def incident(tmp_path):
    from scripts.render_remote_deploy import render_remote_deploy
    root=tmp_path/'project'
    root.mkdir()
    trust=tmp_path/'.release-attestors'
    trust.mkdir(mode=0o700)
    keys={}
    for role in ('auditor','operator'):
        keys[role]=secrets.token_bytes(32)
        key=trust/role
        key.write_bytes(keys[role])
        key.chmod(0o600)
    policy={'environment':'local','account':'offline','ttl':180,
            'targets':['files','image:hrs','database','roles']}
    (trust/'policy').write_bytes(reconcile.encode(policy))
    (trust/'policy').chmod(0o600)
    source=root/'source'
    source.write_text(f"""#!/bin/bash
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
echo once >> events
exit 33
""")
    script=root/'run'
    render_remote_deploy(source=source,output=script,mode='full',commit_sha='b'*40,
                         deploy_id='DEADBEEF',funding_action='keep')
    assert subprocess.run(['bash',str(script)]).returncode==33
    challenge=reconcile.challenge(root,'DEADBEEF')
    observed={name:digest(name+'-old') for name in policy['targets']}
    wanted={name:digest(name+'-new') for name in policy['targets']}
    proof={'challenge':challenge,'read_at':int(time.time()),'observed':observed}
    approval={'proof':hashlib.sha256(reconcile.encode(proof)).hexdigest(),
              'approved_at':int(time.time()),'state':'rolled_back','before':observed.copy(),'after':wanted}
    return root,keys,proof,approval


def recover(root,keys,proof,approval):
    package={'audit':proof,'approval':approval,'auditor_mac':signature(keys['auditor'],'audit',proof),
             'operator_mac':signature(keys['operator'],'approve',approval)}
    return reconcile.resolve(root,'DEADBEEF',reconcile.encode(package))


@pytest.mark.parametrize('fault',['wrong_actor','stale','mixed','scope','missing','pointer','rotation','bool'])
def test_unverified_recovery_remains_blocked(incident,fault):
    root,keys,proof,approval=incident
    if fault=='wrong_actor':
        keys['operator']=keys['auditor']
    if fault=='stale':
        proof['read_at']-=600
    if fault=='mixed':
        proof['observed']['roles']=approval['after']['roles']
    if fault=='scope':
        proof['challenge']['id']='00000000'
    if fault=='missing':
        for fields in (proof['observed'],approval['before'],approval['after']):
            fields.pop('database')
    if fault=='pointer':
        (root/'.release-transactions'/'active').write_text('a'*64)
    if fault=='rotation':
        (root.parent/'.release-attestors'/'operator').write_bytes(secrets.token_bytes(32))
    if fault=='bool':
        approval['approved_at']=True
    approval['proof']=hashlib.sha256(reconcile.encode(proof)).hexdigest()
    with pytest.raises(Blocked):
        recover(root,keys,proof,approval)
    assert (root/'events').read_text()=='once\n'


@pytest.mark.parametrize('state',['rolled_back','committed'])
def test_recovery_records_outcome_and_never_executes(incident,state):
    root,keys,proof,approval=incident
    if state=='committed':
        approval['state']=state
        proof['observed']=approval['after']
        approval['proof']=hashlib.sha256(reconcile.encode(proof)).hexdigest()
    assert recover(root,keys,proof,approval)==state
    assert recover(root,keys,proof,approval)==state
    assert (root/'events').read_text()=='once\n'


@pytest.mark.parametrize('pointer,state,allowed', [
    ('', 'rolled_back', False), ('before', 'rolled_back', True),
    ('before', 'committed', False), ('', 'committed', False),
])
def test_interruption_before_pending_pointer(incident,pointer,state,allowed):
    root,keys,proof,approval=incident
    old=proof['challenge']['plan']['changes'][0]['before']
    (root/'.release-transactions'/'active').write_text(old if pointer=='before' else pointer)
    approval['state']=state
    if state=='committed':
        proof['observed']=approval['after']
        approval['proof']=hashlib.sha256(reconcile.encode(proof)).hexdigest()
    if allowed:
        assert recover(root,keys,proof,approval)==state
    else:
        with pytest.raises(Blocked):
            recover(root,keys,proof,approval)


def test_unchanged_input_must_still_match_at_resolution(incident):
    from scripts import release_inputs as files
    root,keys,proof,approval=incident
    stage=root/'.deploy_tmp'/'inputs-DEADBEEF'
    for name in files.COMMON:
        for folder in (root,stage):
            target=folder/name
            target.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            target.write_text('same')
    files.install(root,'DEADBEEF',files.inventory(stage,'allocation-reconcile'))
    (root/files.COMMON[0]).write_text('changed after readback')
    with pytest.raises(Blocked):
        recover(root,keys,proof,approval)


@pytest.mark.parametrize('bad', [b'{}', b'{"ttl":1,"ttl":2}', b'null'])
def test_invalid_configured_policy_rejected_before_activation(incident,bad):
    from scripts.release_transaction import attestors
    root,*_=incident
    (root.parent/'.release-attestors'/'policy').write_bytes(bad)
    with pytest.raises(Blocked):
        attestors(root)
