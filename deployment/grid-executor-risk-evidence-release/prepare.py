"""为网格执行器风险证据发布准备最小文件覆盖构建，并在构建前校验发布范围。"""
import hashlib
import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
PLAN = ROOT / 'deployment/grid-executor-risk-evidence-release/plan.json'
BUILD = ROOT / '.grid-executor-risk-evidence-build'
FILES = {
    'strategies/grid/execution/engine.py',
    'strategies/grid/execution/main.py',
    'strategies/grid/execution/risk_evidence.py',
}
BASE = 'ghcr.io/bearflower/trading-grid@sha256:f6ff1497ba48028dfbce83cca70678ad9590a1e5aad0600f9bd49650e8779ad2'


# 原评审提交 1a7ee32d 的目标文件。后续分支不能套用此历史发布计划。
REVIEWED = {
    'strategies/grid/execution/engine.py': '8965b08c5b5de1c2543eabd746410861255b2877c06ab9104cbc6ba54032b5b4',
    'strategies/grid/execution/main.py': '181d9456aff615b7533b440772978a9df9d5332518e0b4bc3b237540f9cbcdb7',
    'strategies/grid/execution/risk_evidence.py': '81e4f7082f6e8a70f55880ae8eb6e9041d185a86f211db86a486ba946da8f720',
}


def validate_plan(plan):
    if plan['permission_manifest_sha256'] != hashlib.sha256(
            (ROOT / 'database/postgres/permissions.json').read_bytes()).hexdigest():
        raise ValueError('permission manifest changed')
    services = plan['services']
    if len(services) != 1:
        raise ValueError('exact single grid-executor scope required')
    spec = services[0]
    if (spec['name'], spec['container'], spec['base_image']) != (
            'grid', 'trading_system-grid-executor', BASE):
        raise ValueError('exact grid-executor base image required')
    if set(spec['files']) != FILES:
        raise ValueError('exact three reviewed source files required')
    if not all(v is None or re.fullmatch('[a-f0-9]{64}', v) for v in spec['files'].values()):
        raise ValueError('predecessor hashes must be sha256 or absent')


def prepare(root, output, plan, env):
    validate_plan(plan)
    contents = {name: (root / name).read_bytes() for name in FILES}
    if {key: hashlib.sha256(data).hexdigest() for key, data in contents.items()} != REVIEWED:
        raise ValueError('historical grid-executor source drift')
    for service in plan['services']:
        folder = output / service['name']
        folder.mkdir(parents=True, exist_ok=True)
        lines = ['FROM ' + service['base_image']]
        hashes = {}
        for name, previous in service['files'].items():
            destination = folder / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(contents[name])
            # 缺失文件必须确认真缺失；已存在文件必须与只读核对得到的旧哈希一致。
            if previous is None:
                lines.append('RUN test ! -e /app/' + name)
            else:
                lines.append('RUN test "$(sha256sum /app/' + name + ' | cut -d\' \' -f1)" = ' + previous)
            lines.append('COPY ' + name + ' /app/' + name)
            hashes[name] = hashlib.sha256(destination.read_bytes()).hexdigest()
        deploy_id = f'{(int(env["GITHUB_RUN_NUMBER"]) << 8) | int(env["GITHUB_RUN_ATTEMPT"]):08X}'
        (folder / 'VERSION').write_text(
            f'GIT_SHA={env["GITHUB_SHA"]}\nDEPLOY_ID={deploy_id}\n'
            f'BUILD_RUN_ID={env["GITHUB_RUN_ID"]}\nBUILD_RUN_ATTEMPT={env["GITHUB_RUN_ATTEMPT"]}\n')
        lines.append('COPY VERSION /app/VERSION')
        lines.append('LABEL org.opencontainers.image.revision=' + env['GITHUB_SHA'])
        (folder / 'Dockerfile').write_text('\n'.join(lines) + '\n')
        (folder / 'expected.json').write_text(json.dumps(hashes))


if __name__ == '__main__':
    prepare(ROOT, BUILD, json.loads(PLAN.read_text()), os.environ)
