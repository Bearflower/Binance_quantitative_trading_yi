"""以 SIGINT 优雅停机核验并替换网格执行器，保留原实例及完整回退记录。"""
from __future__ import annotations
import contextlib
import copy
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tarfile
import time
from urllib.parse import quote

BUNDLE=Path(__file__).resolve().parents[2]
ROOT=Path('/root/trading_system')
sys.path.insert(0,str(BUNDLE))
from scripts.deploy_full_regression import (build_container_body,create_container,inspect,
    run,validate_staged_runtime,write_private,DockerConnection)


PLAN_RELATIVE = 'deployment/grid-executor-risk-evidence-release/plan.json'
STATE_PREFIX = 'grid-executor-evidence-'

def prepare_candidate(body, old, spec, metadata, source):
    return body

def verify_business(row, state):
    return None


def before_stop(row):
    """Optional final read-only settlement gate immediately before mutation."""
    return None


def source_path(spec, path):
    return BUNDLE / path


def require(condition,message):
    if not condition:
        raise RuntimeError(message)


def verify_predecessor(old, spec):
    pinned=json.loads(run('docker','image','inspect',spec['base_image']))[0]
    require(spec['base_image'] in pinned.get('RepoDigests',[]),'前序镜像仓库摘要不匹配')
    require(old['Image']==pinned['Id'] and old['State']['Running'],'前任镜像或状态已变化')


def sources(container,paths):
    program = """import hashlib,json,pathlib,sys
print(json.dumps({p: hashlib.sha256(pathlib.Path('/app',p).read_bytes()).hexdigest()
 if pathlib.Path('/app',p).is_file() else ('not_regular' if pathlib.Path('/app',p).exists() else None)
 for p in json.load(sys.stdin)}))"""
    return json.loads(run('docker','exec','-i',container,'python','-B','-c',program,
                          input_text=json.dumps(list(paths))))


def stopped_sources(container, paths):
    """Docker archive reads stopped filesystems without launching an old writer."""
    result={}
    for path in paths:
        conn=DockerConnection('localhost',timeout=30)
        try:
            conn.request('GET','/v1.44/containers/'+quote(container,safe='')+'/archive?path='+quote('/app/'+path,safe=''))
            response=conn.getresponse()
            data=response.read(8*1024*1024+1)
            if response.status==404:
                result[path]=None
                continue
            require(response.status==200 and len(data)<=8*1024*1024,'停止实例源码读取失败')
            with tarfile.open(fileobj=io.BytesIO(data)) as archive:
                files=archive.getmembers()
                require(len(files)==1 and files[0].isfile() and Path(files[0].name).name==Path(path).name,'停止实例源码归档不符')
                result[path]=hashlib.sha256(archive.extractfile(files[0]).read()).hexdigest()
        finally:
            conn.close()
    return result


def validate_runtime(container,body):
    # Docker 启动后可能把未禁用 OOM killer 的 false 回读为 null。
    normalized=copy.deepcopy(container)
    host=normalized['HostConfig']
    if 'OomKillDisable' in host and host['OomKillDisable'] is None:
        host['OomKillDisable']=False
    validate_staged_runtime(normalized,body)


def protected_state(item):
    return dict(id=item['Id'], started_at=item['State']['StartedAt'],
                health=item['State'].get('Health',{}).get('Status'))


def verify_protected(before, live):
    after=protected_state(live)
    require((after['id'],after['started_at'])==(before['id'],before['started_at']), '保护实例身份发生变化')
    require(live['State']['Running'], '保护实例退出')
    severity={None:0,'healthy':0,'starting':1,'unhealthy':2}
    require(severity.get(after['health'],3)<=severity.get(before['health'],3), '保护实例出现新增健康退化')


def registry_issues(value):
    sys.path.insert(0,'/root/inspection')
    from inspection_container_inventory import partition
    ids=run('docker','ps','-aq').split()
    _,_,issues=partition(json.loads(run('docker','inspect',*ids)),value,require_healthy_successor=False)
    return list(issues)


