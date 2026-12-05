"""Scoped activation with existing locks, five layers, retention and rollback."""
import copy
from datetime import datetime
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))


def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


_prepare=load('hrs_protocol_prepare',Path(__file__).with_name('prepare.py'))
_trial=load('hrs_protocol_safe_queue',ROOT/'deployment/trial-activity/activate.py')
activate_when_available=_trial.activate_when_available


def record_protected_check(driver, before, live, state, *, verify=None):
    """Keep the failing service/probes before the unchanged rollback gate raises."""
    row=dict(name=live['Name'].lstrip('/'),before=before,after=driver.protected_state(live),
        probes=[dict(start=p.get('Start'),end=p.get('End'),exit_code=p.get('ExitCode'),
                     output_sha256=hashlib.sha256(p.get('Output','').encode()).hexdigest())
                for p in live['State'].get('Health',{}).get('Log',[])])
    path=state/'protected-health-observations.jsonl'
    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_APPEND,0o600)
    with os.fdopen(fd,'a') as handle:
        handle.write(json.dumps(row,sort_keys=True)+'\n');handle.flush();os.fsync(handle.fileno())
    return (verify or driver.verify_protected)(before,live)


def candidate_body(old,image_id,source,spec):
    """Clone without generic driver's historical AI source-mount removals."""
    from scripts.deploy_full_regression import network_config
    require=_prepare.require
    require(re.fullmatch('sha256:[a-f0-9]{64}',image_id) and re.fullmatch('[a-f0-9]{40}',source),'invalid candidate identity')
    require(old['Name']=='/'+spec['container'],'unreviewed predecessor name')
    body=copy.deepcopy(old['Config']);body.pop('Hostname',None);body.pop('MacAddress',None)
    entries=body.get('Env') or []
    require(all('=' in e for e in entries) and len({e.split('=',1)[0] for e in entries})==len(entries),'ambiguous environment')
    env=dict(e.split('=',1) for e in entries)
    if spec['name']=='hrs':
        require(env.get(_prepare.SLOT_KEY,spec['runtime_env'][_prepare.SLOT_KEY])==spec['runtime_env'][_prepare.SLOT_KEY],'predecessor slot identity changed')
    env.update(spec['runtime_env'])
    if spec['name']=='hrs':env.update(HRS_IMAGE_REVISION=source,HRS_RELEASE_SHA=source)
    body['Env']=[k+'='+v for k,v in env.items()]
    labels=dict(body.get('Labels') or {});labels.update({
        'org.opencontainers.image.revision':source,'codex.hrs_entry_protocol.source':source,
        'codex.hrs_entry_protocol.service':spec['name'],
        'codex.hrs_entry_protocol.base_image':spec['base_image']})
    body['Labels']=labels
    host=copy.deepcopy(old['HostConfig'])
    if host.get('OomKillDisable') is None and 'OomKillDisable' in host:host['OomKillDisable']=False
    host['RestartPolicy']={'Name':'no','MaximumRetryCount':0}
    targets=[]
    for bind in host.get('Binds') or []:
        parts=bind.split(':');require(len(parts) in (2,3),'ambiguous bind mount');targets.append(parts[1])
    targets += [m.get('Target','') for m in host.get('Mounts') or []]
    require(not any(t and ('/app/'+p==t or ('/app/'+p).startswith(t.rstrip('/')+'/')) for t in targets for p in (*spec['files'],'VERSION')),'release source hidden by mount')
    body.update(Image=image_id,HostConfig=host,NetworkingConfig={'EndpointsConfig':network_config(old)})
    return body


def observer_report_ready(report, started_at):
    try:
        generated=datetime.fromisoformat(report['generated_at'].replace('Z','+00:00'))
        started=datetime.fromisoformat(started_at.replace('Z','+00:00'))
        return (generated.tzinfo is not None and generated >= started
            and report.get('database_snapshot_coherent') is True
            and report.get('status') in ('PENDING','OBSERVATION_READY')
            and not any(report.get(k) for k in ('source_error_type','source_error_code','source_error_phase')))
    except (ValueError,KeyError,TypeError,AttributeError):
        return False


