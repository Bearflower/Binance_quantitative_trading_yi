import copy
import importlib.util
import json
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[2]
def reviewed_plan():
    plan=json.loads((ROOT/'deployment/hrs-evidence-close/plan.json').read_text())
    for spec in plan['services']:
        spec.setdefault('runtime_fingerprint','f'*64)
        spec.setdefault('readonly_config_sha256',{})
    return plan
def module(name):
    path = ROOT / 'deployment/hrs-evidence-close' / (name + '.py')
    assert path.exists(), 'release module must exist'
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result

def candidate_spec(m):
    return next(s for s in reviewed_plan()['services'] if s['container']=='trading_system-hrs-acceptance')

def old():
    return {'Name':'/trading_system-hrs-acceptance','Config':{'Image':'old','Env':['TOKEN=secret','HRS_ACCEPTANCE_MAX_SOURCE_PAYLOAD_BYTES=8388608'],'Cmd':['python','-m','strategies.hrs.acceptance_report','--interval','900'],'Labels':{'codex.runtime.source':'old','codex.xau.source':'old'},'Hostname':'old'}, 'HostConfig':{'Memory':268435456,'RestartPolicy':{'Name':'unless-stopped','MaximumRetryCount':0},'Binds':['/data:/app/data:rw']},'NetworkSettings':{'Networks':{'default':{'Aliases':['hrs-acceptance']}}}}

def test_clone_only_adds_whitelisted_env_and_preserves_runtime():
    m=module('activate'); before=old(); original=copy.deepcopy(before)
    body=m.candidate_body(before,'sha256:'+'b'*64,'a'*40,candidate_spec(m))
    assert before==original
    assert body['Env']==before['Config']['Env']+[m.SOURCE_KEY+'=8388608','HRS_IMAGE_REVISION='+'a'*40]
    assert body['Labels']['org.opencontainers.image.revision']=='a'*40
    assert body['Labels']['codex.hrs_evidence_close.source']=='a'*40
    assert body['Labels']['codex.hrs_evidence_close.service']=='hrs-acceptance'
    assert body['Labels']['codex.hrs_evidence_close.base_image']==candidate_spec(m)['base_image']
    assert not any(k in body['Labels'] for k in ('codex.runtime.source','codex.xau.source'))
    assert body['Cmd']==before['Config']['Cmd']
    assert body['HostConfig']['Memory']==268435456
    assert body['HostConfig']['Binds']==before['HostConfig']['Binds']
    assert body['HostConfig']['RestartPolicy']['Name']=='no'

@pytest.mark.parametrize('env',[{'OTHER':'1'},{'HRS_PROTECTION_MAX_SOURCE_PAYLOAD_BYTES':'4194303'},{'HRS_PROTECTION_MAX_SOURCE_PAYLOAD_BYTES':'8388609'},{'HRS_PROTECTION_MAX_SOURCE_PAYLOAD_BYTES':'oops'}])
def test_rejects_unreviewed_environment(env):
    m=module('activate')
    with pytest.raises(RuntimeError): m.candidate_body(old(),'sha256:'+'b'*64,'a'*40,dict(candidate_spec(m),runtime_env=env))

def test_plan_is_closed_and_rejects_unpinned_or_extra_files():
    m=module('prepare'); plan=reviewed_plan(); m.validate_plan(plan)
    for mutate in [lambda p:p['services'].append(copy.deepcopy(p['services'][0])),lambda p:p['services'][0].update(base_image='ubuntu:latest'),lambda p:p['services'][0]['files'].update({'shared/db.py':'a'*64}),lambda p:p.update(permission_manifest_sha256='bad')]:
        bad=copy.deepcopy(plan); mutate(bad)
        with pytest.raises(RuntimeError): m.validate_plan(bad)

