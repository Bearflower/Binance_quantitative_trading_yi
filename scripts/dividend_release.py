"""Pinned financial-file overlay; retains deployed strategy code and runtime policy."""
from __future__ import annotations
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from scripts.deploy_full_regression import build_container_body, inspect, run

ROOT=Path(__file__).resolve().parents[1]
TARGETS={'trading_system-'+s for s in ('btc_eth','btc_eth_aggressive','new_coin','grid','grid-executor','hrs','market-cap','execution-facts','hrs-acceptance')}|{'ai-tuner','ai-tuner-snapshot','ai-tuner-funding-schedule','dashboard-api'}
FILES={'shared/accounting/'+p+'.py' for p in ('account_cutover','economic_ledger','published_report','report_reader','derived_attribution','dashboard_performance','pm_archive_proof')}|{'strategies/hrs/'+p+'.py' for p in ('acceptance_report','equity_evidence','history_tolerance')}|{'scripts/'+p+'.py' for p in ('collect_execution_facts','reconcile_income_attribution','restore_pm_archive')}|{'dashboard/backend/api/routes_docker.py','dashboard/backend/services/exchange_ledger.py','ai_tuner/monitor/classic_account_risk.py','ai_tuner/monitor/sampling_gap_acceptance.py'}
REPOS={'ghcr.io/bearflower/trading-'+s for s in ('btc-eth','btc-eth-aggr','new-coin','grid','hrs','ai-tuner','dashboard-api')}


def require(ok,message):
    if not ok:raise RuntimeError(message)


def result_from_logs(output, required):
    """Select one typed result; normal startup/shutdown logs are not evidence."""
    matches=[]
    for line in output.splitlines():
        try:value=json.loads(line)
        except ValueError:continue
        if isinstance(value,dict) and all(value.get(k)==v for k,v in required.items()):matches.append(value)
    require(len(matches)==1,'missing or ambiguous structured result')
    return matches[0]


def validate_plan(plan):
    services=plan['services'];images=plan['images']
    require(len(services)==len(TARGETS) and {s['container'] for s in services}==TARGETS,'unexpected service scope')
    names={i['name'] for i in images}
    require(len(names)==len(images) and {s['build'] for s in services}==names,'unreferenced or duplicate build')
    for item in images:
        require(bool(re.fullmatch('[a-z][a-z0-9-]+',item['name'])),'invalid build name')
        require(item['repository'] in REPOS,'untrusted image repository')
        require(bool(re.fullmatch(re.escape(item['repository'])+'@sha256:[a-f0-9]{64}',item['base_image'])),'unpinned base')
        require(bool(re.fullmatch('sha256:[a-f0-9]{64}',item['base_image_id'])),'invalid base ID')
        require(item['files'] and set(item['files'])<=FILES,'unreviewed file copy')
        require(all(v is None or re.fullmatch('[a-f0-9]{64}',v) for v in item['files'].values()),'invalid old file hash')
    for item in services:
        require(bool(re.fullmatch('[a-f0-9]{64}',item['base_container_id'])),'invalid predecessor')
        require(item['base_image_id']==next(i['base_image_id'] for i in images if i['name']==item['build']),'base ID mismatch')


def candidate_body(old,image_id,source,files):
    targets=[]
    for bind in old['HostConfig'].get('Binds') or []:
        parts=bind.split(':');require(len(parts) in (2,3),'ambiguous bind')
        targets.append(parts[1])
    targets.extend(m['Target'] for m in old['HostConfig'].get('Mounts') or [])
    for target in targets:
        target=PurePosixPath(target)
        require(all(target!=PurePosixPath('/app/'+p) and target not in PurePosixPath('/app/'+p).parents for p in files),'mount masks updated code')
    body=build_container_body(old,image_id,source)
    # The generic older release helper contains special AI mount removal. This
    # release must preserve every reviewed bind verbatim.
    require(body['HostConfig'].get('Binds')==old['HostConfig'].get('Binds'),'unexpected mount removal')
    return body


def retire_failed_candidate(row,source):
    current=inspect(row['new_id'])
    require(current['Id']==row['new_id'] and current['Image']==row['image_id'],'candidate identity mismatch')
    run('docker','update','--restart=no',row['new_id'])
    if current['State']['Running']:run('docker','stop','-t','30',row['new_id'],timeout=60)
    if current['Name']=='/'+row['name']:
        run('docker','rename',row['new_id'],row['name']+'-failed-dividend-'+source[:8])


def prepare(plan,folder,env):
    validate_plan(plan)
    source=env['GITHUB_SHA'];require(bool(re.fullmatch('[a-f0-9]{40}',source)),'invalid source')
    deploy_id=f'{(int(env["GITHUB_RUN_NUMBER"])<<8)|int(env["GITHUB_RUN_ATTEMPT"]):08X}'
    for item in plan['images']:
        directory=folder/item['name'];directory.mkdir(parents=True,exist_ok=False)
        lines=['FROM '+item['base_image']];expected={}
        for path,previous in item['files'].items():
            target=directory/path;target.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(ROOT/path,target)
            if previous is None:lines.append('RUN test ! -e /app/'+path)
            else:lines.append('RUN test "$(sha256sum /app/'+path+' | cut -d\' \' -f1)" = '+previous)
            lines.append('COPY '+path+' /app/'+path)
            expected[path]=hashlib.sha256(target.read_bytes()).hexdigest()
        (directory/'VERSION').write_text(f'GIT_SHA={source}\nDEPLOY_ID={deploy_id}\nBUILD_RUN_ID={env["GITHUB_RUN_ID"]}\n')
        lines+=['COPY VERSION /app/VERSION','LABEL org.opencontainers.image.revision='+source]
        (directory/'Dockerfile').write_text('\n'.join(lines)+'\n')
        (directory/'expected.json').write_text(json.dumps(expected,sort_keys=True))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('matrix','prepare'))
    args=parser.parse_args()
    plan=json.loads((ROOT/'deployment/dividend-funding/plan.json').read_text());validate_plan(plan)
    if args.action=='matrix':print(json.dumps({'include':[dict(name=i['name'],repository=i['repository']) for i in plan['images']]}))
    else:prepare(plan,ROOT/'.dividend-build',os.environ)

if __name__=='__main__':main()
