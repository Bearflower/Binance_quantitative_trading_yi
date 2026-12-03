"""为风险告警事件的两项已核验生产镜像准备最小文件覆盖构建。"""
import hashlib,json,os
from pathlib import Path
import shutil

root=Path.cwd()
plan=json.loads((root/'deployment/profit-reconstruction/plan.json').read_text())
for service in plan['services']:
    folder=root/'.profit-reconstruction-build'/service['name']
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
    deploy_id=f'{(int(os.environ["GITHUB_RUN_NUMBER"])<<8)|int(os.environ["GITHUB_RUN_ATTEMPT"]):08X}'
    (folder/'VERSION').write_text(f'GIT_SHA={os.environ["GITHUB_SHA"]}\nDEPLOY_ID={deploy_id}\nBUILD_RUN_ID={os.environ["GITHUB_RUN_ID"]}\nBUILD_RUN_ATTEMPT={os.environ["GITHUB_RUN_ATTEMPT"]}\n')
    lines.append('COPY VERSION /app/VERSION')
    lines.append('LABEL org.opencontainers.image.revision='+os.environ['GITHUB_SHA'])
    (folder/'Dockerfile').write_text('\n'.join(lines)+'\n')
    (folder/'expected.json').write_text(json.dumps(hashes))