def test_two_contexts_have_distinct_pins_old_hash_checks_and_four_line_version(tmp_path):
    m=module('prepare'); plan=reviewed_plan()
    m.prepare(ROOT,tmp_path,plan,{'GITHUB_SHA':'a'*40,'GITHUB_RUN_NUMBER':'12','GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'2'})
    for spec in plan['services']:
        folder=tmp_path/spec['name']; docker=(folder/'Dockerfile').read_text()
        assert docker.startswith('FROM '+spec['base_image']+'\n')
        assert 'LABEL codex.hrs_evidence_close.service='+spec['name'] in docker
        assert 'LABEL codex.hrs_evidence_close.base_image='+spec['base_image'] in docker
        assert all(h in docker for h in spec['files'].values())
        assert len((folder/'VERSION').read_text().splitlines())==4
        assert 'BUILD_RUN_ATTEMPT=2\n' in (folder/'VERSION').read_text()
        assert set(json.loads((folder/'expected.json').read_text()))==set(spec['files'])

def test_invalid_source_and_arbitrary_image_rejected():
    m=module('activate')
    with pytest.raises(RuntimeError):m.validate_identity('main',{})
    with pytest.raises(RuntimeError):m.validate_identity('a'*40,{'hrs':'ubuntu:latest','hrs-acceptance':'ubuntu:latest'})

def test_predecessor_recheck_detects_live_memory_and_environment_drift():
    m=module('activate'); original=old(); original.update(Id='old-id', Image='old-image')
    m.validate_predecessor(original, copy.deepcopy(original))
    for part, key, value in [('HostConfig','Memory',0), ('Config','Env',['TOKEN=changed'])]:
        changed=copy.deepcopy(original); changed[part][key]=value
        with pytest.raises(RuntimeError):m.validate_predecessor(original,changed)

def test_mounts_cannot_hide_overlay_and_env_bounds_are_inclusive():
    m=module('activate')
    for value in ('4194304','8388608'):
        spec=dict(candidate_spec(m),runtime_env={m.SOURCE_KEY:value})
        m.candidate_body(old(),'sha256:'+'b'*64,'a'*40,spec)
    predecessor=old(); predecessor['HostConfig']['Binds'].append('/src:/app/strategies:ro')
    with pytest.raises(RuntimeError):m.candidate_body(predecessor,'sha256:'+'b'*64,'a'*40,spec)

def test_failed_command_keeps_private_stderr_without_exposing_it(tmp_path, monkeypatch):
    m=module('activate'); m.EVIDENCE=tmp_path
    import subprocess
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**kw:subprocess.CompletedProcess(a,1,'user=secret','password=secret'))
    with pytest.raises(RuntimeError) as exc:m.run('false')
    assert 'secret' not in str(exc.value)
    evidence=next(tmp_path.glob('command-*.json'))
    assert json.loads(evidence.read_text())['stderr']=='password=secret'
    assert evidence.stat().st_mode & 0o777 == 0o600

def test_workflow_has_no_push_trigger_and_dispatch_is_exact_tag_sha():
    text=(ROOT/'.github/workflows/hrs-evidence-close-release.yml').read_text()
    assert '\n  push:' not in text
    assert 'fetch-depth: 0' in text
    assert 'test "$GITHUB_SHA" = "$EXPECTED_SHA"' in text
    assert 'git merge-base --is-ancestor "$EXPECTED_SHA" origin/main' in text
    assert 'refs/tags/codex/hrs-evidence-close-*' in text
    assert 'service: [hrs, hrs-acceptance]' in text
    assert 'CREATE ROLE trading_user NOLOGIN' in text
    assert '--env\',\'prod\'' in (ROOT/'deployment/hrs-evidence-close/activate.py').read_text()

def test_production_manifest_drift_blocks_audit(tmp_path):
    m=module('activate'); manifest=tmp_path/'permissions.json'; manifest.write_text('{}')
    with pytest.raises(RuntimeError, match='manifest'):
        m.validate_manifest(manifest,'0'*64)
    import hashlib
    m.validate_manifest(manifest,hashlib.sha256(manifest.read_bytes()).hexdigest())


def test_image_metadata_rejects_cross_service_digest_and_wrong_base():
    m=module('activate'); plan=reviewed_plan(); spec=plan['services'][0]
    image='ghcr.io/bearflower/trading-hrs@sha256:'+'b'*64
    labels={'org.opencontainers.image.revision':'a'*40,'codex.hrs_evidence_close.service':spec['name'],'codex.hrs_evidence_close.base_image':spec['base_image']}
    metadata={'Id':'sha256:'+'c'*64,'Created':'2026-12-02T00:00:00Z','RepoDigests':[image],'Config':{'Labels':labels}}
    m.validate_image_metadata(metadata,image,'a'*40,spec)
    for key,value in [('codex.hrs_evidence_close.service','hrs-acceptance'),('codex.hrs_evidence_close.base_image','sha256:'+'d'*64)]:
        bad=copy.deepcopy(metadata);bad['Config']['Labels'][key]=value
        with pytest.raises(RuntimeError):m.validate_image_metadata(bad,image,'a'*40,spec)

class FakeDocker:
    def __init__(self, m, root, plan, failure):
        self.m=m; self.root=root; self.plan=plan; self.failure=failure; self.containers={};self.calls=[];self.created=0;self.failed=False;self.audits=0
        self.source='a'*40
        self.images={s['name']:'ghcr.io/bearflower/trading-hrs@sha256:'+str(i+1)*64 for i,s in enumerate(plan['services'])}
        self.version=m._prepare.version_text(self.source,'12','123','2').strip()
        for i,s in enumerate(plan['services']):
            item=old(); item['Name']='/'+s['container'];item['Config']['Cmd']=s['command'];item['HostConfig']['Memory']=s['memory'];item['Config']['Env']=['TOKEN=secret']+[k+'='+v for k,v in s['current_budget_env'].items()]
            item.update(Id='old-'+s['name'],Image='sha256:'+str(i+3)*64,State={'Running':True,'OOMKilled':False,'StartedAt':'before','Health':{'Status':'healthy'}},RestartCount=0)
            item['Config']['Image']=item['Image'];self.containers[item['Id']]=item
            s['runtime_fingerprint']=m.runtime_fingerprint(item);s['readonly_config_sha256']={}
        for name in ('trading_system-kline','trading_system-kline-monitor'):
            item=copy.deepcopy(next(iter(self.containers.values())));item.update(Id=name,Name='/'+name);self.containers[name]=item
        self.protected_reads=0
    def inspect(self,name):
        for row in self.containers.values():
            if row['Id']==name or row['Name']=='/'+name:return copy.deepcopy(row)
        raise RuntimeError('not found')
    def mutable(self,name):
        return self.containers[self.inspect(name)['Id']]
    def create(self,name,body):
        self.created+=1
        if self.failure=='create2' and self.created==2:raise RuntimeError('injected create')
        ident='new-'+str(self.created)
        row={'Id':ident,'Name':'/'+name,'Image':body['Image'],'Config':{k:copy.deepcopy(v) for k,v in body.items() if k not in ('HostConfig','NetworkingConfig')},'HostConfig':copy.deepcopy(body['HostConfig']),'NetworkSettings':{'Networks':copy.deepcopy(body['NetworkingConfig']['EndpointsConfig'])},'State':{'Running':False,'OOMKilled':False,'StartedAt':'','Health':{'Status':'healthy'}},'RestartCount':0}
        # Docker merges image LABEL defaults into explicitly supplied container labels.
        spec=self.plan['services'][self.created-1]
        image_labels={'codex.hrs_evidence_close.service':spec['name'],
                      'codex.hrs_evidence_close.base_image':spec['base_image']}
        row['Config']['Labels']={**image_labels,**row['Config']['Labels']}
        self.containers[ident]=row;return ident
    def hashes(self,name,algorithm='sha256sum'):
        row=self.inspect(name)
        if row['Id'].startswith('old-'):
            return next(s['files'] for s in self.plan['services'] if row['Id']=='old-'+s['name'])
        import hashlib
        return {p:getattr(hashlib,'md5' if algorithm=='md5sum' else 'sha256')((self.m.BUNDLE/p).read_bytes()).hexdigest() for p in self.m.FILES}
    def run(self,*args,**kw):
        self.calls.append(args)
        if args[0]=='python3':
            self.audits+=1
            return json.dumps({'ok':not (self.failure=='audit' and self.audits==3),'issues':[]})
        assert args[0]=='docker',args
        op=args[1]
        if op=='ps':
            names={r['Name'].lstrip('/') for r in self.containers.values() if r['State']['Running']}
            if self.failure=='protected-set' and any(r['Id'].startswith('new-') and r['State']['Running'] for r in self.containers.values()): names.add('unexpected-writer')
            if self.failure=='protected-config' and any(r['Id'].startswith('new-') and r['State']['Running'] for r in self.containers.values()):self.containers['trading_system-kline']['Config']['Env'].append('DRIFT=1')
            return '\n'.join(sorted(names))
        if op=='image':
            image=args[-1]
            for i,s in enumerate(self.plan['services']):
                if image==s['base_image']:return json.dumps([{'Id':'sha256:'+str(i+3)*64,'RepoDigests':[image]}])
                if image==self.images[s['name']]:return json.dumps([{'Id':'sha256:'+str(i+5)*64,'Created':'now','RepoDigests':[image],'Config':{'Labels':{'org.opencontainers.image.revision':self.source,'codex.hrs_evidence_close.service':s['name'],'codex.hrs_evidence_close.base_image':s['base_image']}}}])
            raise AssertionError(image)
        if op=='pull':return ''
        if op=='run':
            if '/app/VERSION' in args:return self.version
            import hashlib
            return '\n'.join(hashlib.sha256((self.m.BUNDLE/p).read_bytes()).hexdigest()+'  /app/'+p for p in self.m.FILES)
        if op=='exec':return self.version
        if op=='update':
            row=self.mutable(args[-1]); policy=args[2].split('=',1)[1]
            if self.failure=='restart' and row['Id'].startswith('new-') and policy!='no':raise RuntimeError('injected restart')
            if self.failure=='rollback-restart' and self.failed and row['Id'].startswith('old-') and policy!='no':raise RuntimeError('injected old restart')
            row['HostConfig']['RestartPolicy']={'Name':policy,'MaximumRetryCount':0};return ''
        if op=='stop':
            row=self.mutable(args[-1])
            if self.failure=='stop' and row['Id']=='new-1':raise RuntimeError('injected stop')
            row['State']['Running']=False;return ''
        if op=='rename':
            row=self.mutable(args[2])
            if self.failure=='rename' and row['Id']=='new-1' and '-failed-' in args[3]:raise RuntimeError('injected rename')
            if any(x['Name']=='/'+args[3] and x['Id']!=row['Id'] for x in self.containers.values()):raise RuntimeError('name occupied')
            row['Name']='/'+args[3];return ''
        if op=='start':
            row=self.mutable(args[2]); fail=(self.failure in ('start1','rollback-restart') and row['Id']=='new-1') or (self.failure=='start2' and row['Id']=='new-2')
            if fail:self.failed=True;raise RuntimeError('injected start')
            row['State'].update(Running=True,StartedAt='after');return ''
        raise AssertionError(args)

def drive_release(tmp_path,monkeypatch,failure):
    m=module('activate'); bundle=tmp_path/'bundle';root=tmp_path/'production';bundle.mkdir();root.mkdir()
    plan=reviewed_plan()
    for p in m.FILES:
        dest=bundle/p;dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes((ROOT/p).read_bytes())
    manifest=root/'database/postgres/permissions.json';manifest.parent.mkdir(parents=True);manifest.write_bytes((ROOT/'database/postgres/permissions.json').read_bytes())
    import hashlib
    plan['permission_manifest_sha256']=hashlib.sha256(manifest.read_bytes()).hexdigest()
    monkeypatch.setattr(m,'ROOT',root);monkeypatch.setattr(m,'BUNDLE',bundle)
    fake=FakeDocker(m,root,plan,failure)
    dest=bundle/'deployment/hrs-evidence-close/plan.json';dest.parent.mkdir(parents=True);dest.write_text(json.dumps(plan))
    monkeypatch.setattr(m,'inspect',fake.inspect);monkeypatch.setattr(m,'run',fake.run);monkeypatch.setattr(m,'create_container',fake.create);monkeypatch.setattr(m,'file_hashes',fake.hashes)
    monkeypatch.setattr(m,'config_mount_hashes',lambda old:{})
    import subprocess
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k:subprocess.CompletedProcess(a,0,'event=hrs_acceptance_report_written status=PENDING' if a[0][-1]=='new-2' else 'healthy startup',''))
    def registry(rows,state,success):
        if success and failure in ('register','stop','rename'):raise RuntimeError('injected registry')
    monkeypatch.setattr(m,'register',registry)
    monkeypatch.setattr(m.sys,'argv',['activate.py',fake.source,json.dumps(fake.images),'12','123','2'])
    return m,fake,root/'.releases'/('hrs-evidence-close-'+fake.source)

