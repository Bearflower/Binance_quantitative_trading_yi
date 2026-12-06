"""Overlay only reviewed sources onto three exact production image digests."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import uuid

COMMON = ('ai_tuner/allocation/activity_evidence.py','ai_tuner/allocation/entry_protocol.py')
AI_CONSUMER = ('strategies/hrs/entry_protocol_contract.py',)
HRS = tuple('strategies/hrs/'+name+'.py' for name in
            ('api_client','executor','strategy','main','entry_capture','entry_protocol_runtime'))
HRS_BACKGROUND = ('strategies/hrs/historical_read_budget.py','strategies/hrs/equity_service.py')
ACCEPTANCE = ('strategies/hrs/acceptance_report.py',)
EQUITY_REPLAY = tuple('strategies/hrs/'+name+'.py' for name in ('equity_evidence','equity_history_gap','accepted_live_gap'))
FILES = {'hrs': set(COMMON+HRS+HRS_BACKGROUND+ACCEPTANCE+EQUITY_REPLAY), 'ai-tuner': set(COMMON+AI_CONSUMER),
         'hrs-acceptance': set(ACCEPTANCE)}
SERVICES = {'hrs':'trading_system-hrs','ai-tuner':'ai-tuner','hrs-acceptance':'trading_system-hrs-acceptance'}
SLOT_KEY = 'HRS_ENTRY_PROTOCOL_SLOT'
UNTOUCHED = {'shared/binance_api.py','shared/order_submission_authorization.py',
             'shared/entry_risk_policy.py','strategies/hrs/decision_capture.py',
             'strategies/hrs/entry_protocol_contract.py'}


def require(value, message):
    if not value:raise RuntimeError(message)


def validate(plan):
    guards=plan.get('untouched_guard_files')
    require(isinstance(guards,dict) and set(guards)==UNTOUCHED
            and all(isinstance(h,str) and re.fullmatch('[a-f0-9]{64}',h) for h in guards.values()),
            'invalid untouched guard manifest')
    require(re.fullmatch('[a-f0-9]{64}',plan.get('permission_manifest_sha256','')), 'invalid permission manifest pin')
    require(len(plan['services'])==3 and {s['name'] for s in plan['services']}==set(SERVICES),'exact three-service scope required')
    for spec in plan['services']:
        name=spec['name']
        require(spec['container']==SERVICES[name] and re.fullmatch('[a-f0-9]{64}',spec['container_id']),'invalid predecessor identity')
        base_name = '(?:hrs|hrs-acceptance)' if name == 'hrs-acceptance' else name
        require(re.fullmatch('ghcr.io/bearflower/trading-'+base_name+'@sha256:[a-f0-9]{64}',spec['base_image']),'immutable base required')
        require(set(spec['files'])==FILES[name],'unreviewed source scope')
        require(all(h is None or isinstance(h,str) and re.fullmatch('[a-f0-9]{64}',h) for h in spec['files'].values()),'invalid predecessor source pin')
        require(not spec.get('source_removals'),'mount removal prohibited')
        env=spec['runtime_env']
        require(set(env)==({SLOT_KEY} if name=='hrs' else set()),'unreviewed runtime environment')
        if name=='hrs':
            try:valid=str(uuid.UUID(env[SLOT_KEY]))==env[SLOT_KEY]
            except (ValueError,TypeError,AttributeError):valid=False
            require(valid,'invalid stable slot UUID')


def prepare(root, output, plan, env):
    validate(plan)
    source=env['GITHUB_SHA']
    require(re.fullmatch('[a-f0-9]{40}',source),'invalid source SHA')
    number,run,attempt=(str(env[k]) for k in ('GITHUB_RUN_NUMBER','GITHUB_RUN_ID','GITHUB_RUN_ATTEMPT'))
    require(all(v.isdecimal() for v in (number,run,attempt)) and 0<int(attempt)<256,'invalid CI identity')
    version=f'GIT_SHA={source}\nDEPLOY_ID={(int(number)<<8)|int(attempt):08X}\nBUILD_RUN_ID={run}\nBUILD_RUN_ATTEMPT={attempt}\n'
    for spec in plan['services']:
        folder=output/spec['name'];folder.mkdir(parents=True,exist_ok=False)
        lines=['FROM '+spec['base_image']];hashes={}
        if spec['name']=='hrs':
            for path,digest in sorted(plan['untouched_guard_files'].items()):
                lines.append('RUN test "$(sha256sum /app/'+path+' | cut -d\' \' -f1)" = '+digest)
        for path,before in spec['files'].items():
            target=folder/path;target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(root/path,target)
            lines.append('RUN test ! -e /app/'+path if before is None else
                         'RUN test "$(sha256sum /app/'+path+' | cut -d\' \' -f1)" = '+before)
            lines.append('COPY '+path+' /app/'+path)
            hashes[path]=hashlib.sha256(target.read_bytes()).hexdigest()
        (folder/'VERSION').write_text(version)
        lines+=['COPY VERSION /app/VERSION','LABEL org.opencontainers.image.revision='+source,
                'LABEL codex.hrs_entry_protocol.service='+spec['name'],
                'LABEL codex.hrs_entry_protocol.base_image='+spec['base_image']]
        (folder/'Dockerfile').write_text('\n'.join(lines)+'\n')
        (folder/'expected.json').write_text(json.dumps(hashes,sort_keys=True))
        if spec['name']=='hrs':
            guard=dict(plan['untouched_guard_files'])
            guard.update({p:hashes[p] for p in HRS})
            (folder/'guard-files.json').write_text(json.dumps(guard,sort_keys=True))


if __name__=='__main__':
    root=Path.cwd()
    prepare(root,root/'.hrs-entry-protocol-build',json.loads((root/'deployment/hrs-entry-protocol/plan.json').read_text()),os.environ)
