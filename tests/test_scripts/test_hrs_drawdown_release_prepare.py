"""回撤预算发布上下文必须完整且只使用已审阅的前驱。"""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
SERVICES = {'btc-eth': 'trading_system-btc_eth', 'btc-eth-aggr': 'trading_system-btc_eth_aggressive',
            'new-coin': 'trading_system-new_coin', 'grid': 'trading_system-grid',
            'hrs': 'trading_system-hrs', 'ai-tuner': 'ai-tuner',
            'data-backend': 'data-backend', 'dashboard-api': 'dashboard-api'}
GUARDS = tuple('strategies/hrs/'+n+'.py' for n in ('entry_capture','api_client','executor','strategy','main','decision_capture','entry_protocol_runtime','entry_protocol_contract')) + tuple('shared/'+n+'.py' for n in ('binance_api','order_submission_authorization','entry_risk_policy'))


def load():
    path = ROOT/'deployment/hrs-drawdown-budget/prepare.py'
    assert path.is_file(), 'release preparation implementation missing'
    spec = importlib.util.spec_from_file_location('drawdown_prepare', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


@pytest.fixture
def case(tmp_path):
    root = tmp_path/'repo'; root.mkdir()
    for path in (*GUARDS, 'strategies/hrs/risk_budget.py', 'database/postgres/permissions.json'):
        target=root/path; target.parent.mkdir(parents=True, exist_ok=True); target.write_text('old\n')
    git(root,'init','-q'); git(root,'add','.')
    git(root,'-c','user.name=Test','-c','user.email=test@example.com','commit','-qm','base')
    base=git(root,'rev-parse','HEAD')
    changed = ['shared/entry_risk_policy.py','strategies/hrs/strategy.py','strategies/hrs/risk_budget.py','strategies/hrs/drawdown_budget.py']
    for path in changed: (root/path).write_text('new\n')
    git(root,'add','.'); git(root,'-c','user.name=Test','-c','user.email=test@example.com','commit','-qm','fix')
    sha=git(root,'rev-parse','HEAD'); old=hashlib.sha256(b'old\n').hexdigest(); new=hashlib.sha256(b'new\n').hexdigest()
    p={'schema_version':1,'source_base_sha':base,'permission_manifest_sha256':old,
       'changed_files':dict.fromkeys(changed,new),'guard_files':dict.fromkeys(GUARDS,old),'services':[]}
    for name,container in SERVICES.items():
        included=changed if name not in ('grid','data-backend') else changed[:1]
        p['services'].append(dict(name=name,containers=[dict(service=name,container=container,container_id='a'*64,image_id='sha256:'+'b'*64)],
            base_image='ghcr.io/bearflower/trading-'+name+'@sha256:'+'c'*64,
            files={x:None if x.endswith('/drawdown_budget.py') else old for x in included}))
        p['services'][-1]['containers'][0]['files']=dict(p['services'][-1]['files'])
    env=dict(GITHUB_SHA=sha,GITHUB_RUN_NUMBER='3',GITHUB_RUN_ID='42',GITHUB_RUN_ATTEMPT='1',EXPECTED_SHA=sha)
    return root,p,env


def test_prepare_overlays_all_copy_boundary_sources_with_exact_receipts(case,tmp_path):
    mod=load(); root,p,env=case; out=tmp_path/'build'
    manifest=mod.prepare(root,out,p,env)
    assert set(manifest['services'])==set(SERVICES)
    assert manifest['source_sha']==env['GITHUB_SHA']
    for service in p['services']:
        folder=out/service['name']; docker=(folder/'Dockerfile').read_text()
        assert docker.startswith('FROM '+service['base_image']+'\n')
        assert set(json.loads((folder/'expected.json').read_text()))==set(service['files'])
        assert 'DEPLOY_ID=00000301' in (folder/'VERSION').read_text()
        for path in service['files']: assert f'COPY {path} /app/{path}' in docker
    guards=json.loads((out/'hrs/guard-files.json').read_text())
    assert set(guards)==set(GUARDS) and len(guards)==11
    assert guards['strategies/hrs/strategy.py']==p['changed_files']['strategies/hrs/strategy.py']
    assert json.loads((out/'manifest.json').read_text())==manifest


@pytest.mark.parametrize('bad',['service','base','identity','scope','hash','guard','permission','sha','source','deletion','traversal','consumer_scope','duplicate','attempt'])
def test_prepare_fails_closed_before_writing_contexts(case,tmp_path,bad):
    mod=load(); root,p,env=case; out=tmp_path/'build'
    if bad=='service':p['services'].pop()
    if bad=='base':p['services'][0]['base_image']='latest'
    if bad=='identity':p['services'][0]['containers'][0]['image_id']='latest'
    if bad=='scope':p['services'][0]['files'].pop('strategies/hrs/risk_budget.py')
    if bad=='hash':p['changed_files']['strategies/hrs/strategy.py']='d'*64
    if bad=='guard':p['guard_files'].pop('shared/binance_api.py')
    if bad=='permission':p['permission_manifest_sha256']='d'*64
    if bad=='sha':env['EXPECTED_SHA']='a'*40
    if bad=='source':(root/'strategies/hrs/unreviewed.py').write_text('extra')
    if bad=='deletion':(root/'strategies/hrs/risk_budget.py').unlink()
    if bad=='consumer_scope':p['services'][0]['containers'][0]['files']={}
    if bad=='duplicate':p['services'][1]['containers'][0]['container']=p['services'][0]['containers'][0]['container']
    if bad=='attempt':env['GITHUB_RUN_ATTEMPT']='256'
    if bad=='traversal':p['changed_files']['strategies/hrs/../../secret.py']='d'*64
    with pytest.raises(RuntimeError): mod.prepare(root,out,p,env)
    assert not out.exists()


def test_workflow_only_builds_verified_candidates():
    path=ROOT/'.github/workflows/hrs-drawdown-budget-release.yml'
    assert path.is_file(), 'release workflow missing'
    text=path.read_text()
    assert 'git merge-base --is-ancestor "$EXPECTED_SHA" origin/main' in text
    assert 'test "$GITHUB_SHA" = "$EXPECTED_SHA"' in text
    assert 'steps.image.outputs.digest' in text
    assert 'manifest.json' in text
    assert 'activate:' not in text and 'ssh ' not in text and 'SERVER_SSH_KEY' not in text


def test_data_backend_source_is_installed_at_original_copy_destination(case,tmp_path):
    mod=load(); root,p,env=case
    path='services/data_backend/src/example.py'
    target=root/path;target.parent.mkdir(parents=True);target.write_text('new\n')
    digest=hashlib.sha256(target.read_bytes()).hexdigest()
    p['changed_files'][path]=digest
    for service in p['services']:
        if service['name'] in ('hrs','dashboard-api','data-backend'):
            service['files'][path]=None
            service['containers'][0]['files'][path]=None
    out=tmp_path/'build';mod.prepare(root,out,p,env)
    docker=(out/'data-backend/Dockerfile').read_text()
    assert 'COPY '+path+' /app/src/example.py' in docker
    assert json.loads((out/'data-backend/expected.json').read_text())['src/example.py']==digest


def test_distinct_consumer_bases_build_distinct_family_variants(case,tmp_path):
    mod=load();root,p,env=case
    extra=copy.deepcopy(next(s for s in p['services'] if s['name']=='hrs'))
    extra['variant']='hrs-observer';extra['base_image']='ghcr.io/bearflower/trading-hrs@sha256:'+'e'*64
    extra['containers'][0].update(container='trading_system-hrs-acceptance',service='hrs-acceptance-reporter',container_id='d'*64,image_id='sha256:'+'f'*64)
    p['services'].append(extra)
    manifest=mod.prepare(root,tmp_path/'build',p,env)
    assert manifest['services']['hrs-observer']['family']=='hrs'
    assert (tmp_path/'build/hrs-observer/Dockerfile').read_text().startswith('FROM '+extra['base_image'])


def test_variant_cannot_group_different_predecessor_image_ids(case,tmp_path):
    mod=load();root,p,env=case
    spec=p['services'][0];c=copy.deepcopy(spec['containers'][0]);c.update(container='trading_system-mtcps-xau-shadow',image_id='sha256:'+'f'*64)
    spec['containers'].append(c)
    with pytest.raises(RuntimeError):mod.prepare(root,tmp_path/'build',p,env)


@pytest.mark.parametrize('family,repo,container',[('grid','grid-realtime','trading_system-grid-realtime'),('hrs','hrs-acceptance','trading_system-hrs-acceptance'),('hrs','execution-facts','trading_system-execution-facts'),('hrs','market-cap','trading_system-market-cap')])
def test_actual_readonly_sidecar_base_aliases_preserve_missing_protocol_sources(case,tmp_path,family,repo,container):
    mod=load();root,p,env=case
    extra=copy.deepcopy(next(s for s in p['services'] if s['name']==family))
    extra['variant']=repo+'-sidecar';extra['base_image']='ghcr.io/bearflower/trading-'+repo+'@sha256:'+'f'*64
    extra['containers'][0].update(container=container,container_id='e'*64,image_id='sha256:'+'d'*64)
    p['services'].append(extra)
    mod.prepare(root,tmp_path/'build',p,env)
    folder=tmp_path/'build'/extra['variant']
    assert not (folder/'guard-files.json').exists()
    if family=='hrs':
        assert 'entry_protocol_runtime.py' not in (folder/'Dockerfile').read_text()
        assert 'entry_protocol_contract.py' not in (folder/'Dockerfile').read_text()