@pytest.mark.parametrize('failure',['create2','start1','start2','restart','register','audit','protected-set','protected-config'])
def test_main_faults_restore_both_predecessors(tmp_path,monkeypatch,failure):
    m,fake,state=drive_release(tmp_path,monkeypatch,failure)
    with pytest.raises(RuntimeError):m.main()
    for s in fake.plan['services']:
        row=fake.inspect(s['container'])
        assert row['Id']=='old-'+s['name']
        assert row['State']['Running'] and row['State']['Health']['Status']=='healthy'
        assert row['HostConfig']['RestartPolicy']['Name']=='unless-stopped'
    assert not any(r['State']['Running'] for r in fake.containers.values() if r['Id'].startswith('new-'))
    assert (state/'rollback.json').exists()
    assert not (state/'verified.json').exists()

def test_main_candidate_stop_failure_never_starts_second_writer(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'stop')
    with pytest.raises(RuntimeError,match='hard'):m.main()
    assert fake.inspect('new-1')['State']['Running']
    assert not fake.inspect('old-hrs')['State']['Running']
    report=json.loads((state/'rollback.json').read_text())
    assert report['hard_failure']

def test_main_rollback_restart_failure_is_recorded_but_name_restore_still_runs(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'rollback-restart')
    with pytest.raises(RuntimeError,match='hard'):m.main()
    assert fake.inspect('old-hrs')['Name']=='/trading_system-hrs'
    assert json.loads((state/'rollback.json').read_text())['hard_failure']


