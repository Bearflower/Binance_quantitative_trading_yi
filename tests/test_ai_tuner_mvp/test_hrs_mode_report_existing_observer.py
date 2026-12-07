"""Mode digests execute sealed report code in the existing reviewed observer."""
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


def observer():
    revision='fba781ac7bdceae3834801ce0d92e7ad427ce157'
    root='/root/trading_system/.deploy_tmp/hrs-mode-observer-'+revision+'/strategies/hrs/'
    return dict(Id='72243462b5691fce2f2300a7e715023da808dde2cb974c85b93130a2dddf53f7',
        Image='sha256:e2a38b3e5a2e41d5592c427d0cb2cbb332cf1aff8aaaa1311f9e3d880eadf207',RestartCount=0,
        State=dict(Running=True,StartedAt='2026-11-25T13:26:49.637052702Z'),
        Config=dict(User='65532:65532',WorkingDir='/app',Entrypoint=['python'],
            Cmd=['-m','strategies.hrs.research_liquidity','--dsn-env','DATABASE_URL','--sqlite','/observations/receipts.sqlite'],
            Labels={'hrs.observer.revision':revision},Env=['DATABASE_URL=postgresql://hrs_acceptance_reader:reader-secret@postgres/db']),
        HostConfig=dict(ReadonlyRootfs=True,Privileged=False,CapAdd=None,CapDrop=['ALL'],SecurityOpt=['no-new-privileges']),
        Mounts=[dict(Type='bind',Source=root+n,Destination='/app/strategies/hrs/'+n,RW=False)for n in ('research_liquidity.py','research_export.py','mode_report.py','acceptance_report.py')]
          +[dict(Type='bind',Source='/root/trading_system/research/hrs-mode-observer/observations',Destination='/observations',RW=True)])


def setup_report(tmp_path,monkeypatch):
    source='print("sealed fixture")\n'
    monkeypatch.setattr(hrs,'ROOT',tmp_path)
    monkeypatch.setattr(hrs,'MODE_REPORT_SHA256',hashlib.sha256(source.encode()).hexdigest())
    folder=tmp_path/'.releases/hrs-mode-report/fba781ac7bdceae3834801ce0d92e7ad427ce157/strategies/hrs'
    folder.mkdir(parents=True);(folder/'mode_report.py').write_text(source)
    calls=[]; live=observer(); report=dict(modes={k:dict(live=dict(lifecycles=[]))for k in ('standard','emm','semi_emm','lv_rm','unknown')})
    canonical=dict(account_id='default',generated_at=NOW.isoformat(),database_snapshot_coherent=True,
        financial=dict(status='READY',reasons=[],research_lifecycles=[]))
    def output(args,timeout=20,*,input_text=None):
        calls.append((args,input_text))
        assert args[:2]in (['docker','inspect'],['docker','exec'])
        if args[:2]==['docker','inspect']:
            if args[-1]==hrs.OBSERVER:return json.dumps([live])
            return json.dumps([dict(Id='a'*64,State=dict(Running=True),Config=dict(Env=[
                'DATABASE_URL=postgresql://trading_user:business-secret@postgres/db','TRADE_ACCOUNT_ID=default','BINANCE_API_KEY=never-forward']))])
        if 'sha256sum'in args:return '\n'.join(sha+'  /app/strategies/hrs/'+name for name,sha in hrs.REPORT_IMPORT_HASHES.items())
        if input_text is not None:return json.dumps(report)
        return json.dumps(canonical)
    monkeypatch.setattr(hrs,'output',output)
    return calls,live,folder


