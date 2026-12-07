"""Overlay only the market-cap registry on the two verified December 7 images."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

BUNDLE = Path(__file__).resolve().parents[2]
ASSETS = 'services/market_cap/assets.json'
REQUIRED = {'MEMEUSDT', 'POWERUSDT', 'CKBUSDT', 'AVAAIUSDT', '1000XECUSDT', 'ESPORTSUSDT'}
PREDECESSOR = '2edb8cc975be2a11a56ed8995afe28d94b232e17'


def validate_plan(plan):
    def require(value, message):
        if not value:
            raise ValueError(message)
    services = plan['services']
    require([s['name'] for s in services] == ['market-cap', 'hrs'], 'exact ordered two-service scope required')
    require(not plan.get('host_files'), 'host changes outside followup scope')
    require(plan.get('predecessor_release') == PREDECESSOR, 'wrong predecessor release')
    require(bool(re.fullmatch('[a-f0-9]{64}', plan['predecessor_receipt_sha256'])), 'invalid predecessor receipt digest')
    for service in services:
        name = service['name']
        require(service['container'] == 'trading_system-' + name, 'wrong predecessor container')
        require(set(service['files']) == {ASSETS}, 'registry-only overlay required')
        require(bool(re.fullmatch('ghcr.io/bearflower/trading-' + name + '@sha256:[a-f0-9]{64}', service['base_image'])), 'immutable predecessor image required')
    probe = plan['market_cap_probe']
    baseline = json.loads((BUNDLE/'deployment/daily-dec7/plan.json').read_text())
    previous_symbols = baseline['market_cap_probe']['symbols']
    natural = plan['natural_batch_evidence']['requested_symbols']
    require(bool(re.fullmatch('[a-f0-9]{64}', plan['natural_batch_evidence']['sha256'])), 'invalid natural evidence digest')
    require(set(probe['symbols']) == set(previous_symbols) | set(natural) and len(probe['symbols']) == len(set(probe['symbols'])), 'complete candidate union required')
    require(set(probe['required']) == REQUIRED and REQUIRED <= set(probe['symbols']), 'all six required identities must remain')
    require(probe['minimum'] == .95 and probe['max_age_seconds'] == 3600, 'quote quality contract changed')
    previous_hrs = next(s for s in baseline['services'] if s['name'] == 'hrs')
    hrs = services[1]
    protected = set(previous_hrs['guard_files']) | {'strategies/grid/realtime/main.py', 'ai_tuner/ops/grid_shadow_check.py'}
    require(set(hrs['guard_files']) == protected, 'HRS preservation scope changed')
    require(all(hrs['guard_files'][p] == sha for p, sha in previous_hrs['guard_files'].items()), 'HRS prior guard changed')
    require(hrs['readonly_files_sha256'] == previous_hrs['readonly_files_sha256'], 'readonly HRS configuration changed')


def prepare(root, output, plan, env):
    validate_plan(plan)
    for service in plan['services']:
        folder = output/service['name']
        folder.mkdir(parents=True, exist_ok=True)
        lines = ['FROM ' + service['base_image']]
        for path, sha in {**service['guard_files'], **service['files']}.items():
            lines.append('RUN test "$(sha256sum /app/' + path + ' | cut -d\' \' -f1)" = ' + sha)
        target = folder/ASSETS
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root/ASSETS, target)
        lines.append('COPY ' + ASSETS + ' /app/' + ASSETS)
        deploy_id = f'{(int(env["GITHUB_RUN_NUMBER"])<<8)|int(env["GITHUB_RUN_ATTEMPT"]):08X}'
        (folder/'VERSION').write_text(f'GIT_SHA={env["GITHUB_SHA"]}\nDEPLOY_ID={deploy_id}\nBUILD_RUN_ID={env["GITHUB_RUN_ID"]}\nBUILD_RUN_ATTEMPT={env["GITHUB_RUN_ATTEMPT"]}\n')
        lines += ['COPY VERSION /app/VERSION', 'LABEL org.opencontainers.image.revision=' + env['GITHUB_SHA']]
        (folder/'Dockerfile').write_text('\n'.join(lines)+'\n')
        expected = {ASSETS: hashlib.sha256((root/ASSETS).read_bytes()).hexdigest()}
        (folder/'expected.json').write_text(json.dumps(expected))
        (folder/'guards.json').write_text(json.dumps(service['guard_files']))


if __name__ == '__main__':
    root = Path.cwd()
    prepare(root, root/'.daily-dec7-cap-followup-build', json.loads((root/'deployment/daily-dec7-cap-followup/plan.json').read_text()), os.environ)
