"""Prepare three immutable overlays preserving all predecessor runtime layers."""
import hashlib,json,os
from pathlib import Path
import shutil


def prepare(root, output, plan, env):
    if {s['name'] for s in plan['services']} != {'aggressive','hrs','hrs-acceptance'} or len(plan['services']) != 3:
        raise ValueError('exact three-service scope required')
    for service in plan['services']:
        folder=output/service['name']
        folder.mkdir(parents=True,exist_ok=True)
        lines=['FROM '+service['base_image']]
        hashes={}
        for name,previous in service['files'].items():
            destination=folder/name
            destination.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(root/name,destination)
            if previous is None:
                lines.append('RUN test ! -e /app/'+name)
            else:
                lines.append('RUN test "$(sha256sum /app/'+name+' | cut -d\' \' -f1)" = '+previous)
            lines.append('COPY '+name+' /app/'+name)
            hashes[name]=hashlib.sha256((root/name).read_bytes()).hexdigest()
        deploy_id=f'{(int(env["GITHUB_RUN_NUMBER"])<<8)|int(env["GITHUB_RUN_ATTEMPT"]):08X}'
        (folder/'VERSION').write_text(f'GIT_SHA={env["GITHUB_SHA"]}\nDEPLOY_ID={deploy_id}\nBUILD_RUN_ID={env["GITHUB_RUN_ID"]}\nBUILD_RUN_ATTEMPT={env["GITHUB_RUN_ATTEMPT"]}\n')
        lines.append('COPY VERSION /app/VERSION')
        lines.append('LABEL org.opencontainers.image.revision='+env['GITHUB_SHA'])
        (folder/'Dockerfile').write_text('\n'.join(lines)+'\n')
        (folder/'expected.json').write_text(json.dumps(hashes))

if __name__ == '__main__':
    root=Path.cwd()
    prepare(root,root/'.daily-remediation-build',json.loads((root/'deployment/daily-remediation/plan.json').read_text()),os.environ)
