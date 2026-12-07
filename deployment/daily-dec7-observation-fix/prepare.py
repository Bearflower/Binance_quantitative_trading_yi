"""仅以已验收 f7 HRS 镜像覆盖调用侧修复与安全诊断，不重建其他服务。"""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

BUNDLE = Path(__file__).resolve().parents[2]
FILES = {'scripts/hrs_entry_protocol_host.py', 'ai_tuner/ops/hrs_observation.py'}
PREDECESSOR = 'f7e3196cc31a79341f06b7f55a6f2e621c1618cd'


def validate_plan(plan):
    def require(value, message):
        if not value:
            raise ValueError(message)
    services = plan['services']
    require(len(services) == 1 and services[0]['name'] == 'hrs', 'exact single HRS scope required')
    spec = services[0]
    require(spec['container'] == 'trading_system-hrs' and set(spec['files']) == FILES, 'exact HRS two-file overlay required')
    require(bool(re.fullmatch('ghcr.io/bearflower/trading-hrs@sha256:[a-f0-9]{64}', spec['base_image'])), 'immutable HRS base required')
    require(all(isinstance(v, str) and re.fullmatch('[a-f0-9]{64}', v) for v in spec['files'].values()), 'exact predecessor SHA required')
    baseline = json.loads((BUNDLE/'deployment/daily-dec7-cap-followup/plan.json').read_text())['services'][1]
    expected = {**baseline['guard_files'], 'services/market_cap/assets.json':'4679656b4bdf44682c58fe3b5ae5e7bb64bfe671f0dec29d11440b00be797550',
                'scripts/hrs_entry_protocol_publish.py':'96c78a31f2ea91437eeb3d638dee624a1e38a15dea68c28b73f9ad3f0d048ccc'}
    require(spec['guard_files'] == expected and len(expected) == 29, 'preserved HRS guards changed')
    require(spec['readonly_files_sha256'] == baseline['readonly_files_sha256'], 'readonly HRS profile changed')
    require(plan['predecessor_release'] == PREDECESSOR and re.fullmatch('[a-f0-9]{64}', plan['predecessor_receipt_sha256']), 'verified f7 predecessor required')
    host = plan['host_diagnostics']
    require(set(host['files']) == {'scripts/hrs_entry_protocol_host.py'}, 'single diagnostic host file required')
    require(host['current'] == '/root/trading_system/.ops/hrs-entry-protocol/current'
            and host['expected_target'] == '/root/trading_system/.deploy_tmp/diagnostics-' + PREDECESSOR
            and host['destination_parent'] == '/root/trading_system/.deploy_tmp', 'host path scope changed')
    require(host['observation'] == dict(path='/root/trading_system/ai_tuner/ops/hrs_observation.py',
            sha256=spec['files']['ai_tuner/ops/hrs_observation.py'], mode=420, uid=0, gid=0), 'observation host scope changed')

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


if __name__ == '__main__':
    root = Path.cwd()
    prepare(root, root/'.daily-dec7-observation-fix-build', json.loads((root/'deployment/daily-dec7-observation-fix/plan.json').read_text()), os.environ)