def verify_business(driver,row,state):
    current=driver.inspect(row['new_id'])
    if row['spec']['name']=='hrs-acceptance':
        # Its healthcheck can initially read the preceding instance's shared
        # report. Require an actual report produced by the new process too.
        deadline=time.monotonic()+600
        program='import json; r=json.load(open("/app/logs/hrs-acceptance.json")); print(json.dumps({k:r.get(k) for k in ("generated_at","database_snapshot_coherent","status","source_error_type","source_error_code","source_error_phase")}))'
        while True:
            report=json.loads(driver.run('docker','exec',row['new_id'],'python','-B','-c',program))
            if observer_report_ready(report,current['State']['StartedAt']):
                driver.write_private(state/'acceptance-business-report.json',report)
                break
            driver.require(time.monotonic()<deadline,'new acceptance source did not produce a coherent report')
            time.sleep(3)
    output=subprocess.run(['docker','logs','--since',current['State']['StartedAt'],row['new_id']],text=True,capture_output=True,timeout=30,check=True)
    logs=output.stdout+'\n'+output.stderr
    driver.require(logs.strip() and not re.search(r'ModuleNotFoundError|Traceback|permission denied|deadlock detected',logs,re.I),'new business logs blocked or absent')
    for name in ('trading_system-kline','trading_system-kline-monitor'):
        item=driver.inspect(name)
        driver.require(item['State']['Running'] and item['State'].get('Health',{}).get('Status')=='healthy','Kline service unhealthy')


def validate_candidate_metadata(metadata,spec,source):
    labels=metadata['Config'].get('Labels') or {}
    _prepare.require(metadata.get('Created')
        and labels.get('org.opencontainers.image.revision')==source
        and labels.get('codex.hrs_entry_protocol.service')==spec['name']
        and labels.get('codex.hrs_entry_protocol.base_image')==spec['base_image'],
        'candidate image metadata mismatch')


def configure_driver():
    driver=load('hrs_protocol_activation_driver',ROOT/'deployment/ai-tuner-risk-alerts/activate.py')
    plan=json.loads((ROOT/'deployment/hrs-entry-protocol/plan.json').read_text())
    original=driver.verify_predecessor
    original_protected=driver.verify_protected
    def predecessor(old,spec):
        driver.require(old['Id']==spec['container_id'],'reviewed predecessor container changed')
        original(old,spec)
        if spec['name']=='hrs':
            driver.require(driver.sources(old['Id'],plan['untouched_guard_files'])==plan['untouched_guard_files'],
                           'untouched guard source drift')
    driver.PLAN_RELATIVE='deployment/hrs-entry-protocol/plan.json';driver.STATE_PREFIX='hrs-entry-protocol-'
    driver.verify_protected=lambda before,live:record_protected_check(driver,before,live,
        driver.ROOT/'.releases'/(driver.STATE_PREFIX+sys.argv[1]),verify=original_protected)
    driver.verify_predecessor=predecessor
    # The following hook supplies the complete scoped clone, bypassing the
    # generic driver's historical directory-mount removal behavior.
    driver.build_container_body=lambda old,image,source: {}
    def candidate(unused,old,spec,metadata,source):
        validate_candidate_metadata(metadata,spec,source)
        return candidate_body(old,metadata['Id'],source,spec)
    driver.prepare_candidate=candidate
    driver.source_path=lambda spec,path:ROOT/path
    driver.verify_business=lambda row,state:verify_business(driver,row,state)
    return driver


def main():
    source, ai_image, hrs_image, run_number, run_id, attempt, acceptance_image = sys.argv[1:]
    _prepare.validate(json.loads((ROOT/'deployment/hrs-entry-protocol/plan.json').read_text()))
    driver=configure_driver()
    state=driver.ROOT/'.releases'/(driver.STATE_PREFIX+source)
    original_argv=sys.argv
    try:
        sys.argv=[original_argv[0],source,ai_image,hrs_image,run_number,run_id,attempt]
        activate_when_available(lambda: driver.main(images={
            'hrs':hrs_image,'ai-tuner':ai_image,'hrs-acceptance':acceptance_image}),state,timeout=1200)
    finally:
        sys.argv=original_argv


if __name__=='__main__':main()