def register_retirements(rows, state, success, baseline):
    sys.path.insert(0,'/root/inspection')
    from inspection_container_inventory import lifecycle_entry
    registry=ROOT/'.ops/container_retirements.json'
    with registry.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        value=json.loads(registry.read_text())
        write_private(state/('retirement-before-success.json' if success else 'retirement-before-failure.json'),value)
        if not success:
            # Remove only this attempt's predecessor records if a post-commit
            # failure forced restoration. Never overwrite another release's registry.
            ids={row['old']['Id'] for row in rows}
            value['entries']=[e for e in value['entries'] if not (
                e['id'] in ids and e.get('evidence')==str(state/'verified.json'))]
        for row in rows:
            target=inspect(row['spec']['container'])
            require(target['State']['Running'] and target['State'].get('Health',{}).get('Status')=='healthy', '本次接替实例必须健康')
            item=inspect(row['old']['Id'] if success else row['new_id'])
            lifecycle='standby' if item['State'].get('Status')=='created' else 'retired'
            value['entries'].append(lifecycle_entry(item,successor=row['spec']['container'],
                lifecycle=lifecycle,reason='网格执行器风险证据发布已验证接替' if success else '网格执行器风险证据发布失败，候选撤回且原服务已恢复',
                evidence=str(state/('verified.json' if success else 'rollback.json'))))
        issues=set(registry_issues(value))
        require(issues<=baseline,'退役登记新增不一致: '+', '.join(sorted(issues-baseline)))
        fd,tmp=tempfile.mkstemp(prefix='.grid-executor-evidence-',dir=registry.parent)
        with os.fdopen(fd,'w') as out:
            json.dump(value,out,ensure_ascii=False,indent=2);out.flush();os.fsync(out.fileno())
        os.replace(tmp,registry)


def restart_rule(old):
    policy=old['HostConfig']['RestartPolicy'];rule=policy['Name'] or 'no'
    if rule=='on-failure' and policy.get('MaximumRetryCount'):rule+=':'+str(policy['MaximumRetryCount'])
    return rule


def graceful_stop(old):
    """SIGINT 让执行器走 asyncio 取消路径关闭交易所连接与账本，超时再降级 TERM。"""
    run('docker','update','--restart=no',old['Id'])
    run('docker','kill','--signal','INT',old['Id'])
    deadline=time.monotonic()+90
    while inspect(old['Id'])['State']['Running'] and time.monotonic()<deadline:
        time.sleep(2)
    if inspect(old['Id'])['State']['Running']:
        run('docker','stop','-t','30',old['Id'],timeout=60)
    require(not inspect(old['Id'])['State']['Running'],'旧执行器未确认停止，禁止启动候选')


def rollback_targets(rows, activated, state, source):
    failures=[]
    for row in reversed(rows):
        try:
            old=row['old'];new=row['new_id'];name=row['spec']['container']
            run('docker','update','--restart=no',new)
            if inspect(new)['State']['Running']:run('docker','stop','-t','30',new,timeout=60)
            require(not inspect(new)['State']['Running'], '候选未确认停止，禁止重启旧执行实例')
            run('docker','rename',new,name+'-failed-evidence-'+source[:8])
            if row in activated:
                require(stopped_sources(old['Id'],row['spec']['files'])==row['spec']['files'], '回退前旧源码已漂移')
                if inspect(old['Id'])['Name']!='/'+name:run('docker','rename',old['Id'],name)
                run('docker','update','--restart='+restart_rule(old),old['Id'])
                if not inspect(old['Id'])['State']['Running']:run('docker','start',old['Id'])
                deadline=time.monotonic()+180
                while True:
                    restored=inspect(old['Id'])
                    require(restored['State']['Running'] and not restored['State']['OOMKilled'], '旧实例恢复失败')
                    if restored['State'].get('Health',{}).get('Status')=='healthy':break
                    require(time.monotonic()<deadline,'旧实例健康检查超时');time.sleep(3)
                require(restored['Image']==old['Image'], '回退镜像不符')
        except Exception as exc:
            failures.append(dict(name=row['spec']['container'],error_type=type(exc).__name__,error=str(exc)))
    return failures


