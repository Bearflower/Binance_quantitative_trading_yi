"""Build two independently pinned overlays; no other production source is copied."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

FILES = ('strategies/hrs/protection_observer.py', 'strategies/hrs/acceptance_report.py')
SERVICES = {'hrs': 'trading_system-hrs', 'hrs-acceptance': 'trading_system-hrs-acceptance'}
SOURCE_KEY = 'HRS_PROTECTION_MAX_SOURCE_PAYLOAD_BYTES'

def require(condition, message):
    if not condition:
        raise RuntimeError(message)

def validate_env(env):
    require(set(env) == {SOURCE_KEY}, 'unreviewed runtime environment')
    value = env[SOURCE_KEY]
    require(isinstance(value, str) and value.isdecimal() and 4194304 <= int(value) <= 8388608,
            'source payload budget outside reviewed 4-8 MiB range')

def validate_plan(plan):
    require(bool(re.fullmatch('[a-f0-9]{64}', plan.get('permission_manifest_sha256', ''))), 'invalid permission manifest pin')
    specs = plan['services']
    require(len(specs) == 2 and {s['name'] for s in specs} == set(SERVICES), 'release scope must be exactly two HRS services')
    for spec in specs:
        require(spec['container'] == SERVICES[spec['name']], 'container scope differs')
        require(bool(re.fullmatch(r'ghcr.io/bearflower/trading-hrs@sha256:[a-f0-9]{64}', spec['base_image'])), 'base image must be pinned')
        require(set(spec['files']) == set(FILES) and all(re.fullmatch('[a-f0-9]{64}', h) for h in spec['files'].values()), 'source scope or hashes invalid')
        require(not spec.get('source_removals'), 'source mount removal prohibited')
        validate_env(spec['runtime_env'])
        require(isinstance(spec.get('runtime_fingerprint'),str) and re.fullmatch('[a-f0-9]{64}',spec['runtime_fingerprint']), 'missing or invalid reviewed runtime fingerprint')
        mounts=spec.get('readonly_config_sha256')
        require(isinstance(mounts,dict) and all(isinstance(p,str) and Path(p).is_absolute() and '..' not in Path(p).parts and isinstance(h,str) and re.fullmatch('[a-f0-9]{64}',h) for p,h in mounts.items()), 'missing or invalid read-only configuration pins')
        require(type(spec.get('memory')) is int and spec['memory'] >= 0 and isinstance(spec.get('command'),list) and all(isinstance(v,str) for v in spec['command']), 'missing reviewed memory/command')
        budget=spec.get('current_budget_env')
        require(isinstance(budget,dict) and set(budget) <= {SOURCE_KEY,'HRS_ACCEPTANCE_MAX_SOURCE_PAYLOAD_BYTES'} and all(isinstance(v,str) for v in budget.values()), 'invalid predecessor budget snapshot')

def version_text(source, number, run_id, attempt):
    require(bool(re.fullmatch('[a-f0-9]{40}', source)), 'invalid source SHA')
    require(str(number).isdecimal() and str(run_id).isdecimal() and str(attempt).isdecimal() and 0 < int(attempt) < 256, 'invalid CI identity')
    return f'GIT_SHA={source}\nDEPLOY_ID={(int(number)<<8)|int(attempt):08X}\nBUILD_RUN_ID={run_id}\nBUILD_RUN_ATTEMPT={attempt}\n'

def prepare(root, output, plan, env):
    validate_plan(plan)
    version = version_text(env['GITHUB_SHA'], env['GITHUB_RUN_NUMBER'], env['GITHUB_RUN_ID'], env['GITHUB_RUN_ATTEMPT'])
    for spec in plan['services']:
        folder = output / spec['name']
        folder.mkdir(parents=True, exist_ok=False)
        lines = ['FROM ' + spec['base_image']]
        hashes = {}
        for path, previous in spec['files'].items():
            destination = folder / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / path, destination)
            lines += ['RUN test "$(sha256sum /app/' + path + ' | cut -d\' \' -f1)" = ' + previous,
                      'COPY ' + path + ' /app/' + path]
            hashes[path] = hashlib.sha256(destination.read_bytes()).hexdigest()
        (folder / 'VERSION').write_text(version)
        lines += ['COPY VERSION /app/VERSION', 'LABEL org.opencontainers.image.revision=' + env['GITHUB_SHA'],
                  'LABEL codex.hrs_evidence_close.service=' + spec['name'],
                  'LABEL codex.hrs_evidence_close.base_image=' + spec['base_image']]
        (folder / 'Dockerfile').write_text('\n'.join(lines) + '\n')
        (folder / 'expected.json').write_text(json.dumps(hashes, sort_keys=True))

if __name__ == '__main__':
    root = Path.cwd()
    prepare(root, root / '.hrs-evidence-build', json.loads((root / 'deployment/hrs-evidence-close/plan.json').read_text()), os.environ)