def test_report_reuses_existing_observer_and_keeps_secrets_only_on_stdin(tmp_path,monkeypatch):
    calls,live,_=setup_report(tmp_path,monkeypatch)
    text,issues=hrs.modes(NOW)
    assert '近七日实盘'in text and not issues
    execution=[(args,data)for args,data in calls if data is not None]
    assert len(execution)==1
    args,raw=execution[0]
    assert args[:6]==['docker','exec','-i',live['Id'],'python','-c']
    assert len(args)==7
    assert 'business-secret'not in str(args)and 'never-forward'not in raw
    data=json.loads(raw)
    assert data['database_url']=='postgresql://trading_user:business-secret@postgres/db'
    assert data['start']==(NOW-dt.timedelta(days=7)).isoformat()and data['end']==NOW.isoformat()
    assert not any('run'in args for args,_ in calls)


@pytest.mark.parametrize('mutation',['id','started','user','readonly','caps','nnp','cmd','binance','mount','mount_duplicate'])
def test_report_rejects_observer_runtime_drift_before_execution(tmp_path,monkeypatch,mutation):
    calls,live,_=setup_report(tmp_path,monkeypatch)
    if mutation=='id':live['Id']='c'*64
    elif mutation=='started':live['State']['StartedAt']='2026-12-07T00:00:00Z'
    elif mutation=='user':live['Config']['User']='0'
    elif mutation=='readonly':live['HostConfig']['ReadonlyRootfs']=False
    elif mutation=='caps':live['HostConfig']['CapAdd']=['SYS_ADMIN']
    elif mutation=='nnp':live['HostConfig']['SecurityOpt']=[]
    elif mutation=='cmd':live['Config']['Cmd']=['-m','strategies.hrs.main']
    elif mutation=='binance':live['Config']['Env'].append('BINANCE_API_KEY=secret')
    elif mutation=='mount':live['Mounts'][0]['RW']=True
    else:live['Mounts'][1]=copy.deepcopy(live['Mounts'][0])
    with pytest.raises(ValueError):hrs.modes(NOW)
    assert not any(raw is not None for _,raw in calls)


def test_report_rejects_sealed_packet_drift_before_sending_credentials(tmp_path,monkeypatch):
    calls,_,folder=setup_report(tmp_path,monkeypatch)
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
    monkeypatch.setattr(hrs,'MODE_REPORT_SHA256',hashlib.sha256(source.encode()).hexdigest())
    wrapper=hrs.mode_report_wrapper()
    payload=dict(source=source,database_url='test-dsn',account='default',start='start',end='end')
    done=subprocess.run([sys.executable,'-c',wrapper],input=json.dumps(payload),capture_output=True,text=True,check=True)
    row=json.loads(done.stdout)
    assert row['value']==7 and row['package']=='strategies.hrs'
    assert row['path']=='/app/strategies/hrs/mode_report.py'
    assert row['args']==['--start','start','--end','end']and row['dsn']=='test-dsn'
    payload['source']+='\nprint("tampered")'
    done=subprocess.run([sys.executable,'-c',wrapper],input=json.dumps(payload),capture_output=True,text=True)
    assert done.returncode!=0 and 'tampered'not in done.stdout


def test_report_rejects_import_hash_drift_before_sending_credentials(tmp_path,monkeypatch):
    calls,_,_=setup_report(tmp_path,monkeypatch)
    original=hrs.output
    def output(args,timeout=20,*,input_text=None):
        if 'sha256sum'in args:return 'a'*64+'  /app/strategies/hrs/acceptance_report.py'
        return original(args,timeout,input_text=input_text)
    monkeypatch.setattr(hrs,'output',output)
    with pytest.raises(ValueError):hrs.modes(NOW)
    assert not any(raw is not None for _,raw in calls)


def test_report_rejects_observer_replacement_after_execution(tmp_path,monkeypatch):
    calls,live,_=setup_report(tmp_path,monkeypatch)
    original=hrs.output
    def output(args,timeout=20,*,input_text=None):
        result=original(args,timeout,input_text=input_text)
        if input_text is not None:live['State']['StartedAt']='restarted'
        return result
    monkeypatch.setattr(hrs,'output',output)
    with pytest.raises(ValueError):hrs.modes(NOW)