def test_main_rename_failure_still_restores_old_restart_and_starts_old_id(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'rename')
    with pytest.raises(RuntimeError,match='hard'):m.main()
    old=fake.inspect('old-hrs')
    assert old['State']['Running'] and old['HostConfig']['RestartPolicy']['Name']=='unless-stopped'
    assert not fake.inspect('new-1')['State']['Running']
    report=json.loads((state/'rollback.json').read_text())
    steps=next(s['steps'] for s in report['services'] if s['service']=='trading_system-hrs')
    assert any(s['step']=='old-restore-name' and not s['ok'] for s in steps)
    assert any(s['step']=='old-start' and s['ok'] for s in steps)

def test_reviewed_runtime_rejects_historical_pin_drift_and_ro_content(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'none')
    item=fake.inspect('old-hrs');spec=fake.plan['services'][0]
    for key,value in [('runtime_fingerprint','0'*64),('memory',1),('command',['wrong']),('current_budget_env',{'HRS_ACCEPTANCE_MAX_SOURCE_PAYLOAD_BYTES':'1'}),('readonly_config_sha256',{'/config':'0'*64})]:
        bad=copy.deepcopy(spec);bad[key]=value
        with pytest.raises(RuntimeError):m.reviewed_runtime(item,bad)

def test_readonly_mount_hashes_have_type_domains_and_reject_symlinks(tmp_path):
    m=module('activate');path=tmp_path/'config';path.write_text('hello');item=old();item['HostConfig']['Binds']=[str(path)+':/app/config:ro']
    import hashlib
    assert m.config_mount_hashes(item)=={str(path):hashlib.sha256(b'file-v1\0hello').hexdigest()}
    path.unlink();path.mkdir();file=path/'a';file.write_text('hello')
    first=m.config_mount_hashes(item);file.write_text('changed');assert m.config_mount_hashes(item)!=first
    link=path/'link';link.symlink_to(file)
    with pytest.raises(RuntimeError,match='symlink'):m.config_mount_hashes(item)

