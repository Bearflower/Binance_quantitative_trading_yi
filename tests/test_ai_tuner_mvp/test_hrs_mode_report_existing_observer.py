"""Both report callers reuse the matching acceptance image without a new container.

运行时校验策略改为「镜像一致性」：先取在役 trading_system-hrs 容器的 Image ID，
以此作为本次发布的基准镜像，再校验验收容器是否运行在同一镜像上。
"""
import copy
import datetime as dt
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest
from ai_tuner.ops import hrs_observation as hrs

NOW=dt.datetime(2026,12,7,12,tzinfo=dt.timezone.utc)
IMAGE_ID='sha256:'+'c'*64  # 本次发布的基准镜像 ID，由 live_hrs.Image 决定
STARTED_AT='2026-12-07T10:07:53.309808876Z'


def image_entries():
    return ['PATH=/usr/local/bin:/usr/bin:/bin','LANG=C.UTF-8','GPG_KEY='+'A'*40,
            'PYTHON_VERSION=3.11.14','PYTHON_SHA256='+'a'*64,'HRS_IMAGE_REVISION='+'b'*40,'PYTHONPATH=/app']


def live_hrs_container():
    """在役 trading_system-hrs 容器 fixture，其 Image 作为本次发布基准。"""
    return dict(
        Id='b'*64, Image=IMAGE_ID,
        State=dict(Running=True, StartedAt=STARTED_AT),
        Config=dict(Env=[
            'DATABASE_URL=postgresql://trading_user:business-secret@postgres/db',
            'TRADE_ACCOUNT_ID=default',
            'BINANCE_API_KEY=never-forward',
        ]),
    )


def observer():
    """验收容器 fixture。Image 必须等于 live_hrs_container 的 Image。"""
    return dict(Id='a'*64, Image=IMAGE_ID, RestartCount=0,
        State=dict(Running=True, StartedAt=STARTED_AT),
        Config=dict(User='', WorkingDir='/app', Entrypoint=None,
            Cmd=['python','-m','strategies.hrs.acceptance_report','--interval','900'],
            Env=[*image_entries(),'DATABASE_URL=postgresql://hrs_acceptance_reader:reader-secret@postgres/db']),
        HostConfig=dict(ReadonlyRootfs=True, Privileged=False, CapAdd=None, CapDrop=None, SecurityOpt=None, Tmpfs={'/tmp':''}),
        NetworkSettings=dict(Networks={'reviewed-network':{}}),
        Mounts=[dict(Type='bind', Source='/root/trading_system/logs/hrs-acceptance', Destination='/app/logs', RW=True)])


def setup_report(tmp_path, monkeypatch):
    source='print("sealed fixture")\n'
    monkeypatch.setattr(hrs,'ROOT',tmp_path)
    sources={name:'VALUE=1\n'for name in hrs.REPORT_PACKET_HASHES};sources['mode_report.py']=source
    monkeypatch.setattr(hrs,'REPORT_PACKET_HASHES',{name:hashlib.sha256(code.encode()).hexdigest()for name,code in sources.items()})
    folder=tmp_path/'.releases/hrs-mode-report/fba781ac7bdceae3834801ce0d92e7ad427ce157/strategies/hrs'
    folder.mkdir(parents=True)
    for name,code in sources.items():(folder/name).write_text(code)

    calls=[]
    live=observer()            # 验收容器
    hrs_online=live_hrs_container()  # 在役 hrs 容器
    report=dict(modes={k:dict(live=dict(lifecycles=[]))for k in ('standard','emm','semi_emm','lv_rm','unknown')})
    canonical=dict(account_id='default',generated_at=NOW.isoformat(),database_snapshot_coherent=True,
        financial=dict(status='READY',reasons=[],research_lifecycles=[]))

    def output(args,timeout=20,*,input_text=None):
        calls.append((args,input_text))
        assert args[:2]in (['docker','inspect'],['docker','exec'],['docker','image']), f"unexpected docker args: {args}"
        if args[:2]==['docker','inspect']:
            if args[-1]=='trading_system-hrs':
                return json.dumps([hrs_online])
            if args[-1]==hrs.REPORT_RUNTIME:
                return json.dumps([live])
            raise AssertionError(f"unexpected inspect target: {args[-1]}")
        if args[:3]==['docker','image','inspect']:
            return json.dumps([dict(Id=IMAGE_ID,Config=dict(Env=image_entries()))])
        if '/usr/bin/sha256sum'in args:return hrs.REPORT_PYTHON_SHA256+'  '+hrs.REPORT_PYTHON
        if input_text is not None:return json.dumps(report)
        return json.dumps(canonical)

    monkeypatch.setattr(hrs,'output',output)
    return calls,live,hrs_online,folder


