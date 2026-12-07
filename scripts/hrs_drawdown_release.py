#!/usr/bin/env python3
"""按冻结清单接替共享依赖；失败时保持停止，不复活已关闭的交易进程。"""
import argparse
import copy
import fcntl
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys
import subprocess
import time
from contextlib import ExitStack

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
BUNDLE_EXECUTABLES={
    'scripts/hrs_drawdown_release.py','scripts/hrs_entry_protocol_successor.py',
    'scripts/hrs_entry_protocol_host.py','scripts/hrs_entry_protocol_install.py',
    'scripts/hrs_entry_protocol_publish.py','scripts/deploy_full_regression.py',
    'scripts/full_regression_build.py','scripts/database_permissions.py',
    'deployment/ai-tuner-risk-alerts/activate.py','deployment/hrs-drawdown-budget/prepare.py',
    'strategies/hrs/entry_protocol_contract.py','strategies/hrs/__init__.py','ai_tuner/allocation/entry_protocol.py'}


def verify_bundle_inventory(root,trusted):
    if not BUNDLE_EXECUTABLES<=set(trusted):raise RuntimeError('complete executable dependency inventory required')
    for path,expected in trusted.items():
        target=root/path
        if (Path(path).is_absolute() or not target.resolve().is_relative_to(root.resolve()) or target.is_symlink()
                or hashlib.sha256(target.read_bytes()).hexdigest()!=expected):
            raise RuntimeError('release bundle source integrity failed')


# 在导入发布包中的任何非标准库代码之前校验 CI 完整源码清单。
if __name__=='__main__':
    gate=argparse.ArgumentParser(add_help=False);gate.add_argument('--bundle',type=Path,required=True)
    early,_unknown=gate.parse_known_args()
    try:
        require_root=early.bundle.resolve()
        if require_root!=ROOT:raise ValueError()
        trusted=json.loads((ROOT/'release-candidates/manifest.json').read_text())['tooling_files']
        verify_bundle_inventory(ROOT,trusted)
    except Exception:raise SystemExit('release bundle integrity verification failed')

from scripts.deploy_full_regression import run, inspect, create_container, network_config, write_private
from scripts.hrs_entry_protocol_host import PsqlSession, host_epoch, inspect_runtime
from scripts.hrs_entry_protocol_publish import _snapshot, _profile, _event, publish, DockerHost, _input_counts, _snapshot_counts
from scripts.hrs_entry_protocol_successor import succeed, SuccessorDockerInstallation, authenticated_baseline
from strategies.hrs.entry_protocol_contract import digest


def load_helper(name,path):
    spec=importlib.util.spec_from_file_location(name,path);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


_driver=load_helper('drawdown_driver',ROOT/'deployment/ai-tuner-risk-alerts/activate.py')
_prepare=load_helper('drawdown_prepare',ROOT/'deployment/hrs-drawdown-budget/prepare.py')


def require(value,reason):
    if not value:raise RuntimeError(reason)


SHARED_CONSUMERS={
    'trading_system-btc_eth','trading_system-btc_eth_aggressive','trading_system-new_coin',
    'trading_system-mtcps-xau-shadow','trading_system-mtcps-xau-calibrated-shadow',
    'trading_system-grid','trading_system-grid-executor','trading_system-grid-dashboard-exporter',
    'trading_system-grid-pg-projector','trading_system-grid-notifier','trading_system-grid-realtime',
    'trading_system-hrs','trading_system-hrs-acceptance','trading_system-execution-facts',
    'trading_system-market-cap','trading_system-income-attribution','ai-tuner','ai-tuner-snapshot',
    'ai-tuner-funding-schedule','data-backend','dashboard-api'}


def validate_consumer_scope(running,targets):
    require(set(running)&SHARED_CONSUMERS==set(targets),'running shared dependency consumer omitted or scope expanded')


