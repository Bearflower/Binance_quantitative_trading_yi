"""Two-service evidence close release. All command output stays in private evidence."""
from __future__ import annotations
import contextlib
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import shutil
import sys
import tempfile
import time
import traceback

BUNDLE = Path(__file__).resolve().parents[2]
ROOT = Path('/root/trading_system')
sys.path.insert(0, str(BUNDLE))
from scripts.deploy_full_regression import network_config, create_container, validate_staged_runtime, write_private, runtime_fingerprint
_spec = importlib.util.spec_from_file_location('hrs_release_prepare', Path(__file__).with_name('prepare.py'))
_prepare = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_prepare)
FILES, SERVICES, SOURCE_KEY = _prepare.FILES, _prepare.SERVICES, _prepare.SOURCE_KEY
require = _prepare.require
EVIDENCE = None
COMMAND_NUMBER = 0

def run(*args, timeout=180):
    global COMMAND_NUMBER
    COMMAND_NUMBER += 1
    try:
        result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        if EVIDENCE:
            write_private(EVIDENCE / f'command-{COMMAND_NUMBER:04d}.json', {'argv':args,'timeout':True,'stdout':str(exc.stdout),'stderr':str(exc.stderr)})
        raise RuntimeError('command timed out; private evidence retained') from None
    if EVIDENCE:
        write_private(EVIDENCE / f'command-{COMMAND_NUMBER:04d}.json', {'argv':args,'returncode':result.returncode,'stdout':result.stdout,'stderr':result.stderr})
    require(result.returncode == 0, 'command failed; private evidence retained')
    return result.stdout.strip()

def inspect(name):
    return json.loads(run('docker', 'inspect', name))[0]

def validate_identity(source, images):
    require(bool(re.fullmatch('[a-f0-9]{40}', source)), 'invalid release SHA')
    require(set(images) == set(SERVICES), 'image service scope differs')
    require(all(re.fullmatch(r'ghcr.io/bearflower/trading-hrs@sha256:[a-f0-9]{64}', v) for v in images.values()), 'invalid immutable image')

def validate_image_metadata(metadata, image, source, spec):
    labels = metadata['Config'].get('Labels') or {}
    require(image in metadata.get('RepoDigests', [])
            and re.fullmatch('sha256:[a-f0-9]{64}', metadata.get('Id', ''))
            and metadata.get('Created')
            and labels.get('org.opencontainers.image.revision') == source
            and labels.get('codex.hrs_evidence_close.service') == spec['name']
            and labels.get('codex.hrs_evidence_close.base_image') == spec['base_image'],
            'candidate image identity mismatch')

def validate_manifest(path, expected):
    require(hashlib.sha256(path.read_bytes()).hexdigest() == expected, 'permission manifest drift')

def config_mount_hashes(old):
    """Read every read-only bind source, with type-separated content digests."""
    sources = set()
    actual = {m['Destination']:m['Source'] for m in old.get('Mounts', []) if m.get('Source')}
    for bind in old['HostConfig'].get('Binds') or []:
        parts = bind.split(':')
        require(len(parts) in (2,3), 'ambiguous bind source')
        if len(parts) == 3 and 'ro' in parts[2].split(','):
            sources.add(actual.get(parts[1], parts[0]))
    for mount in old['HostConfig'].get('Mounts') or []:
        if mount.get('ReadOnly'):
            sources.add(actual.get(mount['Target'], mount.get('Source','')))
    result = {}
    for source in sorted(sources):
        path = Path(source)
        require(path.is_absolute() and not any(p.is_symlink() for p in (path, *path.parents)), 'read-only source is relative or symlink')
        require(path.exists(), 'read-only source missing')
        if path.is_file():
            content = b'file-v1\0' + path.read_bytes()
        else:
            require(path.is_dir(), 'unsupported read-only source type')
            manifest = []
            for child in sorted(path.rglob('*')):
                require(not child.is_symlink(), 'read-only tree contains symlink')
                item = {'path':child.relative_to(path).as_posix()}
                if child.is_dir(): item['type'] = 'directory'
                else:
                    require(child.is_file(), 'unsupported read-only tree type')
                    item.update(type='file', sha256=hashlib.sha256(child.read_bytes()).hexdigest())
                manifest.append(item)
            content = b'directory-v1\0' + json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()
        result[source] = hashlib.sha256(content).hexdigest()
    return result

