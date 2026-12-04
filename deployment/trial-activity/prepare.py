"""Build the activity reader fix over each independently reviewed production base."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil

FILE = 'ai_tuner/allocation/activity_evidence.py'
SERVICES = {'ai-tuner': 'ai-tuner', 'hrs': 'trading_system-hrs'}


def validate(plan):
    assert re.fullmatch('[a-f0-9]{64}', plan['permission_manifest_sha256'])
    assert len(plan['services']) == 2
    assert {s['name'] for s in plan['services']} == set(SERVICES)
    for spec in plan['services']:
        name = spec['name']
        assert spec['container'] == SERVICES[name]
        assert re.fullmatch('[a-f0-9]{64}', spec['container_id'])
        assert re.fullmatch('ghcr.io/bearflower/trading-' + name + '@sha256:[a-f0-9]{64}', spec['base_image'])
        assert set(spec['files']) == {FILE}
        assert re.fullmatch('[a-f0-9]{64}', spec['files'][FILE])
        assert re.fullmatch('[a-f0-9]{64}', spec['after_sha256'])


def prepare(root, output, plan, env):
    validate(plan)
    sha = env['GITHUB_SHA']
    assert re.fullmatch('[a-f0-9]{40}', sha)
    run, attempt, number = (env[k] for k in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT', 'GITHUB_RUN_NUMBER'))
    assert all(v.isdecimal() for v in (run, attempt, number)) and 0 < int(attempt) < 256
    version = f'GIT_SHA={sha}\nDEPLOY_ID={(int(number)<<8)|int(attempt):08X}\nBUILD_RUN_ID={run}\nBUILD_RUN_ATTEMPT={attempt}\n'
    for spec in plan['services']:
        folder = output / spec['name']
        folder.mkdir(parents=True, exist_ok=False)
        shutil.copyfile(root / 'deployment/trial-activity/patch.py', folder / 'patch.py')
        (folder / 'VERSION').write_text(version)
        (folder / 'expected.json').write_text(json.dumps({FILE: spec['after_sha256']}))
        (folder / 'Dockerfile').write_text('\n'.join([
            'FROM ' + spec['base_image'] + ' AS patched',
            'RUN test "$(sha256sum /app/' + FILE + ' | cut -d\' \' -f1)" = ' + spec['files'][FILE],
            'COPY patch.py /tmp/trial-activity-patch.py',
            'RUN python /tmp/trial-activity-patch.py /app/' + FILE + ' ' + spec['files'][FILE] + ' ' + spec['after_sha256'] + ' /tmp/trial-activity-result.py',
            'FROM ' + spec['base_image'],
            'COPY --from=patched /tmp/trial-activity-result.py /app/' + FILE,
            'COPY VERSION /app/VERSION',
            'LABEL org.opencontainers.image.revision=' + sha,
        ]) + '\n')


if __name__ == '__main__':
    root = Path.cwd()
    prepare(root, root / '.trial-activity-build', json.loads((root / 'deployment/trial-activity/plan.json').read_text()), os.environ)
