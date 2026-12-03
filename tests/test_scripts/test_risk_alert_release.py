import importlib.util
from pathlib import Path
import json
import pytest


def module():
    path=Path(__file__).parents[2]/'deployment/ai-tuner-risk-alerts/activate.py'
    spec=importlib.util.spec_from_file_location('risk_release',path)
    result=importlib.util.module_from_spec(spec);spec.loader.exec_module(result)
    return result


def test_pinned_manifest_is_resolved_to_its_distinct_config_id(monkeypatch):
    m=module();ref='ghcr.io/bearflower/trading-ai-tuner@sha256:manifest'
    monkeypatch.setattr(m,'run',lambda *a,**k:json.dumps([{'Id':'sha256:config','RepoDigests':[ref]}]))
    m.verify_predecessor({'Image':'sha256:config','State':{'Running':True}}, {'base_image':ref})
    for old in [{'Image':'sha256:other','State':{'Running':True}},
                {'Image':'sha256:config','State':{'Running':False}}]:
        with pytest.raises(RuntimeError):m.verify_predecessor(old, {'base_image':ref})
    monkeypatch.setattr(m,'run',lambda *a,**k:json.dumps([{'Id':'sha256:config','RepoDigests':[]}]))
    with pytest.raises(RuntimeError):m.verify_predecessor({'Image':'sha256:config','State':{'Running':True}}, {'base_image':ref})


def test_protected_health_is_scoped_to_baseline_without_hiding_new_failures():
    m=module()
    def item(health):
        return dict(Id='old',State=dict(StartedAt='start',Running=True,Health=dict(Status=health)))
    before=m.protected_state(item('unhealthy'))
    m.verify_protected(before,item('unhealthy'))
    m.verify_protected(before,item('healthy'))
    with pytest.raises(RuntimeError):m.verify_protected(m.protected_state(item('healthy')),item('unhealthy'))
    with pytest.raises(RuntimeError):m.verify_protected(before,dict(item('healthy'),Id='replacement'))


def test_registration_failure_rolls_back_instead_of_leaving_candidate_live(tmp_path,monkeypatch):
    import hashlib,sys,types,copy
    m=module();source='a'*40;name='ai-tuner'
    root=tmp_path/'root';bundle=tmp_path/'bundle'
    (root/'.deploy_tmp').mkdir(parents=True);(root/'.ops').mkdir()
    (root/'database/postgres').mkdir(parents=True)
    (root/'database/postgres/permissions.json').write_text('{}')
    registry=root/'.ops/container_retirements.json';registry.write_text('{"version":1,"entries":[]}')
    folder=bundle/'deployment/ai-tuner-risk-alerts';folder.mkdir(parents=True)
    (bundle/'x.py').write_text('new source')
    sha=hashlib.sha256((bundle/'x.py').read_bytes()).hexdigest();md5=hashlib.md5((bundle/'x.py').read_bytes()).hexdigest()
    (folder/'plan.json').write_text(json.dumps(dict(permission_manifest_sha256=hashlib.sha256(b'{}').hexdigest(),services=[dict(name='ai-tuner',container=name,base_image='base',files={'x.py':'before'})])))
    monkeypatch.setattr(m,'ROOT',root);monkeypatch.setattr(m,'BUNDLE',bundle)
    old=dict(Id='old',Name='/ai-tuner',Image='base-config',RestartCount=0,State=dict(Running=True,OOMKilled=False,StartedAt='old-start',Health=dict(Status='healthy')),HostConfig=dict(RestartPolicy=dict(Name='always',MaximumRetryCount=0)))
    new=copy.deepcopy(old);new.update(Id='new',Image='new-config',Name='/candidate');new['State']['StartedAt']='new-start'
    kline=copy.deepcopy(old);kline.update(Id='kline',Name='/trading_system-kline-monitor')
    current={'active':False};rolled=[]
    monkeypatch.setattr(m,'inspect',lambda key: kline if key=='trading_system-kline-monitor' else (new if key=='new' or key==name and current['active'] else old))
    def run(*args,**kw):
        if args[:2]==('python3',str(bundle/'scripts/database_permissions.py')):return '{"ok":true,"issues":[]}'
        if args[:3]==('docker','ps','--format'):return 'trading_system-kline-monitor'
        if args[:3]==('docker','ps','-aq'):return 'old new kline'
        if args[:2]==('docker','inspect'):return json.dumps([old,new,kline])
        if args[:3]==('docker','image','inspect'):return json.dumps([dict(Id='new-config',Created='now',Config=dict(Labels={'org.opencontainers.image.revision':source}))])
        if 'VERSION' in args[-1]:return 'GIT_SHA='+source+'\nDEPLOY_ID=00000101\nBUILD_RUN_ID=1\nBUILD_RUN_ATTEMPT=1'
        if 'sha256sum' in args:return sha+' /app/x.py'
        if 'md5sum' in args:return md5+' /app/x.py'
        if args[:3]==('docker','start','new'):current['active']=True
        return ''
    monkeypatch.setattr(m,'run',run)
    monkeypatch.setattr(m,'verify_predecessor',lambda *a:None)
    monkeypatch.setattr(m,'build_container_body',lambda *a:{})
    monkeypatch.setattr(m,'create_container',lambda *a:'new')
    monkeypatch.setattr(m,'validate_runtime',lambda *a:None)
    monkeypatch.setattr(m,'sources',lambda c,p: {'x.py':sha if current['active'] else 'before'})
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k:types.SimpleNamespace(stdout='business started',stderr=''))
    def rollback(rows,activated,state,release_source):
        rolled.append(len(activated));current['active']=False
        return []
    monkeypatch.setattr(m,'rollback_targets',rollback,raising=False)
    inventory=types.ModuleType('inspection_container_inventory')
    inventory.lifecycle_entry=lambda item,**kw:dict(id=item['Id'],evidence=kw['evidence'])
    inventory.partition=lambda containers,value,**kw:([],[],['injected final registry failure'] if any(e['evidence'].endswith('verified.json') for e in value['entries']) else [])
    monkeypatch.setitem(sys.modules,'inspection_container_inventory',inventory)
    monkeypatch.setattr(sys,'argv',['activate',source,'ghcr.io/bearflower/trading-ai-tuner@sha256:'+'b'*64,'unused','1','1','1'])
    with pytest.raises(RuntimeError):m.main()
    assert rolled==[1]
    assert not current['active']


