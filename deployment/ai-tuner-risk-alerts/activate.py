"""核验并替换 AI Tuner 风险告警事件服务，保留原实例及完整回退记录。"""
from __future__ import annotations
import contextlib
import copy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

BUNDLE=Path(__file__).resolve().parents[2]
ROOT=Path('/root/trading_system')
sys.path.insert(0,str(BUNDLE))
from scripts.deploy_full_regression import (build_container_body,create_container,inspect,
    run,validate_staged_runtime,write_private)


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


def validate_runtime(container,body):
    # Docker 启动后可能把未禁用 OOM killer 的 false 回读为 null。
    normalized=copy.deepcopy(container)
    host=normalized['HostConfig']
    if 'OomKillDisable' in host and host['OomKillDisable'] is None:
        host['OomKillDisable']=False
    validate_staged_runtime(normalized,body)


def main():
    source,ai_image,hrs_image,run_number,run_id,attempt=sys.argv[1:]
    require(bool(re.fullmatch('[a-f0-9]{40}',source)),'发布 SHA 无效')
    plan=json.loads((BUNDLE/'deployment/ai-tuner-risk-alerts/plan.json').read_text())
    images={"hrs":hrs_image,"ai-tuner":ai_image}
    deploy_id=f'{(int(run_number)<<8)|int(attempt):08X}'
    state=ROOT/'.releases'/('risk-alerts-'+source)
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
                protected[name]=(item['Id'],item['State']['StartedAt'])
        write_private(state/'protected.json',protected)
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
                expected={p:hashlib.sha256((BUNDLE/p).read_bytes()).hexdigest() for p in spec['files']}
                body=build_container_body(old,metadata['Id'],source)
                ident=create_container(name+'-alerts-ready-'+source[:8],body)
                row=dict(spec=spec,old=old,new_id=ident,body=body,expected=expected,version=version,image=image,image_created=metadata['Created'])
                rows.append(row)
                validate_runtime(inspect(ident),body)
                offline=run('docker','run','--rm','--network','none','--entrypoint','sha256sum',image,*['/app/'+p for p in expected])
                require({p.removeprefix('/app/'):h for h,p in (line.split() for line in offline.splitlines())}==expected,'构建文件摘要错误')
            audit('permission-activation.json')
            for row in rows:
                old=row['old'];name=row['spec']['container'];new=row['new_id']
                require(inspect(name)['Id']==old['Id'],'目标实例身份发生变化')
                run('docker','update','--restart=no',old['Id'])
                run('docker','stop','-t','30',old['Id'],timeout=60)
                run('docker','rename',old['Id'],name+'-before-alerts-'+source[:8])
                activated.append(row)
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
                require(not re.search(r'ModuleNotFoundError|hrs_equity_denial_not_persisted|permission denied|deadlock detected',logs,re.I),'新业务日志出现阻断异常')
                row['md5']=run('docker','exec',name,'md5sum',*['/app/'+p for p in row['expected']])
                require({p.removeprefix('/app/'):h for h,p in (line.split() for line in row['md5'].splitlines())}=={p:hashlib.md5((BUNDLE/p).read_bytes()).hexdigest() for p in row['expected']},'运行文件 MD5 不匹配')
                row['started_at']=current['State']['StartedAt']
                row['old_retired']=inspect(old['Id'])
                policy=old['HostConfig']['RestartPolicy']
                restart=policy['Name']
                if restart=='on-failure' and policy.get('MaximumRetryCount'):
                    restart+=':'+str(policy['MaximumRetryCount'])
                run('docker','update','--restart='+restart,new)
            for name,(identifier,started) in protected.items():
                live=inspect(name)
                require((live['Id'],live['State']['StartedAt'])==(identifier,started),'保护实例身份发生变化')
            require(inspect('trading_system-kline-monitor')['State']['Health']['Status']=='healthy','K线监控不健康')
            audit('permission-after.json')
        except BaseException:
            failures=[]
            for row in reversed(activated):
                try:
                    old=row['old'];new=row['new_id'];name=row['spec']['container']
                    if inspect(new)['State']['Running']:
                        run('docker','stop','-t','30',new,timeout=60)
                    if inspect(new)['Name']=='/'+name:
                        run('docker','rename',new,name+'-failed-alerts-'+source[:8])
                    if inspect(old['Id'])['Name']!='/'+name:
                        run('docker','rename',old['Id'],name)
                    run('docker','update','--restart='+old['HostConfig']['RestartPolicy']['Name'],old['Id'])
                    run('docker','start',old['Id'])
                except Exception as exc:
                    failures.append(type(exc).__name__)
            write_private(state/'rollback.json',{'failures':failures})
            raise
        # 完整身份匹配后，登记本次退役实例。
        sys.path.insert(0,'/root/inspection')
        from inspection_container_inventory import lifecycle_entry,partition
        registry=ROOT/'.ops/container_retirements.json'
        with registry.with_suffix('.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            original=registry.read_bytes();value=json.loads(original)
            write_private(state/'retirement-before.json',value)
            for row in rows:
                value['entries'].append(lifecycle_entry(row['old_retired'],successor=row['spec']['container'],
                    lifecycle='retired',reason='风险告警事件修复发布已验证接替',evidence=str(state/'verified.json')))
            ids=run('docker','ps','-aq').split()
            active,retired,issues=partition(json.loads(run('docker','inspect',*ids)),value)
            require(not issues,'退役登记核验失败')
            fd,tmp=tempfile.mkstemp(prefix='.patrol-release-',dir=registry.parent)
            with os.fdopen(fd,'w') as out:
                json.dump(value,out,ensure_ascii=False,indent=2);out.flush();os.fsync(out.fileno())
            os.replace(tmp,registry)
        write_private(state/'verified.json',dict(source=source,deploy_id=deploy_id,run_id=run_id,
            services=[dict(name=r['spec']['container'],image=r['image'],new_id=r['new_id'],
                started_at=r['started_at'],files=r['expected'],md5=r['md5'],version=r['version'],image_created=r['image_created']) for r in rows]))
        print(json.dumps(dict(source=source,deploy_id=deploy_id,evidence=str(state))))


if __name__=='__main__':
    main()
