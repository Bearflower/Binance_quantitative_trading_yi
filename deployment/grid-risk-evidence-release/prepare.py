"""为网格风险证据发布准备 ai-tuner 最小文件覆盖构建，并在构建前校验发布范围。"""
import hashlib
import json
import os
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[2]
PLAN = ROOT / 'deployment/grid-risk-evidence-release/plan.json'
BUILD = ROOT / '.grid-risk-evidence-build'
FILES = {
    'ai_tuner/adapters/grid_adapter.py',
    'ai_tuner/ops/grid_execution_check.py',
    'ai_tuner/ops/grid_shadow_check.py',
    'ai_tuner/prompts/grid_user.txt',
    'ai_tuner/research/grid_risk_replay.py',
    'ai_tuner/research/grid_weekly_evidence.py',
}
REVIEWED = {
    'ai_tuner/adapters/grid_adapter.py': 'daaafae8ffb6b08fa974eca2907c4d22a7088f361e3131e780eb0c075c3b2f08',
    'ai_tuner/ops/grid_execution_check.py': '5e8727377d24936e258499fde1629a2815ee590d2583e6f3232c95fd146e41bb',
    'ai_tuner/ops/grid_shadow_check.py': '09f7187990e26daf1a8fe48e9b6596fc5fa150a53dbcec89d0b73970b9523feb',
    'ai_tuner/prompts/grid_user.txt': 'a301df8759a80231b69df14ba37c8dc11d9befb26c8e23cfa1ee886585ac1241',
    'ai_tuner/research/grid_risk_replay.py': '73ed2083e4305d4f5f45137329c30d7f1944af9b3518216c4b1875d90cfd97ba',
    'ai_tuner/research/grid_weekly_evidence.py': 'f7f685be6f187c977d94a3c310a7a13690c7e3cf0c575207b4323d04d10b08dc',
}
BASE = 'ghcr.io/bearflower/trading-ai-tuner@sha256:4ec88375362129bd20e233c49fb57fa2c4e73f4b1a9b4d0b8e0ff8850ee64814'


def validate_plan(plan):
    if plan['permission_manifest_sha256'] != hashlib.sha256(
            (ROOT / 'database/postgres/permissions.json').read_bytes()).hexdigest():
        raise ValueError('permission manifest changed')
    services = plan['services']
    if len(services) != 1:
        raise ValueError('exact single ai-tuner scope required')
    spec = services[0]
    if (spec['name'], spec['container'], spec['base_image']) != ('ai-tuner', 'ai-tuner', BASE):
        raise ValueError('exact ai-tuner base image required')
    if set(spec['files']) != FILES:
        raise ValueError('exact six reviewed source files required')
    if not all(v is None or re.fullmatch('[a-f0-9]{64}', v) for v in spec['files'].values()):
        raise ValueError('predecessor hashes must be sha256 or absent')


def prepare(root, output, plan, env):
    validate_plan(plan)
    contents = {name: (root / name).read_bytes() for name in FILES}
    hashes = {key: hashlib.sha256(data).hexdigest() for key, data in contents.items()}
    if hashes != REVIEWED:
        raise ValueError('historical grid risk evidence source drift')
    for service in plan['services']:
        folder = output / service['name']
        folder.mkdir(parents=True, exist_ok=True)
        lines = ['FROM ' + service['base_image']]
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