def test_main_success_and_review_pin_drift_before_create(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'none')
    m.main()
    assert all(fake.inspect(s['container'])['Id'].startswith('new-') for s in fake.plan['services'])
    assert (state/'verified.json').exists()


@pytest.mark.parametrize('key,value',[('runtime_fingerprint',None),('runtime_fingerprint','bad'),('readonly_config_sha256',None),('readonly_config_sha256',{'relative':'a'*64}),('readonly_config_sha256',{'/config':'bad'})])
def test_plan_requires_reviewed_runtime_and_readonly_pins(key,value):
    m=module('prepare');plan=reviewed_plan();plan['services'][0][key]=value
    with pytest.raises(RuntimeError):m.validate_plan(plan)

def test_main_rejects_reviewed_runtime_drift_before_any_candidate(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'none')
    fake.containers['old-hrs']['HostConfig']['Memory']=123
    with pytest.raises(RuntimeError):m.main()
    assert fake.created==0
    assert not any(c[0:2]==('docker','stop') for c in fake.calls)

def test_main_rechecks_readonly_content_immediately_before_second_stop(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'none')
    def configs(old):
        if old['Id']=='old-hrs-acceptance' and fake.containers.get('new-1',{}).get('State',{}).get('Running'):
            return {'/changed':'f'*64}
        return {}
    monkeypatch.setattr(m,'config_mount_hashes',configs)
    with pytest.raises(RuntimeError):m.main()
    assert not any(c[0:2]==('docker','stop') and c[-1]=='old-hrs-acceptance' for c in fake.calls)
    assert fake.inspect('trading_system-hrs')['Id']=='old-hrs'
    assert fake.inspect('trading_system-hrs-acceptance')['Id']=='old-hrs-acceptance'