def release_images(plan, image, images=None):
    expected = {spec['name'] for spec in plan['services']}
    selected = {'grid': image} if images is None else dict(images)
    require(expected == {'grid'} and set(selected) == expected
            and all(isinstance(v, str) and v for v in selected.values()),
            'reviewed release image mapping incomplete or expanded')
    return selected


def main(*, images=None):
    source,image,run_number,run_id,attempt=sys.argv[1:]
    require(bool(re.fullmatch('[a-f0-9]{40}',source)),'发布 SHA 无效')
    plan=json.loads((BUNDLE/PLAN_RELATIVE).read_text())
    images=release_images(plan,image,images)
    deploy_id=f'{(int(run_number)<<8)|int(attempt):08X}'
    state=ROOT/'.releases'/(STATE_PREFIX+source)
    state.mkdir(mode=0o700,parents=True,exist_ok=False)
    rows=[]
    protected={}
    activated=[]
    with contextlib.ExitStack() as stack:
        for path in (ROOT/'.deploy_tmp/full-regression-driver.lock',ROOT/'.deploy_tmp/compose_deploy.lock',ROOT/'compose_deploy.lock'):
            h=stack.enter_context(path.open('a'));fcntl.flock(h,fcntl.LOCK_EX|fcntl.LOCK_NB)
        targets={r['container'] for r in plan['services']}
        for name in run('docker','ps','--format','{{.Names}}').splitlines():
            if name not in targets:
                item=inspect(name)
                protected[name]=protected_state(item)
        write_private(state/'protected.json',protected)
        baseline=set(registry_issues(json.loads((ROOT/'.ops/container_retirements.json').read_text())))
        write_private(state/'registry-baseline.json',sorted(baseline))
        manifest=ROOT/'database/postgres/permissions.json'
        require(hashlib.sha256(manifest.read_bytes()).hexdigest()==plan['permission_manifest_sha256'],'权限清单已变化')
        def audit(name):
            result=json.loads(run('python3',str(BUNDLE/'scripts/database_permissions.py'),'audit','--env','prod','--manifest',str(manifest)))
            require(result.get('ok') is True and not result.get('issues'),'权限审计失败')
            write_private(state/name,result)
        audit('permission-before.json')
        try:
            for spec in plan['services']:
                name=spec['container'];image=images[spec['name']]
                require(bool(re.fullmatch(r'ghcr.io/bearflower/trading-'+spec['name']+r'@sha256:[a-f0-9]{64}',image)),'镜像引用不合法')
                old=inspect(name)
                verify_predecessor(old,spec)
                require(sources(name,spec['files'])==spec['files'],'生产源文件已变化')
                write_private(state/(spec['name']+'-before.json'),old)
                run('docker','pull',image,timeout=300)
                metadata=json.loads(run('docker','image','inspect',image))[0]
                require(metadata['Config'].get('Labels',{}).get('org.opencontainers.image.revision')==source,'镜像来源不匹配')
                version=run('docker','run','--rm','--network','none','--entrypoint','cat',image,'/app/VERSION')
                require(version.splitlines()==['GIT_SHA='+source,'DEPLOY_ID='+deploy_id,'BUILD_RUN_ID='+run_id,'BUILD_RUN_ATTEMPT='+attempt],'版本文件不匹配')
                expected={p:hashlib.sha256(source_path(spec,p).read_bytes()).hexdigest() for p in spec['files']}
                body=prepare_candidate(build_container_body(old,metadata['Id'],source),old,spec,metadata,source)
                ident=create_container(name+'-evidence-ready-'+source[:8],body)
                row=dict(spec=spec,old=old,new_id=ident,body=body,expected=expected,version=version,image=image,image_created=metadata['Created'])
                rows.append(row)
                validate_runtime(inspect(ident),body)
                offline=run('docker','run','--rm','--network','none','--entrypoint','sha256sum',image,*['/app/'+p for p in expected])
                require({p.removeprefix('/app/'):h for h,p in (line.split() for line in offline.splitlines())}==expected,'构建文件摘要错误')
            audit('permission-activation.json')
            for row in rows:
                old=row['old'];name=row['spec']['container'];new=row['new_id']
                require(inspect(name)['Id']==old['Id'],'目标实例身份发生变化')
                before_stop(row)
                activated.append(row)
                graceful_stop(old)
                run('docker','rename',old['Id'],name+'-before-evidence-'+source[:8])
                run('docker','rename',new,name)
                run('docker','start',new)
                deadline=time.monotonic()+240
                healthy=False
                while time.monotonic()<deadline:
                    current=inspect(new)
                    require(current['State']['Running'] and not current['State']['OOMKilled'] and current['RestartCount']==0,'新实例退出、重启或内存异常')
                    if current['State'].get('Health',{}).get('Status')=='healthy':
                        healthy=True;break
                    time.sleep(3)
                require(healthy,'新实例健康检查超时')
                validate_runtime(inspect(new),row['body'])
                require(sources(name,row['expected'])==row['expected'],'运行文件摘要不匹配')
                output=subprocess.run(['docker','logs','--since',current['State']['StartedAt'],new],
                    text=True,capture_output=True,timeout=30,check=True)
                logs=output.stdout+'\n'+output.stderr
                require(not re.search(r'ModuleNotFoundError|permission denied|deadlock detected|execution lock is held',logs,re.I),'新业务日志出现阻断异常')
                row['md5']=run('docker','exec',name,'md5sum',*['/app/'+p for p in row['expected']])
                require({p.removeprefix('/app/'):h for h,p in (line.split() for line in row['md5'].splitlines())}=={p:hashlib.md5(source_path(row['spec'],p).read_bytes()).hexdigest() for p in row['expected']},'运行文件 MD5 不匹配')
                verify_business(row,state)
                row['started_at']=current['State']['StartedAt']
                row['old_retired']=inspect(old['Id'])
                run('docker','update','--restart='+restart_rule(old),new)
            for name,before in protected.items():
                verify_protected(before,inspect(name))
            require(inspect('trading_system-kline-monitor')['State']['Health']['Status']=='healthy','K线监控不健康')
            audit('permission-after.json')
            write_private(state/'verified.json',dict(source=source,deploy_id=deploy_id,run_id=run_id,
                preexisting_health={n:v['health'] for n,v in protected.items() if v['health'] not in (None,'healthy')},
                services=[dict(name=r['spec']['container'],image=r['image'],new_id=r['new_id'],
                    started_at=r['started_at'],files=r['expected'],md5=r['md5'],version=r['version'],image_created=r['image_created']) for r in rows]))
            register_retirements(rows,state,True,baseline)
        except BaseException as exc:
            if (state/'verified.json').exists():
                os.replace(state/'verified.json',state/'pre-rollback-verification.json')
            failures=rollback_targets(rows,activated,state,source)
            write_private(state/'rollback.json',dict(error_type=type(exc).__name__,error=str(exc),failures=failures))
            if not failures:
                try:register_retirements(rows,state,False,baseline)
                except Exception as registry_error:
                    write_private(state/'rollback-registry-failure.json',dict(error_type=type(registry_error).__name__,error=str(registry_error)))
            raise
        print(json.dumps(dict(source=source,deploy_id=deploy_id,evidence=str(state))))


if __name__=='__main__':
    main()