def test_rollback_never_restarts_old_writer_until_candidate_confirmed_stopped(tmp_path,monkeypatch):
    m=module();calls=[]
    old={'Id':'old','Image':'old-image'}
    row=dict(old=old,new_id='new',spec=dict(container='ai-tuner',files={}))
    monkeypatch.setattr(m,'run',lambda *a,**k:calls.append(a) or '')
    monkeypatch.setattr(m,'inspect',lambda identifier:dict(State=dict(Running=True)))
    failures=m.rollback_targets([row],[row],tmp_path,'a'*40)
    assert failures
    assert not any(call[:2]==('docker','start') for call in calls)
    assert not any(call[:2]==('docker','update') and call[-1]=='old' for call in calls)


def test_successful_rollback_reads_stopped_sources_and_restores_old_writer(tmp_path,monkeypatch):
    import copy
    m=module();calls=[]
    old=dict(Id='old',Image='old-image',HostConfig=dict(RestartPolicy=dict(Name='always',MaximumRetryCount=0)))
    live={'old':dict(Id='old',Image='old-image',Name='/before',State=dict(Running=False,OOMKilled=False,Health=dict(Status='healthy'))),
          'new':dict(Name='/ai-tuner',State=dict(Running=True))}
    row=dict(old=old,new_id='new',spec=dict(container='ai-tuner',files={'x.py':'hash'}))
    def run(*a,**k):
        calls.append(a)
        if a[:3]==('docker','stop','-t'):live[a[-1]]['State']['Running']=False
        if a[:2]==('docker','rename'):live[a[2]]['Name']='/'+a[3]
        if a[:2]==('docker','start'):live[a[2]]['State']['Running']=True
        return ''
    monkeypatch.setattr(m,'run',run);monkeypatch.setattr(m,'inspect',lambda key:copy.deepcopy(live[key]))
    def stopped(identifier,paths):
        assert not live[identifier]['State']['Running']
        return {'x.py':'hash'}
    monkeypatch.setattr(m,'stopped_sources',stopped,raising=False)
    monkeypatch.setattr(m,'sources',lambda *a:(_ for _ in ()).throw(AssertionError('docker exec on stopped container')))
    assert m.rollback_targets([row],[row],tmp_path,'a'*40)==[]
    assert live['old']['State']['Running'] and not live['new']['State']['Running']
    assert calls.index(('docker','stop','-t','30','new'))<calls.index(('docker','start','old'))


def test_stopped_archive_hashes_files_and_does_not_treat_server_errors_as_absence(monkeypatch):
    import io,tarfile,hashlib
    m=module();payload=io.BytesIO()
    with tarfile.open(fileobj=payload,mode='w') as archive:
        info=tarfile.TarInfo('x.py');info.size=3;archive.addfile(info,io.BytesIO(b'abc'))
    responses=[(200,payload.getvalue()),(404,b'not found')]
    class Connection:
        def __init__(self,*a,**k):self.status,self.data=responses.pop(0)
        def request(self,*a,**k):pass
        def getresponse(self):return self
        def read(self,*a):return self.data
        def close(self):pass
    monkeypatch.setattr(m,'DockerConnection',Connection)
    assert m.stopped_sources('old',['x.py','missing.py'])=={'x.py':hashlib.sha256(b'abc').hexdigest(),'missing.py':None}
    responses.append((500,b'error'))
    with pytest.raises(RuntimeError):m.stopped_sources('old',['x.py'])
