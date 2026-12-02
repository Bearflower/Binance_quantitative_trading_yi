"""A historic registry bind must not hide the newly verified image registry."""
import copy
import importlib.util
import json
from pathlib import Path
import pytest

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('cap_release',ROOT/'deployment/market-cap-identities/activate.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)


def predecessor():
    target=next(x for x in json.loads((ROOT/'deployment/market-cap-identities/plan.json').read_text())['services'] if x['name']=='market-cap')
    old={'Name':'/trading_system-market-cap','Config':{'Env':[]},
         'HostConfig':{'Binds':['/root/trading_system/data/market-cap-cache:/data:rw',
           '/root/trading_system/.releases/inspection-market-cap-188476d0c679e94464a7c8d15f9b9de3c3256761/services/market_cap/assets.json:/app/services/market_cap/assets.json:ro']},
         'NetworkSettings':{'Networks':{}}}
    return old,target


def test_remove_only_reviewed_obsolete_registry_bind_and_preserve_cache():
    old,target=predecessor();before=copy.deepcopy(old)
    body=module.candidate_body(old,'sha256:'+'a'*64,'b'*40,target)
    assert body['HostConfig']['Binds']==['/root/trading_system/data/market-cap-cache:/data:rw']
    assert old==before


@pytest.mark.parametrize('change',['writeable','wrong_path','duplicate','parent'])
def test_registry_mount_drift_blocks_release(change):
    old,target=predecessor();binds=old['HostConfig']['Binds']
    if change=='writeable':binds[-1]=binds[-1].removesuffix(':ro')+':rw'
    if change=='wrong_path':binds[-1]=binds[-1].replace('188476d0','unknown0')
    if change=='duplicate':binds.append(binds[-1])
    if change=='parent':binds.append('/unreviewed:/app/services:ro')
    with pytest.raises(RuntimeError):module.candidate_body(old,'sha256:'+'a'*64,'b'*40,target)