def test_shared_readonly_drift_blocks_old_writer_restart_and_reports_hard_failure(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'none')
    drifted=False
    def shared_configs(old):
        nonlocal drifted
        if fake.containers.get('new-1',{}).get('State',{}).get('StartedAt')=='after':drifted=True
        return {'/shared-config':'f'*64} if drifted else {}
    monkeypatch.setattr(m,'config_mount_hashes',shared_configs)
    with pytest.raises(RuntimeError,match='hard'):m.main()
    old=fake.inspect('old-hrs')
    assert old['Name']=='/trading_system-hrs'
    assert not old['State']['Running']
    assert old['HostConfig']['RestartPolicy']['Name']=='no'
    assert not any(r['State']['Running'] for r in fake.containers.values() if r['Id'].startswith('new-'))
    assert not any(c[0:2]==('docker','start') and c[-1]=='old-hrs' for c in fake.calls)
    report=json.loads((state/'rollback.json').read_text())
    assert report['hard_failure']
    steps=next(r['steps'] for r in report['services'] if r['service']=='trading_system-hrs')
    assert any(s['step']=='old-readonly-config-safety' and not s['ok'] for s in steps)
    assert any(s['step']=='old-restore-name' and s['ok'] for s in steps)

def test_restore_verification_rechecks_readonly_source_hashes(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'none')
    state.mkdir(parents=True)
    monkeypatch.setattr(m,'config_mount_hashes',lambda old:{'/shared-config':'f'*64})
    row={'old':fake.inspect('old-hrs'),'spec':fake.plan['services'][0]}
    with pytest.raises(RuntimeError,match='read-only'):m.verify_old_restored(row,state)

def test_readonly_hash_capture_failure_keeps_cleanup_independent_and_old_stopped(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'register')
    def configs(old):
        if fake.containers.get('new-1',{}).get('State',{}).get('StartedAt')=='after':raise OSError('unreadable shared config')
        return {}
    monkeypatch.setattr(m,'config_mount_hashes',configs)
    with pytest.raises(RuntimeError,match='hard'):m.main()
    assert not fake.inspect('old-hrs')['State']['Running']
    assert fake.inspect('old-hrs')['HostConfig']['RestartPolicy']['Name']=='no'
    assert fake.inspect('old-hrs')['Name']=='/trading_system-hrs'
    assert not any(r['State']['Running'] for r in fake.containers.values() if r['Id'].startswith('new-'))


def inventory_item(status='created'):
    return {'Id':'candidate','Name':'/candidate','HostConfig':{'RestartPolicy':{'Name':'no','MaximumRetryCount':0}},
            'State':{'Status':status,'Running':False,'Restarting':False,'Paused':False,'Dead':False,
                     'OOMKilled':False,'ExitCode':0,'Error':'','Pid':0,
                     'StartedAt':'0001-01-01T00:00:00Z' if status=='created' else '2026-12-03T01:00:00Z'}}