def test_report_reuses_existing_observer_and_keeps_secrets_only_on_stdin(tmp_path,monkeypatch):
    calls,live,_,_=setup_report(tmp_path,monkeypatch)
    text,issues=hrs.modes(NOW)
    assert '近七日实盘'in text and not issues
    execution=[(args,data)for args,data in calls if data is not None]
    assert len(execution)==1
    args,raw=execution[0]
    assert args[:12]==['docker','exec','--user','65532:65532','--workdir','/app','-i',live['Id'],hrs.REPORT_PYTHON,'-I','-B','-c']
    assert len(args)==13
    assert 'business-secret'not in str(args)and 'never-forward'not in raw
    data=json.loads(raw)
    assert data['database_url']=='postgresql://trading_user:business-secret@postgres/db'
    assert data['image_env']==dict(e.split('=',1)for e in image_entries())
    assert set(data['sources'])==set(hrs.REPORT_PACKET_HASHES)
    assert 'DATABASE_URL'not in data['image_env']
    assert data['start']==(NOW-dt.timedelta(days=7)).isoformat()and data['end']==NOW.isoformat()
    assert not any('run'in args for args,_ in calls)


@pytest.mark.parametrize('mutation',[
    # 镜像一致性相关
    'image_mismatch',          # 验收容器 Image != live_hrs Image
    # 运行时安全属性（全部保留）
    'user','readonly','caps','nnp','cmd','binance',
    'mount','mount_duplicate','path','ld_audit','python_startup',
])
def test_report_rejects_observer_runtime_drift_before_execution(tmp_path,monkeypatch,mutation):
    calls,live,hrs_online,_=setup_report(tmp_path,monkeypatch)
    if mutation=='image_mismatch':
        live['Image']='sha256:'+'d'*64  # 验收容器镜像与在役 hrs 容器镜像不一致
    elif mutation=='user':live['Config']['User']='0'
    elif mutation=='readonly':live['HostConfig']['ReadonlyRootfs']=False
    elif mutation=='caps':live['HostConfig']['CapAdd']=['SYS_ADMIN']
    elif mutation=='nnp':live['HostConfig']['SecurityOpt']=['seccomp=unconfined']
    elif mutation=='cmd':live['Config']['Cmd']=['-m','strategies.hrs.main']
    elif mutation=='binance':live['Config']['Env'].append('BINANCE_API_KEY=secret')
    elif mutation=='mount':live['Mounts'][0]['RW']=False
    elif mutation=='mount_duplicate':live['Mounts'].append(copy.deepcopy(live['Mounts'][0]))
    elif mutation=='path':live['Config']['Env']=[e if not e.startswith('PATH=')else 'PATH=/tmp'for e in live['Config']['Env']]
    elif mutation=='ld_audit':live['Config']['Env'].append('LD_AUDIT=private')
    else:live['Config']['Env'].append('PYTHONSTARTUP=private')
    with pytest.raises(ValueError):hrs.modes(NOW)
    assert not any(raw is not None for _,raw in calls)


def test_report_rejects_sealed_packet_drift_before_sending_credentials(tmp_path,monkeypatch):
    calls,_,_,folder=setup_report(tmp_path,monkeypatch)
    (folder/'mode_report.py').write_text('different=1\n')
    with pytest.raises(ValueError):hrs.modes(NOW)
    assert not any(raw is not None for _,raw in calls)


def test_fixed_report_wrapper_uses_real_main_module_and_exact_sealed_source(monkeypatch):
    source='''from dataclasses import dataclass
import json,sys,os
@dataclass
class Row:
    value: int
print(json.dumps(dict(value=Row(7).value,package=__package__,path=__file__,args=sys.argv[1:],dsn=os.environ['DATABASE_URL'])))
'''
    sources={name:'VALUE=1\n'for name in hrs.REPORT_PACKET_HASHES};sources['mode_report.py']=source
    monkeypatch.setattr(hrs,'REPORT_PACKET_HASHES',{name:hashlib.sha256(code.encode()).hexdigest()for name,code in sources.items()})
    wrapper=hrs.mode_report_wrapper()
    payload=dict(sources=sources,image_env=dict(image_entries_pair.split('=',1)for image_entries_pair in image_entries()),database_url='test-dsn',account='default',start='start',end='end')
    from tests.test_ai_tuner_mvp.test_hrs_report_acceptance_runtime import execute_wrapper
    row=json.loads(execute_wrapper(monkeypatch,payload))
    assert row['value']==7 and row['package']=='strategies.hrs'
    assert row['path']=='/app/strategies/hrs/mode_report.py'
    assert row['args']==['--start','start','--end','end']and row['dsn']=='test-dsn'
    payload['sources']['mode_report.py']+='\nprint("tampered")'
    with pytest.raises(ValueError):execute_wrapper(monkeypatch,payload)