def load_receipts(directory,manifest):
    require({s['family'] for s in manifest['services'].values()}==set(_prepare.FAMILIES),'manifest image scope incomplete')
    pairs=[line.split('=',1) for line in manifest['version'].splitlines()]
    require(all(len(p)==2 for p in pairs) and len({p[0] for p in pairs})==len(pairs),'malformed CI VERSION')
    versions=dict(pairs)
    require(set(versions)=={'GIT_SHA','DEPLOY_ID','BUILD_RUN_ID','BUILD_RUN_ATTEMPT'} and versions['GIT_SHA']==manifest['source_sha'],'CI VERSION source identity mismatch')
    images={};builds=set()
    for name in manifest['services']:
        receipt=json.loads((directory/(name+'.json')).read_text())
        require(all(receipt.get(k)==manifest[k] for k in ('source_sha','plan_sha256','version')),'candidate receipt build identity drift')
        require(receipt.get('service')==name and all(receipt.get(k)==v for k,v in manifest['services'][name].items()),'candidate receipt manifest drift')
        require(re.fullmatch('sha256:[a-f0-9]{64}',receipt.get('image_id','')),'candidate receipt image ID missing')
        require(str(receipt.get('run_id','')).isdigit() and str(receipt.get('run_attempt','')).isdigit(),'candidate CI identity missing')
        require(str(receipt['run_id'])==versions['BUILD_RUN_ID'] and str(receipt['run_attempt'])==versions['BUILD_RUN_ATTEMPT'],'receipt run identity differs from CI VERSION')
        builds.add((receipt['run_id'],receipt['run_attempt']))
        images[name]=receipt['image']
    require(len(builds)==1,'mixed CI builds prohibited')
    return images


def validate_stack_sources(hashes):
    for path,expected in hashes.items():
        target=Path(path)
        require(target.is_absolute(),'compose source path must be absolute')
        if expected is None:
            require(not target.exists(),'missing historical compose source changed')
        else:
            require(target.is_file() and hashlib.sha256(target.read_bytes()).hexdigest()==expected,'consumer compose source drift')


def compose_overlay(rows,images):
    services={}
    for row in rows:
        name=row['consumer']['service']
        require(name not in services,'duplicate compose service')
        service=dict(image=images[row.get('variant',row['family'])])
        if row['consumer']['container']=='trading_system-hrs':service['restart']='no'
        services[name]=service
    return dict(services=services)


def validate_effective_compose(before,after,overlay):
    expected=copy.deepcopy(before)
    for service,patch in overlay['services'].items():
        require(service in expected['services'],'compose consumer missing')
        expected['services'][service].update(patch)
    require(expected==after,'effective compose changed outside reviewed image pins')


def validate_candidate_identity(metadata,receipt):
    require(metadata['Id']==receipt['image_id'] and metadata['Config'].get('Labels',{}).get('org.opencontainers.image.revision')==receipt['source_sha'],'candidate does not match exact CI config digest')


def activate(rows,ops):
    """全部前置检查及候选创建完成后才停机；异常路径绝不启动旧实例。"""
    staged=[]
    try:
        ops.preflight(rows)
        for row in rows:staged.append(ops.stage(row))
        for row in staged:
            ops.stop(row)
            hrs=row['consumer']['container']=='trading_system-hrs'
            if hrs:ops.terminal_stop(row)
            ops.start(row)
            if hrs:
                ops.successor(row)
                ops.certify(row)
            ops.verify(row)
        ops.finish(staged)
    except BaseException:
        ops.fail_closed(staged)
        raise


def clone_body(old,image_id,source,paths):
    """只接替镜像及来源身份；保留所有现有配置与网络，拒绝源码被挂载覆盖。"""
    body=copy.deepcopy(old['Config']);body.pop('Hostname',None);body.pop('MacAddress',None)
    host=copy.deepcopy(old['HostConfig'])
    targets=[m['Destination'] for m in old.get('Mounts',[])]
    require(not any('/app/'+p==t or ('/app/'+p).startswith(t.rstrip('/')+'/')
        for t in targets for p in (*paths,'VERSION')),'source hidden by runtime mount')
    if host.get('OomKillDisable') is None and 'OomKillDisable' in host:host['OomKillDisable']=False
    host['RestartPolicy']={'Name':'no','MaximumRetryCount':0}
    labels=dict(body.get('Labels') or {});labels['org.opencontainers.image.revision']=source
    labels['codex.hrs_drawdown_budget.source']=source;body['Labels']=labels
    if old['Name']=='/trading_system-hrs':
        entries=body.get('Env') or []
        require(len({e.split('=',1)[0] for e in entries})==len(entries),'duplicate runtime environment')
        env=dict(e.split('=',1) for e in entries);env.update(HRS_IMAGE_REVISION=source,HRS_RELEASE_SHA=source)
        body['Env']=[k+'='+v for k,v in env.items()]
    body.update(Image=image_id,HostConfig=host,NetworkingConfig={'EndpointsConfig':network_config(old)})
    return body