@pytest.mark.parametrize('status,lifecycle',[('created','standby'),('exited','retired')])
def test_register_classifies_created_and_exited_without_deleting_history(tmp_path,monkeypatch,status,lifecycle):
    m=module('activate');monkeypatch.setattr(m,'ROOT',tmp_path)
    registry=tmp_path/'.ops/container_retirements.json';registry.parent.mkdir();registry.write_text(json.dumps({'entries':[{'historical':'kept'}]}))
    state=tmp_path/'evidence';state.mkdir();item=inventory_item(status)
    import sys,types
    def lifecycle_entry(container,**kwargs):
        assert kwargs['lifecycle']==lifecycle
        return {'id':container['Id'],**kwargs}
    monkeypatch.setitem(sys.modules,'inspection_container_inventory',types.SimpleNamespace(lifecycle_entry=lifecycle_entry,partition=lambda containers,value:([],[],[])))
    monkeypatch.setattr(m,'inspect',lambda name:copy.deepcopy(item))
    monkeypatch.setattr(m,'run',lambda *a,**k:'candidate' if a[1]=='ps' else json.dumps([item]))
    m.register([{'new_id':'candidate','spec':{'container':'trading_system-hrs'}}],state,False)
    entries=json.loads(registry.read_text())['entries']
    assert entries[0]=={'historical':'kept'} and entries[1]['lifecycle']==lifecycle

@pytest.mark.parametrize('changes',[
    {'Status':'running','Running':True}, {'Status':'exited','ExitCode':1},
    {'Status':'created','StartedAt':'2026-12-03T01:00:00Z'}, {'Status':'created','ExitCode':137},
    {'Status':'exited','OOMKilled':True}, {'Status':'restarting','Restarting':True},
])
def test_register_rejects_unsafe_candidate_state_without_registry_write(tmp_path,monkeypatch,changes):
    m=module('activate');monkeypatch.setattr(m,'ROOT',tmp_path)
    registry=tmp_path/'.ops/container_retirements.json';registry.parent.mkdir();original=json.dumps({'entries':[]});registry.write_text(original)
    state=tmp_path/'evidence';state.mkdir();item=inventory_item();item['State'].update(changes)
    import sys,types
    monkeypatch.setitem(sys.modules,'inspection_container_inventory',types.SimpleNamespace(lifecycle_entry=lambda *a,**k:{},partition=lambda *a:([],[],[])))
    monkeypatch.setattr(m,'inspect',lambda name:copy.deepcopy(item))
    monkeypatch.setattr(m,'run',lambda *a,**k:'candidate' if a[1]=='ps' else json.dumps([item]))
    with pytest.raises(RuntimeError):m.register([{'new_id':'candidate','spec':{'container':'trading_system-hrs'}}],state,False)
    assert registry.read_text()==original

def test_image_label_merge_still_rejects_unreviewed_label_and_config_drift():
    m=module('activate');spec=candidate_spec(m);body=m.candidate_body(old(),'sha256:'+'b'*64,'a'*40,spec)
    actual={'Config':{k:copy.deepcopy(v) for k,v in body.items() if k not in ('HostConfig','NetworkingConfig')},
            'HostConfig':copy.deepcopy(body['HostConfig']),
            'NetworkSettings':{'Networks':copy.deepcopy(body['NetworkingConfig']['EndpointsConfig'])}}
    actual['Config']['Labels']={'codex.hrs_evidence_close.service':spec['name'],'codex.hrs_evidence_close.base_image':spec['base_image'],**actual['Config']['Labels']}
    m.runtime(actual,body)
    for mutate in (lambda row:row['Config']['Labels'].update({'unexpected':'label'}),lambda row:row['HostConfig'].update(Memory=1)):
        changed=copy.deepcopy(actual);mutate(changed)
        with pytest.raises(RuntimeError):m.runtime(changed,body)

def test_register_preserves_real_nonzero_exit_for_retired_long_running_predecessor(tmp_path,monkeypatch):
    m=module('activate');monkeypatch.setattr(m,'ROOT',tmp_path)
    registry=tmp_path/'.ops/container_retirements.json';registry.parent.mkdir();registry.write_text(json.dumps({'entries':[]}))
    state=tmp_path/'evidence';state.mkdir();item=inventory_item('exited');item['State']['ExitCode']=137
    import sys,types
    def lifecycle_entry(container,**kwargs):
        assert kwargs['lifecycle']=='retired'
        return {'exit_code':container['State']['ExitCode'],**kwargs}
    monkeypatch.setitem(sys.modules,'inspection_container_inventory',types.SimpleNamespace(lifecycle_entry=lifecycle_entry,partition=lambda *a:([],[],[])))
    monkeypatch.setattr(m,'inspect',lambda name:copy.deepcopy(item))
    monkeypatch.setattr(m,'run',lambda *a,**k:'candidate' if a[1]=='ps' else json.dumps([item]))
    m.register([{'old':{'Id':'old'},'spec':{'container':'trading_system-hrs'}}],state,True)
    entry=json.loads(registry.read_text())['entries'][0]
    assert entry['lifecycle']=='retired' and entry['exit_code']==137