def reviewed_runtime(old, spec):
    require(runtime_fingerprint(old) == spec['runtime_fingerprint'], 'reviewed runtime fingerprint drift')
    require(config_mount_hashes(old) == spec['readonly_config_sha256'], 'read-only config content drift')
    require(old['HostConfig']['Memory'] == spec['memory'] and old['Config']['Cmd'] == spec['command'], 'reviewed memory/command drift')
    env = dict(e.split('=',1) for e in old['Config'].get('Env') or [])
    budgets = {k:v for k,v in env.items() if k in (SOURCE_KEY,'HRS_ACCEPTANCE_MAX_SOURCE_PAYLOAD_BYTES')}
    require(budgets == spec['current_budget_env'], 'reviewed predecessor budget drift')

def protected_snapshot(targets):
    names = set(run('docker','ps','--format','{{.Names}}').splitlines()) - targets
    result = {}
    for name in sorted(names):
        row = inspect(name)
        result[name] = {'id':row['Id'], 'started_at':row['State']['StartedAt'], 'image':row['Image'],
                        'running':row['State']['Running'], 'oom':row['State']['OOMKilled'],
                        'restart_count':row['RestartCount'], 'runtime':runtime_fingerprint(row)}
    return result

def candidate_body(old, image_id, source, spec):
    _prepare.validate_env(spec['runtime_env'])
    require(re.fullmatch('sha256:[a-f0-9]{64}', image_id) and re.fullmatch('[a-f0-9]{40}', source), 'invalid candidate identity')
    require(old['Name'].lstrip('/') in SERVICES.values(), 'unreviewed predecessor')
    body = copy.deepcopy(old['Config'])
    body.pop('Hostname', None)
    body.pop('MacAddress', None)
    entries = body.get('Env') or []
    require(all('=' in e for e in entries) and len({e.split('=',1)[0] for e in entries}) == len(entries), 'ambiguous environment')
    env = dict(e.split('=',1) for e in entries)
    env.update(spec['runtime_env'])
    env['HRS_IMAGE_REVISION'] = source
    if old['Name'] == '/trading_system-hrs' or 'HRS_RELEASE_SHA' in env:
        env['HRS_RELEASE_SHA'] = source
    labels = {key:value for key,value in (body.get('Labels') or {}).items()
              if not (key.startswith('codex.') and key.endswith('.source'))}
    labels.update({'codex.hrs_evidence_close.source':source, 'org.opencontainers.image.revision':source,
                   'codex.hrs_evidence_close.service':spec['name'],
                   'codex.hrs_evidence_close.base_image':spec['base_image']})
    body['Labels'] = labels
    body['Env'] = [k+'='+v for k,v in env.items()]
    host = copy.deepcopy(old['HostConfig'])
    if host.get('OomKillDisable') is None and 'OomKillDisable' in host:
        host['OomKillDisable'] = False
    host['RestartPolicy'] = {'Name':'no','MaximumRetryCount':0}
    targets = [b.split(':')[1] for b in host.get('Binds') or []]
    targets += [m.get('Target','') for m in host.get('Mounts') or []]
    require(not any(t and ('/app/'+p == t or ('/app/'+p).startswith(t.rstrip('/')+'/')) for t in targets for p in (*FILES,'VERSION')), 'source hidden by mount')
    body.update(Image=image_id, HostConfig=host, NetworkingConfig={'EndpointsConfig':network_config(old)})
    return body

def validate_predecessor(old, live):
    require(all(old[key] == live[key] for key in ('Id', 'Image', 'Config', 'HostConfig')), 'predecessor runtime drift')
    require(network_config(old) == network_config(live), 'predecessor network drift')

