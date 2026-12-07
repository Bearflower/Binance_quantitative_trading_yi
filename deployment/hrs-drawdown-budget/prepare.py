"""从已审阅的生产镜像生成离线构建上下文；不连接生产或激活服务。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

FAMILIES = ('btc-eth', 'btc-eth-aggr', 'new-coin', 'grid', 'hrs', 'ai-tuner', 'data-backend', 'dashboard-api')
BASE_REPOSITORIES={name:(name,) for name in FAMILIES}
BASE_REPOSITORIES['grid']=('grid','grid-realtime')
BASE_REPOSITORIES['hrs']=('hrs','hrs-acceptance','execution-facts','market-cap')


def trading_hrs(spec):
    return spec['name']=='hrs' and any(c.get('container')=='trading_system-hrs' for c in spec.get('containers',[]))


GUARD_FILES = tuple('strategies/hrs/'+n+'.py' for n in (
    'entry_capture', 'api_client', 'executor', 'strategy', 'main', 'decision_capture',
    'entry_protocol_runtime', 'entry_protocol_contract')) + tuple('shared/'+n+'.py' for n in (
    'binance_api', 'order_submission_authorization', 'entry_risk_policy'))
COPY_PREFIXES = {
    'btc-eth': ('shared/', 'strategies/btc_eth/', 'strategies/btc_eth_aggressive/', 'strategies/hrs/'),
    'btc-eth-aggr': ('shared/', 'strategies/btc_eth_aggressive/', 'strategies/hrs/'),
    'new-coin': ('shared/', 'strategies/new_coin/', 'strategies/hrs/'),
    'grid': ('shared/', 'strategies/grid/'),
    'hrs': ('',), 'dashboard-api': ('',),
    'ai-tuner': ('shared/', 'ai_tuner/', 'strategies/hrs/', 'strategies/btc_eth_aggressive/'),
    'data-backend': ('shared/', 'dashboard/backend/core/', 'dashboard/backend/config/',
                     'dashboard/backend/services/', 'services/data_backend/src/'),
}
RUNTIME_PREFIXES = ('shared/', 'strategies/', 'core/', 'ai_tuner/', 'services/', 'dashboard/')
HEX64 = re.compile(r'[a-f0-9]{64}')


def require(value, message):
    if not value:
        raise RuntimeError(message)


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(root, *args):
    result = subprocess.run(['git', '-C', str(root), *args], text=True, capture_output=True)
    require(result.returncode == 0, 'Git 来源核验失败')
    return result.stdout.strip()


def safe_path(path):
    return (isinstance(path, str) and re.fullmatch(r'[A-Za-z0-9_./-]+', path)
            and not path.startswith('/') and all(x not in ('', '.', '..') for x in path.split('/')))


def validate(plan):
    require(plan.get('schema_version') == 1, '发布计划版本不支持')
    require(re.fullmatch('[a-f0-9]{40}', plan.get('source_base_sha', '')), '来源基线无效')
    require(HEX64.fullmatch(plan.get('permission_manifest_sha256', '')), '权限清单摘要无效')
    guards = plan.get('guard_files', {})
    require(set(guards) == set(GUARD_FILES) and all(isinstance(v, str) and HEX64.fullmatch(v) for v in guards.values()), '必须保留精确十一项 guard')
    changed = plan.get('changed_files', {})
    require(isinstance(changed, dict) and changed and all(safe_path(p) and p.endswith('.py') and p.startswith(RUNTIME_PREFIXES)
            and isinstance(h, str) and HEX64.fullmatch(h) for p, h in changed.items()), '变更源码清单无效')
    services = plan.get('services', [])
    require(len(services) >= 8 and {s['name'] for s in services} == set(FAMILIES), '必须覆盖精确八类镜像')
    identities = set(); variants=set()
    for spec in services:
        name = spec['name']
        variant=spec.get('variant',name)
        require(re.fullmatch('[a-z0-9][a-z0-9-]*',variant) and variant not in variants,'镜像构建变体重复或无效')
        variants.add(variant)
        require(any(re.fullmatch('ghcr.io/bearflower/trading-'+repo+r'@sha256:[a-f0-9]{64}',spec.get('base_image','')) for repo in BASE_REPOSITORIES[name]),'必须固定已审阅镜像族或明确sidecar别名的GHCR摘要')
        expected = {p for p in changed if p.startswith(COPY_PREFIXES[name])}
        require(set(spec.get('files', {})) == expected, '镜像 COPY 边界内源码范围不完整')
        require(all(h is None or isinstance(h, str) and HEX64.fullmatch(h) for h in spec['files'].values()), '前驱文件摘要无效')
        if trading_hrs(spec):
            own_guards=spec.get('guard_files',guards)
            require(set(own_guards)==set(GUARD_FILES) and all(isinstance(h,str) and HEX64.fullmatch(h) for h in own_guards.values()),'HRS变体guard不完整')
        require(not spec.get('runtime_env') and not spec.get('source_removals'), '禁止环境或文件删除变更')
        require(isinstance(spec.get('containers'), list) and spec['containers'], '缺少生产消费者身份')
        require(len({c.get('image_id') for c in spec['containers']})==1,'不同前驱镜像必须拆分构建变体')
        for c in spec['containers']:
            require(all(re.fullmatch(r'[A-Za-z0-9_.-]+', c.get(k, '')) for k in ('service', 'container')), '消费者名称无效')
            require(HEX64.fullmatch(c.get('container_id', '')) and re.fullmatch('sha256:[a-f0-9]{64}', c.get('image_id', '')), '消费者前驱身份无效')
            require(set(c.get('files', {})) == expected and all(h is None or isinstance(h, str) and HEX64.fullmatch(h) for h in c['files'].values()), '消费者前驱源码摘要不完整')
            require(c['container'] not in identities, '消费者身份重复')
            identities.add(c['container'])


def prepare(root, output, plan, env):
    root, output = Path(root), Path(output)
    validate(plan)
    source = env.get('GITHUB_SHA', '')
    require(re.fullmatch('[a-f0-9]{40}', source) and source == env.get('EXPECTED_SHA')
            and source == git(root, 'rev-parse', 'HEAD'), 'CI 提交必须与预期及检出完全相同')
    git(root, 'merge-base', '--is-ancestor', plan['source_base_sha'], source)
    numbers = [str(env.get(k, '')) for k in ('GITHUB_RUN_NUMBER', 'GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT')]
    require(all(v.isdecimal() and int(v) > 0 for v in numbers) and int(numbers[2]) < 256, 'CI 运行身份无效')
    number, run, attempt = numbers
    paths = set(git(root, 'diff', '--name-only', '-z', plan['source_base_sha']).split('\0'))
    paths.update(git(root, 'ls-files', '--others', '--exclude-standard', '-z').split('\0'))
    runtime = {p for p in paths if p.startswith(RUNTIME_PREFIXES) and p.endswith('.py')}
    require(runtime == set(plan['changed_files']), 'Git 实际源码变更与审阅清单不一致')
    for path, digest in plan['changed_files'].items():
        target = root/path
        require(target.is_file() and not target.is_symlink() and target.resolve().is_relative_to(root.resolve()), '源码缺失或路径越界')
        require(sha256(target) == digest, '源码摘要与审阅计划不一致')
    require(sha256(root/'database/postgres/permissions.json') == plan['permission_manifest_sha256'], '权限清单发生漂移')
    require(not output.exists(), '输出路径必须为空且不存在')
    version = f'GIT_SHA={source}\nDEPLOY_ID={(int(number)<<8)|int(attempt):08X}\nBUILD_RUN_ID={run}\nBUILD_RUN_ATTEMPT={attempt}\n'
    manifest = {'schema_version': 1, 'source_sha': source, 'plan_sha256': hashlib.sha256(json.dumps(plan,sort_keys=True,separators=(',', ':')).encode()).hexdigest(),
                'version': version, 'services': {}, 'tooling_files': {p:sha256(root/p) for p in sorted(set(git(root,'ls-files','-z').split('\0')) | {
                    'scripts/hrs_entry_protocol_successor.py','scripts/hrs_drawdown_release.py',
                    'deployment/hrs-drawdown-budget/prepare.py','.github/workflows/hrs-drawdown-budget-release.yml'}) if p and (root/p).is_file() and not (root/p).is_symlink()}}
    for spec in plan['services']:
        variant=spec.get('variant',spec['name'])
        folder = output/variant; folder.mkdir(parents=True)
        lines = ['FROM '+spec['base_image']]
        if trading_hrs(spec):
            for path, digest in sorted(spec.get('guard_files',plan['guard_files']).items()):
                lines.append('RUN test "$(sha256sum /app/'+path+' | cut -d\' \' -f1)" = '+digest)
        hashes = {}
        for path, before in sorted(spec['files'].items()):
            destination = 'src/'+path.removeprefix('services/data_backend/src/') if spec['name'] == 'data-backend' and path.startswith('services/data_backend/src/') else path
            target = folder/path; target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root/path, target)
            lines.append('RUN test ! -e /app/'+destination if before is None else 'RUN test "$(sha256sum /app/'+destination+' | cut -d\' \' -f1)" = '+before)
            lines.append('COPY '+path+' /app/'+destination)
            hashes[destination] = sha256(target)
        (folder/'VERSION').write_text(version)
        lines += ['COPY VERSION /app/VERSION', 'LABEL org.opencontainers.image.revision='+source,
                  'LABEL codex.hrs_drawdown_budget.base_image='+spec['base_image']]
        (folder/'Dockerfile').write_text('\n'.join(lines)+'\n')
        (folder/'expected.json').write_text(json.dumps(hashes, sort_keys=True)+'\n')
        if trading_hrs(spec):
            guards = {p: hashes.get(p, h) for p, h in spec.get('guard_files',plan['guard_files']).items()}
            (folder/'guard-files.json').write_text(json.dumps(guards, sort_keys=True)+'\n')
        manifest['services'][variant] = dict(family=spec['name'],enforced_entry_protocol=trading_hrs(spec),base_image=spec['base_image'], containers=spec['containers'],
            source_paths={('src/'+p.removeprefix('services/data_backend/src/') if spec['name']=='data-backend' and p.startswith('services/data_backend/src/') else p):p for p in spec['files']}, expected=hashes, dockerfile_sha256=sha256(folder/'Dockerfile'))
    (output/'manifest.json').write_text(json.dumps(manifest, sort_keys=True, indent=2)+'\n')
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan', type=Path, default=Path('deployment/hrs-drawdown-budget/plan.json'))
    parser.add_argument('--output', type=Path, default=Path('.hrs-drawdown-budget-build'))
    args = parser.parse_args()
    prepare(Path.cwd(), args.output, json.loads(args.plan.read_text()), os.environ)


if __name__ == '__main__':
    main()