def test_report_rejects_import_hash_drift_before_sending_credentials(tmp_path,monkeypatch):
    calls,_,_,_=setup_report(tmp_path,monkeypatch)
    original=hrs.output
    def output(args,timeout=20,*,input_text=None):
        if '/usr/bin/sha256sum'in args:return 'a'*64+'  '+hrs.REPORT_PYTHON
        return original(args,timeout,input_text=input_text)
    monkeypatch.setattr(hrs,'output',output)
    with pytest.raises(ValueError):hrs.modes(NOW)
    assert not any(raw is not None for _,raw in calls)


def test_report_rejects_observer_replacement_after_execution(tmp_path,monkeypatch):
    """执行过程中验收容器被重建（StartedAt 变化），应被拒绝。"""
    calls,live,_,_=setup_report(tmp_path,monkeypatch)
    original=hrs.output
    def output(args,timeout=20,*,input_text=None):
        result=original(args,timeout,input_text=input_text)
        if input_text is not None:live['State']['StartedAt']='restarted'
        return result
    monkeypatch.setattr(hrs,'output',output)
    with pytest.raises(ValueError):hrs.modes(NOW)


def test_report_rejects_observer_image_change_after_execution(tmp_path,monkeypatch):
    """执行过程中验收容器镜像被替换（Image 变化），应被拒绝。"""
    calls,live,_,_=setup_report(tmp_path,monkeypatch)
    original=hrs.output
    def output(args,timeout=20,*,input_text=None):
        result=original(args,timeout,input_text=input_text)
        if input_text is not None:live['Image']='sha256:'+'e'*64
        return result
    monkeypatch.setattr(hrs,'output',output)
    with pytest.raises(ValueError):hrs.modes(NOW)


def test_report_rejects_live_hrs_not_running(tmp_path,monkeypatch):
    """在役 hrs 容器未运行时，应被拒绝。"""
    calls,live,hrs_online,_=setup_report(tmp_path,monkeypatch)
    hrs_online['State']['Running']=False
    with pytest.raises(ValueError,match='在役 hrs 容器未运行'):hrs.modes(NOW)
    assert not any(raw is not None for _,raw in calls)


def test_report_rejects_live_hrs_missing_database_url(tmp_path,monkeypatch):
    """在役 hrs 容器缺少 DATABASE_URL 时，应被拒绝。"""
    calls,live,hrs_online,_=setup_report(tmp_path,monkeypatch)
    hrs_online['Config']['Env']=['TRADE_ACCOUNT_ID=default']
    with pytest.raises(ValueError,match='invalid HRS report account identity'):hrs.modes(NOW)


@pytest.mark.parametrize('end',['2026-12-06T18:00:00+08:00',None])
def test_explicit_legacy_window_is_not_replaced_by_daily_seven_days(tmp_path,monkeypatch,end):
    calls,_,_,_=setup_report(tmp_path,monkeypatch)
    start='2026-10-01T01:02:03+08:00'
    hrs.read_mode_report(NOW,start=start,end=end)
    body=json.loads(next(raw for _,raw in calls if raw is not None))
    assert body['start']==start and body['end']==end


def test_fixed_wrapper_preserves_legacy_omitted_end(monkeypatch):
    source='import json,sys;print(json.dumps(sys.argv))'
    sources={name:'VALUE=1\n'for name in hrs.REPORT_PACKET_HASHES};sources['mode_report.py']=source
    monkeypatch.setattr(hrs,'REPORT_PACKET_HASHES',{name:hashlib.sha256(code.encode()).hexdigest()for name,code in sources.items()})
    body=dict(sources=sources,image_env={},database_url='test',account='default',start='explicit-start',end=None)
    from tests.test_ai_tuner_mvp.test_hrs_report_acceptance_runtime import execute_wrapper
    assert json.loads(execute_wrapper(monkeypatch,body))==['/app/strategies/hrs/mode_report.py','--start','explicit-start']


def test_explicit_legacy_window_keeps_original_120_second_docker_timeout(tmp_path,monkeypatch):
    setup_report(tmp_path,monkeypatch)
    original=hrs.output;deadlines=[]
    def output(args,timeout=20,*,input_text=None):
        if input_text is not None:deadlines.append(timeout)
        return original(args,timeout,input_text=input_text)
    monkeypatch.setattr(hrs,'output',output)
    hrs.read_mode_report(NOW,start='2026-10-01T00:00:00Z',end=NOW.isoformat())
    assert deadlines==[120]