def runtime(row, body):
    normalized = copy.deepcopy(row)
    if normalized['HostConfig'].get('OomKillDisable') is None and 'OomKillDisable' in normalized['HostConfig']:
        normalized['HostConfig']['OomKillDisable'] = False
    validate_staged_runtime(normalized, body)

def file_hashes(container, algorithm='sha256sum'):
    value = run('docker','exec',container,algorithm,*['/app/'+p for p in FILES])
    return {p.removeprefix('/app/'):h for h,p in (line.split() for line in value.splitlines())}

def restart_policy(old):
    policy = old['HostConfig']['RestartPolicy']
    return policy['Name'] + (':'+str(policy['MaximumRetryCount']) if policy['Name']=='on-failure' and policy.get('MaximumRetryCount') else '')

def healthy(name):
    value = inspect(name)
    require(value['State']['Running'] and not value['State']['OOMKilled'] and value['RestartCount']==0, 'container not stable')
    require(value['State'].get('Health',{}).get('Status') == 'healthy', 'container not healthy')
    return value

def wait_business_logs(row, state, started_at, deadline):
    """Require this healthy process's business output within the startup deadline."""
    identifier = row['new_id']
    service = row['spec']['name']
    poll = 0
    while True:
        current = healthy(identifier)
        require(current['State']['StartedAt'] == started_at, 'candidate start identity changed')
        remaining = deadline-time.monotonic()
        require(remaining > 0, 'fresh business logs timed out')
        poll += 1
        try:
            output = subprocess.run(['docker','logs','--since',started_at,identifier],
                                    text=True,capture_output=True,timeout=min(30,remaining))
        except subprocess.TimeoutExpired as exc:
            write_private(state/(service+f'-logs-poll-{poll:03d}.json'),
                          {'since':started_at,'timeout':True,'stdout':str(exc.stdout),'stderr':str(exc.stderr)})
            raise RuntimeError('business log query timed out; private evidence retained') from None
        evidence = {'since':started_at,'stdout':output.stdout,'stderr':output.stderr,'returncode':output.returncode}
        write_private(state/(service+f'-logs-poll-{poll:03d}.json'),evidence)
        write_private(state/(service+'-logs.json'),evidence)
        logs = output.stdout+'\n'+output.stderr
        require(output.returncode == 0 and not re.search(
            r'ModuleNotFoundError|permission denied|deadlock detected|Traceback|hrs_equity_denial_not_persisted',logs,re.I),
            'business logs blocked')
        current = healthy(identifier)
        require(current['State']['StartedAt'] == started_at, 'candidate start identity changed')
        require(time.monotonic() < deadline, 'fresh business logs timed out')
        ready = (bool(re.search(r'(?:^|\s)event=hrs_acceptance_report_written(?:\s|$)',logs))
                 if service == 'hrs-acceptance' else bool(logs.strip()))
        if ready:
            return current
        time.sleep(max(0,min(3,deadline-time.monotonic())))

def register(rows, state, success):
    sys.path.insert(0, '/root/inspection')
    from inspection_container_inventory import lifecycle_entry, partition
    registry = ROOT / '.ops/container_retirements.json'
    with registry.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        value = json.loads(registry.read_text())
        write_private(state / ('retirement-before-success.json' if success else 'retirement-before-failure.json'), value)
        for row in rows:
            item = inspect(row['old']['Id'] if success else row['new_id'])
            require(not item['State']['Running'] and item['HostConfig']['RestartPolicy']['Name']=='no', 'retirement must be stopped with restart disabled')
            status = item['State']
            require(status.get('OOMKilled') is False and not status.get('Error')
                    and type(status.get('ExitCode')) is int, 'retirement contains invalid or failed runtime evidence')
            if status.get('Status') == 'created':
                require(not success and status['ExitCode'] == 0
                        and status.get('StartedAt') in ('', '0001-01-01T00:00:00Z'),
                        'standby must be a never-started candidate')
                lifecycle = 'standby'
            else:
                require(status.get('Status') == 'exited', 'retirement requires an exited service')
                require(success or status['ExitCode'] == 0, 'failed candidate exit requires explicit review')
                lifecycle = 'retired'
            value['entries'].append(lifecycle_entry(item, successor=row['spec']['container'], lifecycle=lifecycle, reason='HRS evidence close '+('verified predecessor' if success else 'failed candidate'), evidence=str(state / ('verified.json' if success else 'rollback.json'))))
        ids = run('docker','ps','-aq').split()
        _, _, issues = partition(json.loads(run('docker','inspect',*ids)), value)
        require(not issues, 'retirement registry validation failed')
        fd, temporary = tempfile.mkstemp(prefix='.hrs-evidence-',dir=registry.parent)
        with os.fdopen(fd,'w') as stream:
            json.dump(value,stream,ensure_ascii=False,indent=2); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary,registry)

