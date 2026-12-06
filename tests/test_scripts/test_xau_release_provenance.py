"""发布回执不能仅凭容器标签或存在的文件就视为成功。"""
import json
from scripts import capture_xau_runtime as module


def test_host_requires_complete_exact_release_receipt(tmp_path,monkeypatch):
 source='a'*40;name='trading_system-mtcps-xau-shadow';new=dict(id='b'*64,image='sha256:'+'c'*64,git_sha=source,started_at='2026-12-05T16:44:03+00:00')
 old=dict(Id='d'*64,Image='sha256:'+'e'*64,State=dict(Running=False,Status='exited',StartedAt='2026-12-04T02:53:04+00:00'),HostConfig=dict(RestartPolicy=dict(Name='no')),Config=dict(Labels={'org.opencontainers.image.revision':'f'*40}))
 folder=tmp_path/source;folder.mkdir();receipt=folder/'activation.json'
 data=dict(source=source,status='complete',targets=[dict(name='mtcps-xau-shadow',old_id=old['Id'],new_id=new['id'],image=new['image'],phase='healthy',started=new['started_at'])])
 receipt.write_text(json.dumps(data))
 monkeypatch.setattr(module,'inspect_container',lambda ident:old)
 proof=module.deployment_proof(name,new,tmp_path)
 assert proof['old']['id']==old['Id']and proof['new']==new
 data['status']='failed';receipt.write_text(json.dumps(data));assert module.deployment_proof(name,new,tmp_path)is None
 data['status']='complete';data['targets'][0]['image']='sha256:'+'0'*64;receipt.write_text(json.dumps(data));assert module.deployment_proof(name,new,tmp_path)is None


def test_removed_predecessor_needs_exact_snapshot_and_retirement(tmp_path,monkeypatch):
 import subprocess
 source='a'*40;name='trading_system-mtcps-xau-shadow';current=dict(id='b'*64,image='sha256:'+'c'*64,git_sha=source,started_at='2026-12-05T16:44:03+00:00')
 old=dict(Id='d'*64,Image='sha256:'+'e'*64,State=dict(StartedAt='2026-12-04T02:53:04+00:00'),Config=dict(Labels={'org.opencontainers.image.revision':'f'*40}))
 folder=tmp_path/source;folder.mkdir();path=folder/'activation.json'
 path.write_text(json.dumps(dict(source=source,status='complete',targets=[dict(name='mtcps-xau-shadow',old_id=old['Id'],new_id=current['id'],image=current['image'],phase='healthy',started=current['started_at'])])))
 (folder/'mtcps-xau-shadow-before.json').write_text(json.dumps(old));registry=tmp_path/'retired.json'
 entry=dict(id=old['Id'],image=old['Image'],successor=name,lifecycle='retired',evidence=str(path),finished_at='2026-12-05T16:44:02Z');registry.write_text(json.dumps(dict(entries=[entry])))
 def removed(_):raise subprocess.CalledProcessError(1,['docker','inspect'],stderr='Error: No such object')
 monkeypatch.setattr(module,'inspect_container',removed)
 assert module.deployment_proof(name,current,tmp_path,registry)['old']['id']==old['Id']
 for field,value in [('id','0'*64),('image','sha256:'+'0'*64),('evidence','/unknown'),('successor','other'),('finished_at','')]:
  changed=dict(entry);changed[field]=value;registry.write_text(json.dumps(dict(entries=[changed])))
  assert module.deployment_proof(name,current,tmp_path,registry)is None
