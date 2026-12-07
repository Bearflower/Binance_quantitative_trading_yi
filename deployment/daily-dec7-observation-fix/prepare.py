"""仅以实际已验收 watermark successor HRS 镜像覆盖三份本任务源码，继承全部风险保护。"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys

BUNDLE = Path(__file__).resolve().parents[2]
SHIM = 'deployment/daily-dec7-observation-fix/legacy_report_entry.py'
FILES = {'scripts/hrs_entry_protocol_host.py', 'ai_tuner/ops/hrs_observation.py', SHIM}
PREDECESSOR = 'cd34e3cb82b752a4acfc8dac76966fc508d0cf6f'
PREDECESSOR_STATE = 'hrs-drawdown-budget-' + PREDECESSOR + '-forward-3'
WATERMARK_SOURCE = 'd12753c21828c5c45aa52f69fbf59639dae6c283'
WATERMARK_FILES = {'ai_tuner/monitor/evidence_jobs.py','ai_tuner/monitor/risk_incidents.py',
                   'scripts/collect_execution_facts.py','scripts/continuous_execution_facts.py'}
HOST_TARGET = '/root/trading_system/.deploy_tmp/diagnostics-f7e3196cc31a79341f06b7f55a6f2e621c1618cd'
FOREIGN_FILES = {'shared/entry_risk_policy.py','strategies/hrs/drawdown_budget.py','strategies/hrs/drawdown_entry_budget.py',
                 'strategies/hrs/equity_service.py','strategies/hrs/risk_budget.py','strategies/hrs/strategy.py'}


def validate_plan(plan):
    def require(value, message):
        if not value:
            raise ValueError(message)
    services = plan['services']
    require(len(services) == 1 and services[0]['name'] == 'hrs', 'exact single HRS scope required')
    spec = services[0]
    require(spec['container'] == 'trading_system-hrs' and set(spec['files']) == FILES, 'exact HRS three-file overlay required')
    require(bool(re.fullmatch('ghcr.io/bearflower/trading-hrs@sha256:[a-f0-9]{64}', spec['base_image'])), 'immutable HRS base required')
    require(spec['files'][SHIM] is None and all(isinstance(v, str) and re.fullmatch('[a-f0-9]{64}', v) for p, v in spec['files'].items() if p != SHIM), 'exact predecessor SHA required')
    baseline = json.loads((BUNDLE/'deployment/daily-dec7-cap-followup/plan.json').read_text())['services'][1]
    expected = {**baseline['guard_files'], 'services/market_cap/assets.json':'4679656b4bdf44682c58fe3b5ae5e7bb64bfe671f0dec29d11440b00be797550',
                'scripts/hrs_entry_protocol_publish.py':'96c78a31f2ea91437eeb3d638dee624a1e38a15dea68c28b73f9ad3f0d048ccc'}
    require(set(plan['foreign_changed_files']) == FOREIGN_FILES and all(re.fullmatch('[a-f0-9]{64}', v) for v in plan['foreign_changed_files'].values()), 'exact reviewed drawdown source scope required')
    expected.update(plan['foreign_changed_files'])
    require(set(plan['watermark_changed_files']) == WATERMARK_FILES and all(re.fullmatch('[a-f0-9]{64}', v) for v in plan['watermark_changed_files'].values()), 'exact reviewed watermark source scope required')
    expected.update(plan['watermark_changed_files'])
    require(spec['guard_files'] == expected and len(expected) == 34, 'exact inherited HRS 34-guard union changed')
    successor = plan['watermark_successor']
    require(successor['source'] == WATERMARK_SOURCE
            and successor['activation_path'] == '.releases/server-inspection/'+WATERMARK_SOURCE+'/activation.json'
            and successor['activation_sha256'] == 'd363b59d1affea4ee195a899ba7f3dea973b01be9a1364e9b85c03f9bae5c79b'
            and successor['release_path'] == '.deploy_tmp/risk-watermark-d12753c2/release.json'
            and successor['release_sha256'] == '4cb28e19ca887a81097e7fa810831de681ac9332ed889cfb7d557b23ceecce94'
            and successor['ci'] == dict(GIT_SHA=WATERMARK_SOURCE,DEPLOY_ID='00000701',BUILD_RUN_ID='47830805133'), 'actual completed watermark successor required')
    require(len(successor['targets']) == 3 and {r['name'] for r in successor['targets']} == {'hrs','ai-tuner','execution-facts'}, 'complete three-target watermark successor required')
    prior = next(r for r in plan['predecessor_services'] if r['name'] == spec['container'])
    current = next(r for r in successor['targets'] if r['name'] == 'hrs')
    require(current['old_id'] == prior['id'] and current['id'] == spec['id'] and current['image'] == spec['base_image']
            and current['started_at'] == spec['started_at'] and current['runtime_fingerprint'] == spec['runtime_fingerprint']
            and current['hashes'] == plan['watermark_changed_files'], 'verified drawdown to watermark HRS chain changed')
    require(spec['readonly_files_sha256'] == baseline['readonly_files_sha256'], 'readonly HRS profile changed')
    require(plan['predecessor_release'] == PREDECESSOR and plan['predecessor_state'] == PREDECESSOR_STATE
            and re.fullmatch('[a-f0-9]{64}', plan['predecessor_receipt_sha256']), 'actual verified drawdown predecessor required')
    require(len(plan['predecessor_consumer_receipts']) == len(plan['predecessor_services']) == 20
            and set(plan['predecessor_consumer_receipts']) == {r['name']+'-verified.json' for r in plan['predecessor_services']}
            and all(re.fullmatch('[a-f0-9]{64}', v) for v in plan['predecessor_consumer_receipts'].values()), 'complete twenty-consumer receipt inventory required')
    pins = plan['active_pin_contract']
    require(pins['drawdown_source'] == PREDECESSOR and pins['active_pin_hashes'].get('hrs-drawdown-budget-active.json') == plan['predecessor_receipt_sha256']
            and all(re.fullmatch('[a-f0-9]{64}', v) for v in pins['active_pin_hashes'].values()), 'active drawdown pin identity changed')
    protocol = plan['protocol']
    from strategies.hrs.entry_protocol_contract import GUARD_FILES
    require(set(protocol['guard_files']) == set(GUARD_FILES) and len(protocol['guard_files']) == 11 and all(expected.get(p) == v for p,v in protocol['guard_files'].items())
            and protocol['account_id'] == 'default' and re.fullmatch('[a-f0-9]{64}', protocol['profile_hash'])
            and re.fullmatch('[a-f0-9]{64}', protocol['baseline_digest']), 'protocol eleven guards must remain separate and unchanged')
    require(plan['risk_state']['allowed'] is False and plan['risk_state']['rolling_latched'] is True, 'inherited drawdown refusal must remain latched')
    host = plan['host_diagnostics']
    require(set(host['files']) == {'scripts/hrs_entry_protocol_host.py'}, 'single diagnostic host file required')
    require(host['current'] == '/root/trading_system/.ops/hrs-entry-protocol/current'
            and host['expected_target'] == HOST_TARGET
            and host['destination_parent'] == '/root/trading_system/.deploy_tmp', 'host path scope changed')
    require(host['observation'] == dict(path='/root/trading_system/ai_tuner/ops/hrs_observation.py',
            sha256=spec['files']['ai_tuner/ops/hrs_observation.py'], mode=420, uid=0, gid=0), 'observation host scope changed')
    legacy = host['legacy_report']
    require(legacy['path'] == '/root/trading_system/.releases/hrs-mode-report/fba781ac7bdceae3834801ce0d92e7ad427ce157/release/hrs-observer/activate.py'
            and legacy['sha256'] == '45c03781608b5adc490304fb9c005ea6eb96905cd01ec2c82ba4ad89ce39387c'
            and legacy['sidecar'] == str(Path(legacy['path']).with_name('activate.legacy-'+legacy['sha256']+'.py'))
            and (legacy['mode'],legacy['uid'],legacy['gid']) == (436,0,0), 'legacy host entry scope changed')

def prepare(root, output, plan, env):
    validate_plan(plan)
    for service in plan['services']:
        folder = output/service['name']
        folder.mkdir(parents=True, exist_ok=True)
        lines = ['FROM ' + service['base_image']]
        for path, sha in {**service['guard_files'], **service['files']}.items():
            if sha is None:
                lines.append('RUN test ! -e /app/' + path + ' && test ! -L /app/' + path)
                continue
            lines.append('RUN test "$(sha256sum /app/' + path + ' | cut -d\' \' -f1)" = ' + sha)
        for path in service['files']:
            target = folder/path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root/path, target)
            lines.append('COPY ' + path + ' /app/' + path)
        deploy_id = f'{(int(env["GITHUB_RUN_NUMBER"])<<8)|int(env["GITHUB_RUN_ATTEMPT"]):08X}'
        (folder/'VERSION').write_text(f'GIT_SHA={env["GITHUB_SHA"]}\nDEPLOY_ID={deploy_id}\nBUILD_RUN_ID={env["GITHUB_RUN_ID"]}\nBUILD_RUN_ATTEMPT={env["GITHUB_RUN_ATTEMPT"]}\n')
        lines += ['COPY VERSION /app/VERSION', 'LABEL org.opencontainers.image.revision=' + env['GITHUB_SHA']]
        (folder/'Dockerfile').write_text('\n'.join(lines)+'\n')
        expected = {p: hashlib.sha256((root/p).read_bytes()).hexdigest() for p in service['files']}
        (folder/'expected.json').write_text(json.dumps(expected))
        (folder/'guards.json').write_text(json.dumps(service['guard_files']))
        (folder/'flatten-receipt.json').write_text(json.dumps(dict(profile='daily-dec7-observation-fix',name='hrs',
            repository='ghcr.io/bearflower/trading-hrs',base=service['base_image'],source=env['GITHUB_SHA'],deploy_id=deploy_id,
            hashes=expected,guards=service['guard_files'],ci_version=dict(line.split('=',1) for line in (folder/'VERSION').read_text().splitlines()))))


if __name__ == '__main__':
    root = Path.cwd()
    sys.path.insert(0, str(BUNDLE))
    prepare(root, root/'.daily-dec7-observation-fix-build', json.loads((root/'deployment/daily-dec7-observation-fix/plan.json').read_text()), os.environ)