def verify_old_restored(row, state):
    old = row['old']; identifier = old['Id']
    deadline = time.monotonic()+120
    while True:
        current = inspect(identifier)
        require(current['State']['Running'] and not current['State']['OOMKilled']
                and current['RestartCount'] == old['RestartCount'], 'restored predecessor unstable')
        if current['State'].get('Health',{}).get('Status') == 'healthy': break
        require(time.monotonic() < deadline, 'restored predecessor health timed out')
        time.sleep(3)
    require(current['Name'] == old['Name'], 'restored predecessor name mismatch')
    validate_predecessor(old,current)
    require(config_mount_hashes(current) == row['spec']['readonly_config_sha256'], 'restored predecessor read-only config drift')
    output = subprocess.run(['docker','logs','--since',current['State']['StartedAt'],identifier],text=True,capture_output=True,timeout=30)
    logs = output.stdout+'\n'+output.stderr
    write_private(state/(row['spec']['name']+'-rollback-health.json'),{'container':current,'stdout':output.stdout,'stderr':output.stderr,'returncode':output.returncode})
    require(output.returncode == 0 and logs.strip() and not re.search(r'ModuleNotFoundError|permission denied|deadlock detected|Traceback',logs,re.I), 'restored predecessor logs blocked')

def rollback(rows, activated, state):
    reports = []
    hard = False
    for row in reversed(rows):
        new, old, name = row['new_id'], row['old'], row['spec']['container']
        report = {'service':name, 'steps':[], 'safe_to_restore':False}
        reports.append(report)
        def attempt(label, operation):
            try:
                value = operation()
                report['steps'].append({'step':label,'ok':True})
                return True, value
            except Exception as exc:
                report['steps'].append({'step':label,'ok':False,'error':str(exc),'traceback':traceback.format_exc()})
                return False, None
        attempt('candidate-disable-restart',lambda:run('docker','update','--restart=no',new))
        ok, current = attempt('candidate-inspect-before-stop',lambda:inspect(new))
        if not ok or current['State']['Running']:
            attempt('candidate-stop',lambda:run('docker','stop','-t','30',new,timeout=60))
        ok, current = attempt('candidate-confirm-stopped',lambda:inspect(new))
        safe = ok and not current['State']['Running'] and current['HostConfig']['RestartPolicy']['Name']=='no'
        report['safe_to_restore'] = safe
        if not safe: hard = True
        attempt('candidate-rename',lambda:run('docker','rename',new,name+'-failed-evidence-'+state.name[-40:][:12]))
        if row in activated:
            # Name restoration must still be tried when candidate cleanup fails.
            def restore_name():
                if inspect(old['Id'])['Name'] != '/'+name:run('docker','rename',old['Id'],name)
            attempt('old-restore-name',restore_name)
            def readonly_safe():
                require(config_mount_hashes(inspect(old['Id'])) == row['spec']['readonly_config_sha256'], 'read-only config drift prevents old writer restart')
            config_safe, _ = attempt('old-readonly-config-safety',readonly_safe)
            if safe and config_safe:
                attempt('old-restore-restart',lambda:run('docker','update','--restart='+restart_policy(old),old['Id']))
                def restore_start():
                    if not inspect(old['Id'])['State']['Running']:run('docker','start',old['Id'])
                attempt('old-start',restore_start)
                ok, _ = attempt('old-verify-health-runtime-logs',lambda:verify_old_restored(row,state))
                if not ok: hard = True
            else:
                hard = True
                # Never enable an old writer's restart policy while its successor may run.
                report['steps'].append({'step':'old-start-and-restart','ok':False,'blocked':'single-writer or reviewed read-only configuration safety cannot be confirmed'})
        if any(not step['ok'] for step in report['steps']): hard = True
    return {'hard_failure':hard, 'services':reports}

