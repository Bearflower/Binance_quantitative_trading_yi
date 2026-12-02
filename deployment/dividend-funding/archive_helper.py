"""Run the verified original-file import with the existing runtime credentials.

Exchange operations are GET only; dry-run is the default. No permissions or
account-mode changes. Raw originals remain mounted read-only and are never
embedded into the public image.
"""
import argparse,contextlib,fcntl,hashlib,json,re,sys,time
from pathlib import Path
BUNDLE=Path(__file__).resolve().parents[2];sys.path.insert(0,str(BUNDLE))
from scripts.dividend_release import candidate_body,require,validate_plan,result_from_logs
from scripts.deploy_full_regression import create_container,inspect,run,write_private
ROOT=Path('/root/trading_system')


def helper_body(old,image_id,source,folder,pin,apply):
    body=candidate_body(old,image_id,source,{'scripts/restore_pm_archive.py':None})
    body['Entrypoint']=['python','-B','-m','scripts.restore_pm_archive']
    body['Cmd']=['/run/pm-archive-proof','--manifest-sha256',pin]+(['--apply'] if apply else [])
    body['Healthcheck']={'Test':['NONE']};body['ExposedPorts']={}
    body['HostConfig']['PortBindings']={};body['HostConfig']['PublishAllPorts']=False
    body['HostConfig']['ReadonlyRootfs']=True
    body['HostConfig'].setdefault('Tmpfs',{})['/tmp']='rw,nosuid,nodev,noexec,size=64m'
    body['HostConfig']['Binds']=list(body['HostConfig'].get('Binds') or [])+[str(folder)+':/run/pm-archive-proof:ro']
    for network in body['NetworkingConfig']['EndpointsConfig'].values():network['Aliases']=[]
    return body


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('image');p.add_argument('source');p.add_argument('folder',type=Path);p.add_argument('--apply',action='store_true');args=p.parse_args()
    plan=json.loads((BUNDLE/'deployment/dividend-funding/plan.json').read_text());validate_plan(plan)
    spec=next(s for s in plan['services'] if s['build']=='execution-facts');image_spec=next(s for s in plan['images'] if s['name']=='execution-facts')
    require(bool(re.fullmatch(re.escape(image_spec['repository'])+'@sha256:[a-f0-9]{64}',args.image)),'untrusted helper image')
    require(bool(re.fullmatch('[a-f0-9]{40}',args.source)),'invalid source')
    require(args.folder.is_absolute() and args.folder.is_dir(),'absolute original-file folder required')
    require(hashlib.sha256((args.folder/'manifest.json').read_bytes()).hexdigest()==plan['archive_manifest_sha256'],'original manifest changed')
    state=ROOT/'.releases'/('dividend-archive-'+args.source+('-apply' if args.apply else '-dry'));state.mkdir(mode=0o700,exist_ok=False,parents=True)
    with contextlib.ExitStack() as stack:
        for path in (ROOT/'.deploy_tmp/full-regression-driver.lock',ROOT/'.deploy_tmp/compose_deploy.lock',ROOT/'compose_deploy.lock'):
            h=stack.enter_context(path.open('a'));fcntl.flock(h,fcntl.LOCK_EX|fcntl.LOCK_NB)
        manifest=ROOT/'database/postgres/permissions.json'
        require(hashlib.sha256(manifest.read_bytes()).hexdigest()==plan['permission_manifest_sha256'],'permission contract drift')
        audit=json.loads(run('python3',str(BUNDLE/'scripts/database_permissions.py'),'audit','--env','prod','--manifest',str(manifest)))
        write_private(state/'permission-before.json',audit);require(audit.get('ok') is True and not audit.get('issues'),'permissions failed')
        old=inspect(spec['container']);require(old['Id']==spec['base_container_id'] and old['Image']==spec['base_image_id'] and old['State']['Running'],'collector predecessor drift')
        run('docker','pull',args.image,timeout=300);metadata=json.loads(run('docker','image','inspect',args.image))[0]
        require(metadata['Config'].get('Labels',{}).get('org.opencontainers.image.revision')==args.source,'helper source mismatch')
        if args.apply:
            previous=ROOT/'.releases'/('dividend-archive-'+args.source+'-dry')/'result.json'
            value=json.loads(previous.read_text());require(value.get('dry_run') is True and value.get('manifest_sha256')==plan['archive_manifest_sha256'] and value.get('new_fills')==0 and value.get('new_income')==1,'reviewed dry-run proof required')
        body=helper_body(old,metadata['Id'],args.source,args.folder,plan['archive_manifest_sha256'],args.apply)
        name='dividend-archive-'+args.source[:8]+('-apply' if args.apply else '-dry')
        ident=create_container(name,body);write_private(state/'container.json',dict(id=ident,body=body,image=args.image))
        run('docker','start',ident)
        deadline=time.monotonic()+1500
        while time.monotonic()<deadline:
            live=inspect(ident)
            if not live['State']['Running']:break
            time.sleep(3)
        else:
            run('docker','stop','-t','30',ident,timeout=60);raise RuntimeError('bounded archive verification timed out')
        output=run('docker','logs',ident,timeout=60);write_private(state/'stdout.json',{'stdout':output})
        require(live['State']['ExitCode']==0,'archive helper failed; originals/evidence retained')
        result=result_from_logs(output,dict(manifest_sha256=plan['archive_manifest_sha256'],source='verified_historical_fapi',dry_run=not args.apply))
        require(inspect(spec['container'])['Id']==old['Id'],'live collector changed')
        write_private(state/'result.json',result)
        # The helper is a completed one-shot, not a replacement for the live
        # collector; register it with the existing inventory implementation.
        sys.path.insert(0,str(BUNDLE/'deployment/dividend-funding'))
        from activate import register_retired
        register_retired(state,[(live,spec['container'])],task_result=dict(success=True,error_count=0,logs_sha256=hashlib.sha256(output.encode()).hexdigest()))
        print(json.dumps(result))

if __name__=='__main__':main()
