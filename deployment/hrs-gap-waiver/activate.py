"""在已审查镜像上激活七天授权，私有保存上线验证记录。"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path('/root/trading_system')
BUNDLE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BUNDLE))
from scripts.deploy_full_regression import (
    build_container_body, create_container, inspect, run, runtime_fingerprint,
    validate_staged_runtime, write_private,
)

PLAN = json.loads((BUNDLE/'deployment/hrs-gap-waiver/plan.json').read_text())
NAME = 'trading_system-hrs'
SOURCE, IMAGE, RUN_NUMBER, RUN_ID, ATTEMPT = sys.argv[1:6]
AI_IMAGE = sys.argv[6] if len(sys.argv)>6 else None
DIRECTORY = ROOT/'.releases'/('hrs-gap-waiver-'+SOURCE)
DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
DEPLOY_ID = f'{(int(RUN_NUMBER) << 8) | int(ATTEMPT):08X}'
FILES = ('strategies/hrs/temporary_gap_waiver.py','strategies/hrs/equity_service.py')
if PLAN.get('phase') == 'proof':
    FILES += ('strategies/hrs/accepted_live_gap.py',)


def psql(sql):
    return run('docker','exec','-i','trading_system-postgres','psql','-X','-qAt',
               '-v','ON_ERROR_STOP=1','-U','trading_migration_admin','-d','trading_platform',input_text=sql)


def audit():
    manifest=ROOT/'database/postgres/permissions.json'
    if hashlib.sha256(manifest.read_bytes()).hexdigest()!=PLAN['permission_manifest_sha256']:
        raise RuntimeError('当前权限清单与已审查来源不一致')
    proof=json.loads(run('python3',str(BUNDLE/'scripts/database_permissions.py'),'audit','--env','prod',
                         '--manifest',str(manifest)))
    if proof.get('ok') is not True:
        raise RuntimeError('生产权限审计失败')
    write_private(DIRECTORY/'permission-audit.json',proof)


def establish_authorization():
    # 数据库时钟确定七天窗口，重复执行只复用同一份授权。
    data=psql("""SELECT json_build_object('available_at',clock_timestamp(),
        'account_id',account_id,'segment_id',segment_id,'version',version,
        'ledger_sha256',md5(ledger_state::text),'gate_state',gate_state)
        FROM trading.hrs_loss_gate_state;""")
    state=json.loads(data)
    if state['account_id']!=PLAN['account_id'] or state['segment_id']!=PLAN['segment_id']:
        raise RuntimeError('生产账本段已变化')
    from datetime import datetime,timedelta
    KIND='hrs_temporary_gap_risk_authorization_v1'
    EVIDENCE_KIND='temporary_gap_risk_authorization'
    available=datetime.fromisoformat(state['available_at'])
    start=available+timedelta(seconds=2)
    payload=dict(kind=KIND,account_id=state['account_id'],segment_id=state['segment_id'],
        enabled=True,effective_at=start.isoformat(),expires_at=(start+timedelta(days=PLAN['duration_days'])).isoformat(),
        receipt_sha256=PLAN['receipt_sha256'],approval_ref=PLAN['approval_ref'],
        authorized_state_version=state['version'],authorized_ledger_md5=state['ledger_sha256'],release_source=SOURCE)
    encoded=json.dumps(payload,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)
    digest=hashlib.sha256(encoded.encode()).hexdigest()
    content=base64.b64encode(encoded.encode()).decode()
    identity='hrs-temporary-gap-user-20261202'
    # 标识固定，重跑发布不续期。原始不可变表保留完整授权及原锁状态。
    sql=f"""BEGIN;
      SELECT pg_advisory_xact_lock(hashtextextended('hrs-temporary-gap-user-20261202',0));
      INSERT INTO hrs.hrs_decision_evidence
        (evidence_id,run_id,kind,event_time,available_at,payload_sha256,payload)
      VALUES ('{identity}','{identity}','{EVIDENCE_KIND}','{available.isoformat()}',
        '{available.isoformat()}','{digest}',convert_from(decode('{content}','base64'),'UTF8')::jsonb)
      ON CONFLICT(evidence_id) DO NOTHING;
      SELECT json_build_object('payload',payload,'payload_sha256',payload_sha256,'available_at',available_at)
        FROM hrs.hrs_decision_evidence WHERE evidence_id='{identity}';
      COMMIT;"""
    result=[line for line in psql(sql).splitlines() if line.startswith('{')]
    document=json.loads(result[-1])
    if (document['payload']['account_id']!=PLAN['account_id']
            or document['payload']['segment_id']!=PLAN['segment_id']
            or document['payload']['receipt_sha256']!=PLAN['receipt_sha256']):
        raise RuntimeError('授权身份验证失败')
    validator = """import sys,json
