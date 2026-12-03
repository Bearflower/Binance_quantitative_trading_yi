"""Narrow reviewed profit release using the already tested two-service driver."""
from __future__ import annotations
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT))
spec=importlib.util.spec_from_file_location('profit_release_base',ROOT/'deployment/ai-tuner-risk-alerts/activate.py')
base=importlib.util.module_from_spec(spec);spec.loader.exec_module(base)
from scripts.deploy_full_regression import runtime_fingerprint
PLAN=json.loads((ROOT/'deployment/profit-reconstruction/plan.json').read_text())


def prepare_candidate(body,old,spec,metadata,source):
    base.require(old['Id']==spec['id'] and runtime_fingerprint(old)==spec['runtime_fingerprint'], 'reviewed predecessor runtime drift')
    for path,sha in spec['readonly_files_sha256'].items():
        p=Path(path)
        base.require(p.is_file() and not p.is_symlink() and hashlib.sha256(p.read_bytes()).hexdigest()==sha,
                     'reviewed readonly config drift')
    if spec['name']!='ai-tuner':return body
    module_spec=importlib.util.spec_from_file_location('profit_receipt_validator',ROOT/'ai_tuner/allocation/profit_reconstruction.py')
    validator=importlib.util.module_from_spec(module_spec);module_spec.loader.exec_module(validator)
    load_receipt=validator.load_receipt
    folder=Path(PLAN['receipt_source']);receipt=folder/'receipt.json'
    base.require(folder.is_absolute() and folder.is_dir() and not any(x.is_symlink() for x in (folder,*folder.parents)), 'receipt directory invalid')
    env=dict(v.split('=',1) for v in body['Env'])
    load_receipt(receipt,PLAN['receipt_sha256'],env.get('TRADE_ACCOUNT_ID','default'),
                 '84233b39ff2a954c317969484a2aade2920deeab4567c82ca21c751f4601d0d3',int(env['BINANCE_CLASSIC_CUTOVER_MS']))
    target='/app/profit_reconstruction'
    base.require(not any(b.split(':')[1]==target for b in body['HostConfig'].get('Binds') or []), 'receipt mount already exists')
    base.require(not any(m.get('Target')==target for m in body['HostConfig'].get('Mounts') or []), 'structured receipt mount conflict')
    body=copy.deepcopy(body)
    body['HostConfig'].setdefault('Binds',[]).append(str(folder)+':'+target+':ro')
    env.update(PROFIT_RECONSTRUCTION_RECEIPT=target+'/receipt.json',PROFIT_RECONSTRUCTION_SHA256=PLAN['receipt_sha256'])
    body['Env']=[k+'='+v for k,v in env.items()]
    return body


def verify_business(row,state):
    if row['spec']['name']!='ai-tuner':return
    program=(ROOT/'deployment/profit-reconstruction/verify_business.py').read_text()
    # Actual deployed code and configured credentials, GET-only exchange client.
    # Writes only the existing profit state namespace and internal digest outbox.
    raw=base.run('docker','exec','-i',row['new_id'],'python','-B','-',input_text=program,timeout=90)
    result=json.loads(next(l[len('PROFIT_PROOF='):] for l in raw.splitlines() if l.startswith('PROFIT_PROOF=')))
    base.require(result['result'].get('method')=='reviewed_pm_asset_reconstruction_v1'
        and result['result'].get('receipt_sha256')==PLAN['receipt_sha256']
        and result['result'].get('action')=='skip'
        and result['result'].get('reason')=='not_new_high'
        and result['original_peak_before']==result['original_peak_after']=='666.77223791'
        and result['native_anchor_count_before']==result['native_anchor_count_after']==0,
        'fresh deployed profit calculation or historical preservation failed')
    base.write_private(state/'profit-business.json',result)


if __name__=='__main__':
    base.PLAN_RELATIVE='deployment/profit-reconstruction/plan.json'
    base.STATE_PREFIX='profit-reconstruction-'
    base.prepare_candidate=prepare_candidate
    base.verify_business=verify_business
    base.main()
