"""Replace only pinned financial consumers, with scoped rollback and evidence."""
from __future__ import annotations
import argparse,contextlib,copy,fcntl,hashlib,json,os,re,subprocess,sys,tempfile,time
from pathlib import Path
BUNDLE=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(BUNDLE))
from scripts.dividend_release import candidate_body,validate_plan,require,retire_failed_candidate
from scripts.deploy_full_regression import create_container,inspect,run,validate_staged_runtime,write_private
ROOT=Path('/root/trading_system')


def hashes(container,paths):
    return {p.removeprefix('/app/'):h for h,p in (line.split() for line in run('docker','exec',container,'sha256sum',*['/app/'+p for p in paths]).splitlines())}


def validate_runtime(container,body):
    normalized=copy.deepcopy(container)
    if normalized['HostConfig'].get('OomKillDisable') is None and 'OomKillDisable' in normalized['HostConfig']:
        normalized['HostConfig']['OomKillDisable']=False
    validate_staged_runtime(normalized,body)


def policy(row):
    value=row['HostConfig']['RestartPolicy'];name=value['Name']
    return name+(':'+str(value['MaximumRetryCount']) if name=='on-failure' and value.get('MaximumRetryCount') else '')


def grid_probe(state,name):
    code='import asyncio,json,os; from scripts.grid_release_guard import inspect_grid; print(json.dumps(asyncio.run(inspect_grid(os.environ))))'
    value=json.loads(run('docker','exec','trading_system-grid-executor','python','-B','-c',code,timeout=180).splitlines()[-1])
    require(value.get('read_only') and value.get('live_journal_untouched') and value.get('snapshot_stable') and value.get('heartbeat_fresh'),'grid read-only proof incomplete')
    write_private(state/name,value)