from strategies.hrs.temporary_gap_waiver import validate_authorization
r=json.load(sys.stdin)
p=r['payload']
assert validate_authorization(r,account=p['account_id'],segment=p['segment_id'],now=p['effective_at'])
"""
    run('docker','run','--rm','-i','--network','none','--read-only','--entrypoint','python',
        IMAGE,'-c',validator,input_text=json.dumps(document))
    write_private(DIRECTORY/'authorization.json',document)
    return document


def check_projection(after):
    raw=psql("""SELECT json_build_object('ready',ready,'allowed',allowed,'as_of',g.as_of,
        'valid_until',g.valid_until,'reasons',g.reasons,'payload',e.payload)
        FROM trading.strategy_equity_gate g JOIN trading.hrs_equity_evidence e
        ON e.account_id=g.account_id AND e.evidence_sha256=g.evidence_sha256
        WHERE g.strategy_id='hrs';""")
    doc=json.loads(raw)
    from datetime import datetime
    if datetime.fromisoformat(doc['as_of']).timestamp()<after:
        return None
    waiver=doc['payload'].get('temporary_gap_waiver',{})
    return dict(ready=doc['ready'],allowed=doc['allowed'],as_of=doc['as_of'],
                valid_until=doc['valid_until'],reasons=doc['reasons'],
                waiver_status=waiver.get('status'),waiver_expires_at=waiver.get('permit',{}).get('expires_at'),
                original_reasons=waiver.get('original_result',{}).get('reasons'))


def upgrade_evidence_consumer():
    name='ai-tuner'
    old=inspect(name)
    if old['Image']!=PLAN['ai_base_image'].split('@',1)[1] or not old['State']['Running']:
        raise RuntimeError('AI 证据读取器前序镜像已变化')
    write_private(DIRECTORY/'ai-before.json',old)
    run('docker','pull',AI_IMAGE,timeout=600)
    metadata=json.loads(run('docker','image','inspect',AI_IMAGE))[0]
    if AI_IMAGE not in metadata['RepoDigests']:
        raise RuntimeError('AI 候选镜像来源不符')
    files=tuple(PLAN['correction_source_hashes'])
    expected=run('docker','run','--rm','--network','none','--entrypoint','sha256sum',
                 AI_IMAGE,*('/app/'+p for p in files))
    if {p.removeprefix('/app/'):h for h,p in (line.split() for line in expected.splitlines())}!=PLAN['correction_source_hashes']:
        raise RuntimeError('AI 源码校验失败')
    version=run('docker','run','--rm','--network','none','--entrypoint','cat',AI_IMAGE,'/app/VERSION')
    if version.splitlines()!=['GIT_SHA='+SOURCE,'DEPLOY_ID='+DEPLOY_ID,'BUILD_RUN_ID='+RUN_ID,'BUILD_RUN_ATTEMPT='+ATTEMPT]:
        raise RuntimeError('AI 构建版本不符')
    body=build_container_body(old,metadata['Id'],SOURCE)
    candidate=create_container(name+'-ready-'+SOURCE[:8],body)
    validate_staged_runtime(inspect(candidate),body)
    audit()
    if inspect(name)['Id']!=old['Id'] or runtime_fingerprint(inspect(name))!=runtime_fingerprint(old):
        raise RuntimeError('AI 运行配置已变化')
    run('docker','update','--restart=no',old['Id'])
    run('docker','stop','-t','60',old['Id'],timeout=90)
    if inspect(old['Id'])['State']['Running']:
        raise RuntimeError('AI 前序实例仍运行')
    run('docker','rename',old['Id'],name+'-before-gap-'+SOURCE[:8])
    run('docker','rename',candidate,name)
    run('docker','start',candidate)
    deadline=time.monotonic()+180
    while time.monotonic()<deadline:
        actual=inspect(candidate)
        if not actual['State']['Running'] or actual['RestartCount']:
            raise RuntimeError('AI 证据读取器启动失败')
        if actual['State']['Health']['Status']=='healthy':
            break
        time.sleep(3)
    else:
        raise RuntimeError('AI 证据读取器健康检查超时')
    md5=run('docker','exec',name,'md5sum',*('/app/'+p for p in files))
    if {p.removeprefix('/app/'):h for h,p in (line.split() for line in md5.splitlines())} != {
            p:hashlib.md5((BUNDLE/p).read_bytes()).hexdigest() for p in files}:
        raise RuntimeError('AI 运行源码 MD5 不符')
    actual_files=run('docker','exec',name,'sha256sum',*('/app/'+p for p in files))
    if actual_files!=expected:
        raise RuntimeError('AI 运行源码校验失败')
    restart=old['HostConfig']['RestartPolicy']
    rule=restart['Name'] or 'no'
    if rule=='on-failure' and restart['MaximumRetryCount']:
        rule+=':'+str(restart['MaximumRetryCount'])
    run('docker','update','--restart='+rule,candidate)
    write_private(DIRECTORY/'ai-consumer-verified.json',dict(container_id=candidate,image=AI_IMAGE,
        image_created=metadata['Created'],version=version,source_md5=md5,source_sha256=actual_files))


with (ROOT/'.deploy_tmp/compose_deploy.lock').open('a') as lock:
    fcntl.flock(lock,fcntl.LOCK_EX)
    audit()
    digest_path = ROOT/'ai_tuner/ops/hrs_observation.py'
    if hashlib.sha256(digest_path.read_bytes()).hexdigest()!=PLAN['digest_source_sha256']:
        raise RuntimeError('日报模块来源已变化')
    if PLAN.get('phase') == 'proof':
        upgrade_evidence_consumer()
    old=inspect(NAME)
    old_id=old['Id']
    old_runtime=runtime_fingerprint(old)
    expected=PLAN['base_image'].split('@',1)[1]
    if old['Image']!=expected or not old['State']['Running']:
        raise RuntimeError('生产前序镜像已变化')
    if any(m['Destination'] in ('/app','/app/strategies','/app/strategies/hrs') or
           m['Destination'] in ('/app/'+p for p in FILES) for m in old['Mounts']):
        raise RuntimeError('源码被运行时挂载覆盖')
    write_private(DIRECTORY/'before.json',old)
    run('docker','pull',IMAGE,timeout=600)
    metadata=json.loads(run('docker','image','inspect',IMAGE))[0]
    if IMAGE not in metadata['RepoDigests'] or metadata['Architecture']!='amd64':
        raise RuntimeError('候选镜像身份不符')
    version=run('docker','run','--rm','--network','none','--entrypoint','cat',IMAGE,'/app/VERSION')
    if version.splitlines()!=['GIT_SHA='+SOURCE,'DEPLOY_ID='+DEPLOY_ID,'BUILD_RUN_ID='+RUN_ID,'BUILD_RUN_ATTEMPT='+ATTEMPT]:
        raise RuntimeError('CI 版本身份不符')
    hashes=run('docker','run','--rm','--network','none','--entrypoint','md5sum',IMAGE,*('/app/'+p for p in FILES))
    if hashes.splitlines()[0].split()[0]!=hashlib.md5((BUNDLE/FILES[0]).read_bytes()).hexdigest():
        raise RuntimeError('候选模块与审查源码不符')
    protected={n:inspect(n)['Id'] for n in ('trading_system-hrs-acceptance','trading_system-hrs-research-observer')}
    body=build_container_body(old,metadata['Id'],SOURCE)
    new_id=create_container(NAME+'-ready-'+SOURCE[:8],body)
    validate_staged_runtime(inspect(new_id),body)
    audit()
    if inspect(NAME)['Id']!=old_id or runtime_fingerprint(inspect(NAME))!=old_runtime:
        raise RuntimeError('暂存后生产配置变化')
    authorization=establish_authorization()
    enabled_at=time.time()
    write_private(DIRECTORY/'activation.json',dict(source=SOURCE,image=IMAGE,old_id=old_id,new_id=new_id))
    run('docker','update','--restart=no',old_id)
    run('docker','stop','-t','60',old_id,timeout=90)
    if inspect(old_id)['State']['Running']:
        raise RuntimeError('前序实例仍运行')
    run('docker','rename',old_id,NAME+'-before-waiver-'+SOURCE[:8])
    run('docker','rename',new_id,NAME)
    run('docker','start',new_id)
    deadline=time.monotonic()+240
    projected=None
    while time.monotonic()<deadline:
        actual=inspect(new_id)
        if not actual['State']['Running'] or actual['RestartCount'] or actual['State']['OOMKilled']:
            raise RuntimeError('后继容器运行异常')
        projected=check_projection(enabled_at)
        if (projected and projected['ready'] and projected['allowed']
                and projected['waiver_status']=='active' and actual['State']['Health']['Status']=='healthy'):
            break
        time.sleep(4)
    if not projected or projected['waiver_status']!='active' or projected['allowed'] is not True:
        write_private(DIRECTORY/'projection-failed.json',projected or {})
        raise RuntimeError('临时开仓门禁未生效，须复核来源')
    if run('docker','exec',NAME,'md5sum',*('/app/'+p for p in FILES))!=hashes:
        raise RuntimeError('运行源码 MD5 不符')
    if any(inspect(n)['Id']!=i for n,i in protected.items()):
        raise RuntimeError('旁路容器发生意外变化')
    restart=old['HostConfig']['RestartPolicy']
    rule=restart['Name'] or 'no'
    if rule=='on-failure' and restart['MaximumRetryCount']:
        rule+=':'+str(restart['MaximumRetryCount'])
    run('docker','update','--restart='+rule,new_id)
    write_private(DIRECTORY/'verified.json',dict(source=SOURCE,image=IMAGE,image_created=metadata['Created'],
        deploy_id=DEPLOY_ID,run_id=RUN_ID,new_id=new_id,source_md5=hashes,projection=projected,protected=protected))
    proof = None
    if PLAN.get('phase') == 'proof':
        script=(BUNDLE/'deployment/hrs-gap-waiver/finalize_proof.py').read_text()
        proof=json.loads(run('docker','exec','-i','-e','HRS_GAP_REVIEW_PLAN='+json.dumps(PLAN),
            NAME,'python','-B','-',input_text=script,timeout=90))
        write_private(DIRECTORY/'risk-correction-proof.json',proof)
        # 用不可变停用记录结束例外。原始七天授权仍可核查。
        from datetime import datetime,timedelta
        available=datetime.fromisoformat(psql('SELECT clock_timestamp();').strip())
        start=available+timedelta(seconds=2)
        retired=dict(authorization['payload'],enabled=False,effective_at=start.isoformat(),
            expires_at=(start+timedelta(seconds=1)).isoformat(),release_source=SOURCE,
            closure_proof_sha256=proof['proof_sha256'])
        text=json.dumps(retired,sort_keys=True,separators=(',',':'),ensure_ascii=False)
        digest=hashlib.sha256(text.encode()).hexdigest()
        encoded=base64.b64encode(text.encode()).decode()
        identity='hrs-gap-proof-closed-'+SOURCE
        psql(f"""INSERT INTO hrs.hrs_decision_evidence
            (evidence_id,run_id,kind,event_time,available_at,payload_sha256,payload)
            VALUES ('{identity}','{identity}','temporary_gap_risk_authorization',
                '{available.isoformat()}','{available.isoformat()}','{digest}',
                convert_from(decode('{encoded}','base64'),'UTF8')::jsonb);""")
        stop=time.monotonic()+120
        normal=None
        while time.monotonic()<stop:
            normal=check_projection(available.timestamp())
            if normal and normal['allowed'] and normal['waiver_status'] is None:
                break
            time.sleep(4)
        if not normal or not normal['allowed'] or normal['waiver_status'] is not None:
            raise RuntimeError('正式门禁尚未恢复')
        write_private(DIRECTORY/'normal-risk-verified.json',normal)
    # 日报沿用原定时器，记录当前授权和正式核验结果。
    digest_source=digest_path.read_text()
    if PLAN.get('phase') != 'proof':
        original_line='    lines.append(milestones(now))'
        replacement="""    from ai_tuner.ops.hrs_gap_permit import read_progress
    try:
        lines.append(read_progress(now))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        issues.append(f"七天授权读取失败（{type(exc).__name__}）")
    lines.append(milestones(now))"""
        if digest_source.count(original_line)!=1:
            raise RuntimeError('日报接入点不唯一')
        digest_source=digest_source.replace(original_line,replacement)
    compile(digest_source,str(digest_path),'exec')
    progress=dict(required_receipts=2,verified_receipts=2 if proof else 0,
        status_text=('已核实平仓前后状态，正式风险门禁已恢复，保守回撤上界为'+
            proof['proof']['conservative_max_drawdown']) if proof else
            '本机逐时点复算通过，正在核验平仓前后亏损是否重复计入保守边界',
        checked_at=projected['as_of'])
    write_private(DIRECTORY/'evidence-progress.json',progress)
    import tempfile
    def install(path, content):
        fd,tmp=tempfile.mkstemp(dir=path.parent,prefix='.hrs-gap-')
        with os.fdopen(fd,'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp,0o644)
        os.replace(tmp,path)
    install(ROOT/'ai_tuner/ops/hrs_gap_permit.py',(BUNDLE/'ai_tuner/ops/hrs_gap_permit.py').read_bytes())
    (DIRECTORY/'hrs_observation.previous.py').write_bytes(digest_path.read_bytes())
    install(digest_path,digest_source.encode())
    print(json.dumps(projected,ensure_ascii=False),flush=True)