def main():
    global EVIDENCE
    source, image_json, number, run_id, attempt = sys.argv[1:]
    images = json.loads(image_json)
    validate_identity(source,images)
    version = _prepare.version_text(source,number,run_id,attempt)
    plan = json.loads((BUNDLE/'deployment/hrs-evidence-close/plan.json').read_text())
    _prepare.validate_plan(plan)
    state = ROOT/'.releases'/('hrs-evidence-close-'+source)
    state.mkdir(mode=0o700,parents=True,exist_ok=False)
    EVIDENCE = state
    write_private(state/'plan.json',plan)
    if (BUNDLE/'release.tar.gz').is_file():
        shutil.copyfile(BUNDLE/'release.tar.gz',state/'release.tar.gz')
        (state/'release.tar.gz').chmod(0o600)
    rows, activated = [], []
    with contextlib.ExitStack() as stack:
        for path in (ROOT/'.deploy_tmp/full-regression-driver.lock',ROOT/'.deploy_tmp/compose_deploy.lock',ROOT/'compose_deploy.lock'):
            path.parent.mkdir(parents=True,exist_ok=True)
            handle=stack.enter_context(path.open('a')); fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
        manifest = ROOT/'database/postgres/permissions.json'
        def audit(label):
            validate_manifest(manifest,plan['permission_manifest_sha256'])
            result=json.loads(run('python3',str(BUNDLE/'scripts/database_permissions.py'),'audit','--env','prod','--manifest',str(manifest)))
            write_private(state/label,result)
            require(result.get('ok') is True and not result.get('issues'), 'permission audit failed')
        targets=set(SERVICES.values())
        protected=protected_snapshot(targets)
        write_private(state/'protected.json',protected)
        audit('permission-before.json')
        try:
            for spec in plan['services']:
                name=spec['container']; image=images[spec['name']]; old=inspect(name)
                reviewed_runtime(old,spec)
                pinned=json.loads(run('docker','image','inspect',spec['base_image']))[0]
                require(old['Image']==pinned['Id'] and spec['base_image'] in pinned.get('RepoDigests',[]) and old['State']['Running'], 'predecessor image drift')
                require(file_hashes(name)==spec['files'], 'predecessor source drift')
                write_private(state/(spec['name']+'-before.json'),old)
                run('docker','pull',image,timeout=300)
                metadata=json.loads(run('docker','image','inspect',image))[0]
                write_private(state/(spec['name']+'-image.json'),metadata)
                validate_image_metadata(metadata,image,source,spec)
                require(run('docker','run','--rm','--network','none','--read-only','--entrypoint','cat',image,'/app/VERSION')==version.strip(),'CI VERSION mismatch')
                expected={p:hashlib.sha256((BUNDLE/p).read_bytes()).hexdigest() for p in FILES}
                output=run('docker','run','--rm','--network','none','--read-only','--entrypoint','sha256sum',image,*['/app/'+p for p in FILES])
                require({p.removeprefix('/app/'):h for h,p in (line.split() for line in output.splitlines())}==expected,'offline source mismatch')
                live=inspect(name)
                validate_predecessor(old,live)
                reviewed_runtime(live,spec)
                body=candidate_body(old,metadata['Id'],source,spec)
                ident=create_container(name+'-evidence-ready-'+source[:12],body)
                row=dict(spec=spec,old=old,new_id=ident,body=body,image=image,metadata=metadata,expected=expected)
                rows.append(row)
                runtime(inspect(ident),body)
            audit('permission-activation.json')
            # Both predecessors are rechecked after both offline candidates are ready.
            for row in rows:
                old=row['old']; live=inspect(row['spec']['container'])
                validate_predecessor(old,live)
                reviewed_runtime(live,row['spec'])
                require(live['State']['Running'] and file_hashes(live['Id'])==row['spec']['files'],'predecessor drift before activation')
            for row in rows:
                old=row['old']; new=row['new_id']; name=row['spec']['container']
                live=inspect(name)
                validate_predecessor(old,live)
                reviewed_runtime(live,row['spec'])
                require(live['State']['Running'] and file_hashes(live['Id'])==row['spec']['files'],'predecessor source drift immediately before stop')
                activated.append(row)
                run('docker','update','--restart=no',old['Id'])
                run('docker','stop','-t','30',old['Id'],timeout=60)
                run('docker','rename',old['Id'],name+'-before-evidence-'+source[:12])
                run('docker','rename',new,name); run('docker','start',new)
                deadline=time.monotonic()+240
                while True:
                    current=inspect(new)
                    require(current['State']['Running'] and not current['State']['OOMKilled'] and current['RestartCount']==0,'candidate exited/restarted/OOM')
                    if current['State'].get('Health',{}).get('Status')=='healthy': break
                    require(time.monotonic()<deadline,'candidate health timed out'); time.sleep(3)
                runtime(current,row['body'])
                require(current['Image']==row['metadata']['Id'],'running image mismatch')
                require(run('docker','exec',new,'cat','/app/VERSION')==version.strip(),'running CI VERSION mismatch')
                require(file_hashes(new)==row['expected'],'running SHA mismatch')
                expected_md5={p:hashlib.md5((BUNDLE/p).read_bytes()).hexdigest() for p in FILES}
                require(file_hashes(new,'md5sum')==expected_md5,'running MD5 mismatch')
                current=wait_business_logs(row,state,current['State']['StartedAt'],deadline)
                row['verified']=current; row['md5']=expected_md5
            require(protected_snapshot(targets)==protected,'protected running set or runtime changed')
            for name in ('trading_system-kline-monitor','trading_system-kline'):
                value=inspect(name)
                require(value['State']['Running'] and value['State'].get('Health',{}).get('Status')=='healthy','Kline service unhealthy')
            audit('permission-after.json')
            for row in rows: healthy(row['new_id'])
            for row in rows:
                run('docker','update','--restart='+restart_policy(row['old']),row['new_id'])
                require(inspect(row['new_id'])['HostConfig']['RestartPolicy']==row['old']['HostConfig']['RestartPolicy'],'restart policy restoration failed')
            write_private(state/'verified.json',{'source':source,'version':version,'run_id':run_id,'attempt':attempt,'services':rows})
            register(rows,state,True)
        except BaseException as exc:
            proof_error=None
            try:
                if (state/'verified.json').exists():
                    os.replace(state/'verified.json',state/'pre-rollback-verification.json')
            except Exception:
                proof_error=traceback.format_exc()
            report=rollback(rows,activated,state)
            if proof_error:
                report.update(hard_failure=True,proof_retirement_error=proof_error)
            report.update(error_type=type(exc).__name__,error=str(exc),traceback=traceback.format_exc())
            write_private(state/'rollback.json',report)
            try: register(rows,state,False)
            except Exception as registry_error:
                write_private(state/'registry-failure.json',{'error_type':type(registry_error).__name__,'error':str(registry_error),'traceback':traceback.format_exc()})
                report['hard_failure']=True
                report['registry_failure']=str(registry_error)
                write_private(state/'rollback.json',report)
            raise RuntimeError(('release hard failure; single-writer safety or complete restoration not confirmed' if report['hard_failure'] else 'release failed; rollback verified')+'; private evidence retained') from None
    print(json.dumps({'source':source,'evidence':str(state)}))

if __name__=='__main__':
    main()