def register_retired(state,rows,task_result=None):
    sys.path.insert(0,'/root/inspection')
    from inspection_container_inventory import lifecycle_entry,partition
    registry=ROOT/'.ops/container_retirements.json'
    with registry.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        value=json.loads(registry.read_text());write_private(state/'retirement-before.json',value)
        for old,successor in rows:
            value['entries'].append(lifecycle_entry(old,successor=successor,lifecycle=('completed_task' if task_result is not None else 'standby' if old['State']['Status']=='created' else 'retired'),result=task_result,reason='分红费用完整财务修复，已核验后继或回退',evidence=str(state/('result.json' if task_result is not None else 'verified.json'))))
        ids=run('docker','ps','-aq').split()
        _,_,issues=partition(json.loads(run('docker','inspect',*ids)),value)
        require(not issues,'retired inventory verification failed')
        fd,path=tempfile.mkstemp(prefix='.dividend-',dir=registry.parent)
        with os.fdopen(fd,'w') as out:json.dump(value,out,ensure_ascii=False,indent=2);out.flush();os.fsync(out.fileno())
        os.replace(path,registry)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source');parser.add_argument('images',type=Path);parser.add_argument('run_number',type=int);parser.add_argument('run_id');parser.add_argument('attempt',type=int)
    args=parser.parse_args();source=args.source
    require(bool(re.fullmatch('[a-f0-9]{40}',source)),'invalid source')
    plan=json.loads((BUNDLE/'deployment/dividend-funding/plan.json').read_text());validate_plan(plan)
    images=json.loads(args.images.read_text());require(set(images)=={i['name'] for i in plan['images']},'image set mismatch')
    deploy_id=f'{(args.run_number<<8)|args.attempt:08X}'
    state=ROOT/'.releases'/('dividend-'+source);state.mkdir(mode=0o700,parents=True,exist_ok=False)
    rows=[];activated=[]
    with contextlib.ExitStack() as stack:
        for path in (ROOT/'.deploy_tmp/full-regression-driver.lock',ROOT/'.deploy_tmp/compose_deploy.lock',ROOT/'compose_deploy.lock'):
            h=stack.enter_context(path.open('a'));fcntl.flock(h,fcntl.LOCK_EX|fcntl.LOCK_NB)
        targets={s['container'] for s in plan['services']}
        protected={}
        for name in run('docker','ps','--format','{{.Names}}').splitlines():
            if name not in targets:
                item=inspect(name);protected[name]=(item['Id'],item['State']['StartedAt'])
        write_private(state/'protected.json',protected)
        manifest=ROOT/'database/postgres/permissions.json'
        require(hashlib.sha256(manifest.read_bytes()).hexdigest()==plan['permission_manifest_sha256'],'permission contract drift')
        def audit(stage):
            result=json.loads(run('python3',str(BUNDLE/'scripts/database_permissions.py'),'audit','--env','prod','--manifest',str(manifest)))
            require(result.get('ok') is True and not result.get('issues'),'permission audit failed')
            write_private(state/(stage+'.json'),result)
        audit('permission-before')
        byname={i['name']:i for i in plan['images']}
        try:
            for spec in plan['services']:
                build=byname[spec['build']];name=spec['container'];image=images[spec['build']]
                require(bool(re.fullmatch(re.escape(build['repository'])+'@sha256:[a-f0-9]{64}',image)),'untrusted candidate image')
                old=inspect(name)
                require(old['Id']==spec['base_container_id'] and old['Image']==spec['base_image_id'] and old['State']['Running'],'predecessor identity/state drift')
                existing={p:h for p,h in build['files'].items() if h is not None}
                require(hashes(name,existing)==existing,'production file drift')
                for path,h in build['files'].items():
                    if h is None:run('docker','exec',name,'test','!','-e','/app/'+path)
                write_private(state/(spec['build']+'-before.json'),old)
                run('docker','pull',image,timeout=300)
                metadata=json.loads(run('docker','image','inspect',image))[0]
                require(metadata['Config'].get('Labels',{}).get('org.opencontainers.image.revision')==source,'candidate source mismatch')
                version=run('docker','run','--rm','--network','none','--entrypoint','cat',image,'/app/VERSION')
                require(dict(l.split('=',1) for l in version.splitlines())==dict(GIT_SHA=source,DEPLOY_ID=deploy_id,BUILD_RUN_ID=args.run_id),'CI version mismatch')
                expected={p:hashlib.sha256((BUNDLE/p).read_bytes()).hexdigest() for p in build['files']}
                offline=run('docker','run','--rm','--network','none','--entrypoint','sha256sum',image,*['/app/'+p for p in expected])
                require({p.removeprefix('/app/'):h for h,p in (l.split() for l in offline.splitlines())}==expected,'candidate file mismatch')
                body=candidate_body(old,metadata['Id'],source,expected)
                new=create_container(name+'-dividend-ready-'+source[:8],body)
                row=dict(name=name,new_id=new,image_id=metadata['Id'],image=image,image_created=metadata['Created'],old=old,body=body,expected=expected,version=version)
                rows.append(row);validate_runtime(inspect(new),body)
            audit('permission-activation');grid_probe(state,'grid-before.json')
            for row in rows:
                old=row['old'];name=row['name'];new=row['new_id']
                require(inspect(name)['Id']==old['Id'],'predecessor replaced while staging')
                # The row is recorded before the first mutation, allowing rollback
                # even if stopping or renaming the predecessor fails.
                activated.append(row)
                run('docker','update','--restart=no',old['Id'])
                run('docker','stop','-t','30',old['Id'],timeout=90)
                run('docker','rename',old['Id'],name+'-before-dividend-'+source[:8])
                run('docker','rename',new,name);run('docker','start',new)
                deadline=time.monotonic()+240;healthy=False
                while time.monotonic()<deadline:
                    live=inspect(new)
                    require(live['State']['Running'] and not live['State']['OOMKilled'] and live['RestartCount']==0,'candidate stopped/restarted/OOM')
                    health=live['State'].get('Health',{}).get('Status')
                    if health=='healthy':healthy=True;break
                    time.sleep(3)
                require(healthy,'candidate health timeout')
                validate_runtime(live,row['body']);require(hashes(name,row['expected'])==row['expected'],'runtime code mismatch')
                logs=subprocess.run(['docker','logs','--since',live['State']['StartedAt'],new],capture_output=True,text=True,check=True,timeout=30)
                text=logs.stdout+'\n'+logs.stderr
                write_private(state/(name+'-logs.json'),{'logs':text})
                require(not re.search(r'ModuleNotFoundError|hrs_equity_denial_not_persisted|permission denied|deadlock detected|Traceback \(most recent call last\)',text,re.I),'blocking business log error')
                row['started_at']=live['State']['StartedAt']
                if name=='trading_system-grid-executor':grid_probe(state,'grid-after.json')
                run('docker','update','--restart='+policy(old),new)
            for name,identity in protected.items():
                live=inspect(name);require((live['Id'],live['State']['StartedAt'])==identity,'protected instance changed')
            require(inspect('trading_system-kline-monitor')['State']['Health']['Status']=='healthy','kline monitor unhealthy')
            audit('permission-after')
        except BaseException:
            failures=[]
            for row in reversed(activated):
                try:
                    old=row['old'];retire_failed_candidate(row,source)
                    if inspect(old['Id'])['Name']!='/'+row['name']:run('docker','rename',old['Id'],row['name'])
                    run('docker','update','--restart='+policy(old),old['Id'])
                    if not inspect(old['Id'])['State']['Running']:run('docker','start',old['Id'])
                except Exception as exc:failures.append(type(exc).__name__)
            write_private(state/'rollback.json',{'failures':failures})
            # Unstarted staged candidates already have restart=no; retain all
            # instances and evidence, with no broad cleanup.
            if not failures and rows:
                register_retired(state,[(inspect(r['new_id']),r['name']) for r in rows])
            raise
        register_retired(state,[(inspect(r['old']['Id']),r['name']) for r in rows])
        write_private(state/'verified.json',dict(source=source,deploy_id=deploy_id,run_id=args.run_id,
            services=[{k:r[k] for k in ('name','image','image_id','image_created','new_id','started_at','expected','version')} for r in rows]))
        print(json.dumps(dict(source=source,deploy_id=deploy_id,evidence=str(state))))

if __name__=='__main__':main()