def test_register_preserves_global_partition_blocker(tmp_path,monkeypatch):
    m=module('activate');monkeypatch.setattr(m,'ROOT',tmp_path)
    registry=tmp_path/'.ops/container_retirements.json';registry.parent.mkdir();original=json.dumps({'entries':[]});registry.write_text(original)
    state=tmp_path/'evidence';state.mkdir();item=inventory_item()
    import sys,types
    monkeypatch.setitem(sys.modules,'inspection_container_inventory',types.SimpleNamespace(
        lifecycle_entry=lambda *a,**k:{'lifecycle':k['lifecycle']},
        partition=lambda *a:([],[],['existing successor unhealthy'])))
    monkeypatch.setattr(m,'inspect',lambda name:copy.deepcopy(item))
    monkeypatch.setattr(m,'run',lambda *a,**k:'candidate' if a[1]=='ps' else json.dumps([item]))
    with pytest.raises(RuntimeError,match='registry validation failed'):
        m.register([{'new_id':'candidate','spec':{'container':'trading_system-hrs'}}],state,False)
    assert registry.read_text()==original


def fresh_log_clock(m,monkeypatch):
    clock=[0.0]
    monkeypatch.setattr(m.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(m.time,'sleep',lambda delay:clock.__setitem__(0,clock[0]+delay))
    return clock

def test_main_waits_for_new_acceptance_report_despite_warm_healthy_file(tmp_path,monkeypatch):
    m,fake,state=drive_release(tmp_path,monkeypatch,'none');clock=fresh_log_clock(m,monkeypatch)
    observed=[];pages=iter(['','event=pool_connected','event=hrs_acceptance_report_written status=PENDING'])
    import subprocess
    def logs(argv,**kwargs):
        if argv[-1]=='new-2':
            assert fake.inspect('new-2')['State']['Health']['Status']=='healthy'
            observed.append(tuple(argv));text=next(pages)
        else:text='healthy startup'
        return subprocess.CompletedProcess(argv,0,text,'')
    monkeypatch.setattr(m.subprocess,'run',logs)
    m.main()
    assert len(observed)==3 and all(args==('docker','logs','--since','after','new-2') for args in observed)
    assert clock[0]==6
    assert fake.inspect('trading_system-hrs-acceptance')['Id']=='new-2'
    assert 'status=PENDING' in json.loads((state/'hrs-acceptance-logs.json').read_text())['stdout']

@pytest.mark.parametrize('failure',['timeout','fatal','restart','oom','unhealthy','start-identity'])
def test_main_new_acceptance_business_log_failures_roll_back(tmp_path,monkeypatch,failure):
    m,fake,state=drive_release(tmp_path,monkeypatch,'none');clock=fresh_log_clock(m,monkeypatch)
    import subprocess
    calls=[0]
    def logs(argv,**kwargs):
        text='healthy startup'
        if argv[-1]=='new-2':
            calls[0]+=1;text='event=pool_connected'
            if failure=='fatal':text='Traceback: fatal import failure'
            if failure=='restart':fake.containers['new-2']['RestartCount']=1
            if failure=='oom':fake.containers['new-2']['State']['OOMKilled']=True
            if failure=='unhealthy':fake.containers['new-2']['State']['Health']['Status']='unhealthy'
            if failure=='start-identity':fake.containers['new-2']['State']['StartedAt']='unexpected-restart'
        return subprocess.CompletedProcess(argv,0,text,'')
    monkeypatch.setattr(m.subprocess,'run',logs)
    with pytest.raises(RuntimeError):m.main()
    assert clock[0]<=240
    if failure=='fatal':assert calls[0]==1 and clock[0]==0
    if failure=='timeout':assert calls[0]>1 and clock[0]==240
    assert not (state/'verified.json').exists()
    assert (state/'rollback.json').exists()
    for spec in fake.plan['services']:
        assert fake.inspect(spec['container'])['Id']=='old-'+spec['name']
    assert not any(row['State']['Running'] for row in fake.containers.values() if row['Id'].startswith('new-'))
