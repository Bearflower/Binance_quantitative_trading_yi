"""增量发布必须拒绝扩域，并保留原日志配置之外的运行参数。"""
import copy,importlib.util,json
from pathlib import Path
import pytest
ROOT=Path(__file__).resolve().parents[2]
def load(name):
 spec=importlib.util.spec_from_file_location('dec6_'+name,ROOT/'deployment/daily-dec6'/f'{name}.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m

def test_prepare_exact_four_overlays_and_guard_previous_source(tmp_path):
 m=load('prepare');services=[]
 for name in ['hrs','hrs-acceptance','grid-realtime','ai-tuner']:
  services.append(dict(name=name,base_image='ghcr.io/base@sha256:'+'a'*64,files={'code.py':'b'*64}))
 (tmp_path/'code.py').write_text('new code')
 env=dict(GITHUB_SHA='c'*40,GITHUB_RUN_NUMBER='1',GITHUB_RUN_ATTEMPT='1',GITHUB_RUN_ID='7')
 m.prepare(tmp_path,tmp_path/'build',dict(services=services),env)
 assert 'sha256sum /app/code.py'in(tmp_path/'build/hrs/Dockerfile').read_text()
 assert 'DEPLOY_ID=00000101'in(tmp_path/'build/hrs/VERSION').read_text()
 with pytest.raises(ValueError):m.prepare(tmp_path,tmp_path/'bad',dict(services=services[:3]),env)

def test_logging_body_changes_only_exact_driver_and_task_label():
 m=load('logging');old=dict(Id='a'*64,Image='sha256:'+'b'*64,Config=dict(Hostname='old',Image='oldtag',Cmd=['python','-m','x'],Env=['A=B'],Labels={'org.opencontainers.image.revision':'c'*40}),HostConfig=dict(LogConfig=dict(Type='json-file',Config={'max-file':'3','max-size':'10m'}),RestartPolicy=dict(Name='unless-stopped',MaximumRetryCount=0),Binds=['/safe:/app/shared:ro'],OomKillDisable=False),NetworkSettings=dict(Networks={'net':{'Aliases':['alias']}}))
 original=copy.deepcopy(old);body=m.logging_body(old,'d'*40)
 assert old==original and body['Image']==old['Image']
 expected=copy.deepcopy(old['HostConfig']);expected.update(LogConfig=dict(Type='journald',Config={}),RestartPolicy=dict(Name='no',MaximumRetryCount=0))
 assert body['HostConfig']==expected
 assert body['Labels']['org.opencontainers.image.revision']=='c'*40
 assert body['Env']==old['Config']['Env']and body['Cmd']==old['Config']['Cmd']

@pytest.mark.parametrize('fail_second',[False,True])
def test_host_install_readback_and_scoped_rollback(tmp_path,monkeypatch,fail_second):
 import hashlib
 m=load('install_host');root=tmp_path/'root';bundle=tmp_path/'bundle';state=tmp_path/'state';state.mkdir();(state/'verified.json').write_text('{}')
 plan=dict(host_files={})
 for p in sorted(m.EXPECTED):
  target=root/p;target.parent.mkdir(parents=True,exist_ok=True);target.write_text('old=1\n')
  src=bundle/p;src.parent.mkdir(parents=True,exist_ok=True);src.write_text('new=2\n');plan['host_files'][p]=hashlib.sha256(target.read_bytes()).hexdigest()
 original=m.replace;calls=[]
 def replace(path,data,mode):
  calls.append(path)
  if fail_second and len(calls)==2:raise OSError('second replacement failed')
  return original(path,data,mode)
 monkeypatch.setattr(m,'replace',replace)
 if fail_second:
  with pytest.raises(OSError):m.install(root,bundle,state,plan)
  assert all((root/p).read_text()=='old=1\n'for p in m.EXPECTED)
  assert not(state/'host-install.json').exists()
 else:
  assert len(m.install(root,bundle,state,plan))==2
  assert all((root/p).read_text()=='new=2\n'for p in m.EXPECTED)


def test_failed_host_receipt_write_restores_both_sources(tmp_path,monkeypatch):
 import hashlib
 m=load('install_host');root=tmp_path/'root';bundle=tmp_path/'bundle';state=tmp_path/'state';state.mkdir();(state/'verified.json').write_text('{}');plan=dict(host_files={})
 for p in sorted(m.EXPECTED):
  target=root/p;target.parent.mkdir(parents=True,exist_ok=True);target.write_text('old=1\n')
  src=bundle/p;src.parent.mkdir(parents=True,exist_ok=True);src.write_text('new=2\n');plan['host_files'][p]=hashlib.sha256(target.read_bytes()).hexdigest()
 original=m.replace
 def replace(path,data,mode):
  if path.name=='host-install.json':raise OSError('receipt disk failure')
  return original(path,data,mode)
 monkeypatch.setattr(m,'replace',replace)
 with pytest.raises(OSError):m.install(root,bundle,state,plan)
 assert all((root/p).read_text()=='old=1\n'for p in m.EXPECTED)
 assert not(state/'host-install.json').exists()