class ProductionOps:
    def __init__(self,project,bundle,plan,manifest,images,protocol,baseline_path):
        self.project,self.bundle,self.plan,self.manifest=project,bundle,plan,manifest
        self.images,self.protocol,self.baseline_path=images,protocol,baseline_path
        self.source=manifest['source_sha'];self.state=project/'.releases'/('hrs-drawdown-budget-'+self.source)
        self.before={};self.protected={};self.mutated=[];self.owned_state=False;self.created_ids=[]

    def audit(self,name):
        result=json.loads(run('python3',str(self.bundle/'scripts/database_permissions.py'),'audit','--env','prod',
            '--manifest',str(self.project/'database/postgres/permissions.json')))
        require(result.get('ok') is True and not result.get('issues'),'database permission audit failed')
        write_private(self.state/name,result)

    def preflight(self,rows):
        _prepare.validate(self.plan)
        require(self.manifest['plan_sha256']==digest(self.plan),'reviewed plan digest drift')
        verify_bundle_inventory(self.bundle,self.manifest.get('tooling_files',{}))
        require(set(self.images)==set(self.manifest['services']),'incomplete image receipts')
        require(not self.state.exists(),'release attempt already exists')
        self.state.mkdir(mode=0o700,parents=True);self.owned_state=True
        require(hashlib.sha256((self.project/'database/postgres/permissions.json').read_bytes()).hexdigest()==
            self.plan['permission_manifest_sha256'],'production permission manifest drift')
        self.audit('permission-before.json')
        self.inspection_source=Path('/root/inspection/inspection_container_inventory.py')
        require(hashlib.sha256(self.inspection_source.read_bytes()).hexdigest()==self.protocol['inspection_inventory_sha256'],'host inspection policy source drift')
        targets={r['consumer']['container'] for r in rows}
        running=run('docker','ps','--format','{{.Names}}').splitlines()
        validate_consumer_scope(running,targets)
        for name in running:
            if name not in targets:self.protected[name]=_driver.protected_state(inspect(name))
        for row in rows:
            c=row['consumer'];old=inspect(c['container'])
            require(old['Id']==c['container_id'] and old['Image']==c['image_id'] and old['State']['Running'], 'predecessor container changed')
            prior={('src/'+p.removeprefix('services/data_backend/src/') if row['family']=='data-backend' and p.startswith('services/data_backend/src/') else p):h for p,h in c['files'].items()}
            require(_driver.sources(old['Id'],prior)==prior,'predecessor source changed')
            self.before[c['container']]=old
            write_private(self.state/(c['container']+'-before.json'),old)
            variant=self.manifest['services'][row.get('variant',row['family'])]
            run('docker','pull',variant['base_image'],timeout=300)
            base=json.loads(run('docker','image','inspect',variant['base_image']))[0]
            require(base['Id']==old['Image'],'consumer does not match its reviewed base variant')
            expected=variant['expected']
            require(expected=={dest:self.plan['changed_files'][source] for dest,source in variant['source_paths'].items()},'candidate manifest source scope changed')
        current={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.project/'.deploy_tmp').glob('*active.json')}
        require(current==self.protocol['active_pin_hashes'],'concurrent deployment pin changed')
        self.pin_hashes=current
        compose_files=self.protocol['compose_files']
        require(compose_files and len(compose_files)==len(set(compose_files)),'authoritative compose stack missing')
        require(set(compose_files)==set(self.protocol['compose_file_hashes']),'compose source hashes missing')
        for path in compose_files:
            require(Path(path).is_absolute() and hashlib.sha256(Path(path).read_bytes()).hexdigest()==self.protocol['compose_file_hashes'][path],'authoritative compose stack drift')
        self.compose_files=compose_files
        self.consumer_compose_stacks=self.protocol.get('consumer_compose_stacks',{})
        for stack in self.consumer_compose_stacks.values():validate_stack_sources(stack.get('hashes',{}))
        self.overlay=compose_overlay(rows,self.images)
        self.overlay_path=self.state/'compose.images.json'
        write_private(self.overlay_path,self.overlay)
        self.compose_before=self.compose_config(compose_files)
        validate_effective_compose(self.compose_before,self.compose_config(compose_files+[str(self.overlay_path)]),self.overlay)
        with PsqlSession() as session:
            snapshot=_snapshot(session,self.protocol['account_id']);boundary=_profile(snapshot['facts'],self.protocol['account_id'],None)
            require(boundary['id']==self.protocol['boundary_id'] and boundary['payload']['profile_hash']==self.protocol['profile_hash'],'protocol profile predecessor changed')
            self.old_boundary=boundary
            origins=[f for f in snapshot['facts'] if f['kind']=='capture_boundary' and f['payload'].get('installation_baseline_digest')==boundary['payload']['installation_baseline_digest']]
            authenticated_baseline(self.baseline_path,min(origins,key=lambda f:int(f['id'])))
        for name in ('trading_system-kline','trading_system-kline-monitor'):
            live=inspect(name);require(live['State']['Running'] and live['State'].get('Health',{}).get('Status')=='healthy','kline unhealthy')

    def compose_config(self,files):
        command=['docker','compose','--profile','*','--project-directory',str(self.project),'--env-file',str(self.project/'.env')]
        for path in files:command+=['-f',path]
        return json.loads(run(*command,'config','--format','json'))

    def stage(self,row):
        family=row['family'];variant=row.get('variant',family);consumer=row['consumer'];ref=self.images[variant]
        require(re.fullmatch('ghcr.io/bearflower/trading-'+family+r'@sha256:[a-f0-9]{64}',ref),'immutable candidate image required')
        run('docker','pull',ref,timeout=300)
        metadata=json.loads(run('docker','image','inspect',ref))[0]
        receipt=json.loads((self.bundle/('release-candidates/'+variant+'.json')).read_text())
        validate_candidate_identity(metadata,receipt)
        require(metadata['Config'].get('Labels',{}).get('org.opencontainers.image.revision')==self.source,'candidate source revision mismatch')
        version=run('docker','run','--rm','--network','none','--read-only','--entrypoint','cat',ref,'/app/VERSION')
        require(version.strip()==self.manifest['version'].strip(),'CI VERSION identity mismatch')
        expected=self.manifest['services'][variant]['expected']
        actual=run('docker','run','--rm','--network','none','--read-only','--entrypoint','sha256sum',ref,*['/app/'+p for p in expected])
        require({p.removeprefix('/app/'):h for h,p in (line.split() for line in actual.splitlines())}==expected,'candidate source hash mismatch')
        old=self.before[consumer['container']];body=clone_body(old,metadata['Id'],self.source,expected)
        base_label=metadata['Config'].get('Labels',{}).get('codex.hrs_drawdown_budget.base_image')
        require(base_label==self.manifest['services'][variant]['base_image'],'candidate reviewed base image label mismatch')
        body['Labels']['codex.hrs_drawdown_budget.base_image']=base_label
        ident=create_container(consumer['container']+'-drawdown-ready-'+self.source[:8],body)
        self.created_ids.append(ident)
        write_private(self.state/(consumer['container']+'-staged.json'),dict(container_id=ident,image=ref,predecessor_id=old['Id'],body_sha256=digest(body)))
        _driver.validate_runtime(inspect(ident),body)
        return dict(row,new_id=ident,old=old,body=body,expected=expected,image=ref,image_created=metadata['Created'],version=version)

    def stop(self,row):
        old=row['old'];c=row['consumer'];live=inspect(c['container'])
        require(live['Id']==old['Id'] and live['Image']==old['Image'],'predecessor CAS failed')
        variant=self.manifest['services'][row.get('variant',row['family'])]
        prior={dest:c['files'][source] for dest,source in variant['source_paths'].items()}
        require(_driver.sources(old['Id'],prior)==prior,'pre-stop source drift')
        self.audit('permission-activation.json')
        self.mutated.append(row)
        run('docker','update','--restart=no',old['Id'])
        run('docker','stop','-t','30',old['Id'],timeout=60)
        require(not inspect(old['Id'])['State']['Running'],'predecessor stop not proven')

    def terminal_stop(self,row):
        account=self.protocol['account_id'];deadline=time.monotonic()+60
        while True:
            with PsqlSession() as session:
                snapshot=_snapshot(session,account)
                old=row['old'];admissions=[a for a in snapshot['runtime']['admissions'] if a['container_id']==old['Id']]
                require(len(admissions)==1,'predecessor admission missing')
                descriptor=inspect_runtime(inspect(old['Id']),self.old_boundary['payload'],
                    observed_at=snapshot['observed_at'],source_hashes=None,epoch=host_epoch())
                with session.transaction(account):
                    if _input_counts(session,account)!=_snapshot_counts(snapshot):
                        require(time.monotonic()<deadline,'terminal stop prefix remains busy')
                        continue
                    _event(session,account,admissions[0],'stopped',snapshot['observed_at'],runtime=descriptor)
                    return

    def start(self,row):
        name=row['consumer']['container'];old=row['old']
        run('docker','rename',old['Id'],name+'-before-drawdown-'+self.source[:8])
        run('docker','rename',row['new_id'],name);run('docker','start',row['new_id'])
        deadline=time.monotonic()+240
        while True:
            live=inspect(row['new_id'])
            require(live['State']['Running'] and live['RestartCount']==0 and not live['State']['OOMKilled'],'candidate exited or restarted')
            if live['State'].get('Health',{}).get('Status') in (None,'healthy'):break
            require(time.monotonic()<deadline,'candidate health timeout');time.sleep(3)

    def successor(self,row):
        protocol=self.protocol;deadline=time.monotonic()+60
        while True:
            with PsqlSession() as session:
                result=succeed(session,SuccessorDockerInstallation(container=row['consumer']['container']),
                    account_id=protocol['account_id'],release_sha=self.source,baseline_path=self.baseline_path,
                    guard_files=json.loads((self.bundle/('release-candidates/'+row.get('variant','hrs')+'-guard-files.json')).read_text()),expected_boundary_id=protocol['boundary_id'],
                    expected_profile_hash=protocol['profile_hash'],expected_container_id=row['old']['Id'],expected_slot=protocol['slot'])
            if result['status']=='INSTALLED':break
            require(result['status']=='WAITING' and time.monotonic()<deadline,'successor boundary blocked')
            time.sleep(1)
        self.successor_result=result;write_private(self.state/'successor.json',result)

    def certify(self,row):
        deadline=time.monotonic()+600
        while True:
            with PsqlSession() as session:
                result=publish(session,DockerHost(),account_id=self.protocol['account_id'],auto=True,
                    boundary_id=self.successor_result['capture_boundary_id'])
            write_private(self.state/'certificate-last.json',result)
            if result['status'] in ('PUBLISHED','UNCHANGED'):return
            require(result.get('reason') in ('runtime_continuity_unproven','eligible_interval_not_settled','certificate_prefix_changed',
                'observation_prefix_changed','publisher_inputs_or_storage_unproven'),'successor certificate denied')
            require(time.monotonic()<deadline,'successor committed boot or settled certificate missing');time.sleep(10)

    def verify(self,row):
        live=inspect(row['new_id']);_driver.validate_runtime(live,row['body'])
        require(live['State']['Running'] and live['RestartCount']==0,'candidate runtime unproven')
        require(_driver.sources(row['new_id'],row['expected'])==row['expected'],'live source hash mismatch')
        md5=run('docker','exec',row['new_id'],'md5sum',*['/app/'+p for p in row['expected']])
        source_paths=self.manifest['services'][row.get('variant',row['family'])]['source_paths']
        expected={p:hashlib.md5((self.bundle/source_paths[p]).read_bytes()).hexdigest() for p in row['expected']}
        require({p.removeprefix('/app/'):h for h,p in (line.split() for line in md5.splitlines())}==expected,'live MD5 mismatch')
        output=subprocess.run(['docker','logs','--since',live['State']['StartedAt'],row['new_id']],text=True,capture_output=True,timeout=30)
        require(output.returncode==0,'business logs unavailable')
        logs=output.stdout+'\n'+output.stderr
        require(run('docker','exec',row['new_id'],'cat','/app/VERSION').strip()==self.manifest['version'].strip(),'runtime CI VERSION drift')
        require(logs and not re.search(r'ModuleNotFoundError|Traceback|permission denied|deadlock detected',logs,re.I),'business logs blocked or missing')
        write_private(self.state/(row['consumer']['container']+'-verified.json'),dict(image=row['image'],image_created=row['image_created'],
            container_id=row['new_id'],started_at=live['State']['StartedAt'],version=row['version'],hashes=row['expected'],md5=md5,logs_sha256=hashlib.sha256(logs.encode()).hexdigest()))

    def finish(self,rows):
        for name,before in self.protected.items():_driver.verify_protected(before,inspect(name))
        self.audit('permission-after.json')
        for name in ('trading_system-kline','trading_system-kline-monitor'):
            require(inspect(name)['State'].get('Health',{}).get('Status')=='healthy','kline final health gate failed')
        for row in rows:
            require(inspect(row['new_id'])['State']['Running'],'candidate unexpectedly stopped')
        for row in rows:
            if row['consumer']['container']!='trading_system-hrs':
                run('docker','update','--restart='+_driver.restart_rule(row['old']),row['new_id'])
                row['body']['HostConfig']['RestartPolicy']=copy.deepcopy(row['old']['HostConfig']['RestartPolicy'])
            _driver.validate_runtime(inspect(row['new_id']),row['body'])
        require({p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.project/'.deploy_tmp').glob('*active.json')}==self.pin_hashes,'other deployment pins changed')
        for path in self.compose_files:
            require(hashlib.sha256(Path(path).read_bytes()).hexdigest()==self.protocol['compose_file_hashes'][path],'compose source changed during activation')
        validate_effective_compose(self.compose_before,self.compose_config(self.compose_files+[str(self.overlay_path)]),self.overlay)
        for stack in self.consumer_compose_stacks.values():validate_stack_sources(stack.get('hashes',{}))
        proof=dict(source_sha=self.source,status='active',state=str(self.state),containers=[r['new_id'] for r in rows],protocol=self.successor_result,
            compose_files=self.compose_files+[str(self.overlay_path)],overlay=str(self.overlay_path),overlay_sha256=hashlib.sha256(self.overlay_path.read_bytes()).hexdigest(),
            supersedes_compose_images=True,compose_validation_only=True,prior_pin_hashes=self.pin_hashes,
            consumer_compose_stacks={name:dict(stack,successor_overlay=str(self.overlay_path)) for name,stack in self.consumer_compose_stacks.items()},
            actual_runtime_preserved_by='exact predecessor Config/HostConfig/network clone; root compose files are semantic baseline only')
        write_private(self.state/'verified.json',proof)
        require(hashlib.sha256(self.inspection_source.read_bytes()).hexdigest()==self.protocol['inspection_inventory_sha256'],'host retirement policy changed during activation')
        _driver.register_retirements([dict(row,spec=dict(container=row['consumer']['container'])) for row in rows],self.state,True)
        write_private(self.project/'.deploy_tmp/hrs-drawdown-budget-active.json',proof)

    def fail_closed(self,rows):
        failures=[];proof=[]
        for ident in sorted(set(self.created_ids)|{row['new_id'] for row in rows}):
            try:
                run('docker','update','--restart=no',ident)
                if inspect(ident)['State']['Running']:run('docker','stop','-t','30',ident,timeout=60)
                live=inspect(ident)
                require(not live['State']['Running'],'candidate remains live')
                proof.append(dict(container_id=ident,running=False))
            except Exception:failures.append(ident)
        if self.owned_state:
            verified=self.state/'verified.json'
            if verified.exists():verified.rename(self.state/'pre-failure-verification.json')
            write_private(self.state/'blocked.json',dict(status='BLOCKED_DATA',candidate_stop_failures=failures,candidates=proof,
                old_restarts_attempted=False,stopped_predecessors=[r['old']['Id'] for r in self.mutated]))


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle',type=Path,required=True);parser.add_argument('--project',type=Path,default=Path('/root/trading_system'))
    parser.add_argument('--baseline-path',type=Path,required=True)
    args=parser.parse_args(argv);bundle=args.bundle.resolve();project=args.project.resolve()
    plan=json.loads((bundle/'deployment/hrs-drawdown-budget/plan.json').read_text())
    manifest=json.loads((bundle/'release-candidates/manifest.json').read_text())
    images=load_receipts(bundle/'release-candidates',manifest)
    protocol=json.loads((bundle/'deployment/hrs-drawdown-budget/protocol.json').read_text())
    with ExitStack() as stack:
        for path in (project/'.deploy_tmp/full-regression-driver.lock',project/'.deploy_tmp/compose_deploy.lock',project/'compose_deploy.lock'):
            handle=stack.enter_context(path.open('a'));fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        rows=[dict(family=s['name'],variant=s.get('variant',s['name']),consumer=c) for s in plan['services'] for c in s['containers']]
        rows.sort(key=lambda r:r['consumer']['container']!='trading_system-hrs')
        ops=ProductionOps(project,bundle,plan,manifest,images,protocol,args.baseline_path)
        activate(rows,ops)


if __name__=='__main__':main()
