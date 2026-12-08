"""daily-dec7-cap-two 发布：原子替换 market-cap 服务，HRS 不动。

场景：生产 HRS 每日 20:05 候选池 37 币，其中 ESPUSDT/AZTECUSDT 因不在
    108 项注册表缺失，35/37=94.6% < 95%。本发布只替换 market-cap 容器的
    assets.json（108→110），HRS 容器身份（id+started_at）必须前后不变、
    整个发布期间不得重启。

执行流程（与 market-cap-identities/activate.py 骨架一致，裁剪为单服务）：
    前置锁 → 前驱 verified 回执校验 → 权限 manifest 校验 + 前 ACL 审计
    → protected 容器采样 → HRS 身份锁 → 幂等短路（已是新 assets 哈希则直接过）
    → 生产 market-cap 当前身份 + files 前置哈希校验
    → pull 新镜像 + revision/VERSION/离线文件哈希校验
    → 从旧容器 Config 构造候选容器 + bind 遮蔽检查 + 逐文件校验
    → stop → rename → start → 健康 → 守卫哈希 → 日志扫描
    → 37 候选消费探针（market-cap 容器内 http://localhost:8080）
    → HRS 身份前后不变守卫 → protected 容器不变守卫 → kline-monitor 健康
    → 后 ACL 审计 → 退役登记 → verified.json
    → 任何异常自动回滚到旧容器/旧镜像 → 写 blocked.json

设计要点：
- 单服务，不需要多服务循环
- HRS 身份（consumer_id/consumer_started_at）前置锁 + 后置守卫，防止被误重启
- 37 探针用 market-cap 容器内执行 python 脚本直接 HTTP 请求自身 8080，
  因为 market_cap 服务监听 0.0.0.0:8080（见 services/market_cap/main.py 第 40 行）
- 业务参数（MAX_AGE_SECONDS、MINIMUM_FRESH、REQUIRED_IDENTITIES 等）全部来自 plan.json
"""
from __future__ import annotations

import contextlib
import copy
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BUNDLE = Path(__file__).resolve().parents[2]
ROOT = Path('/root/trading_system')
sys.path.insert(0, str(BUNDLE))
from scripts.deploy_full_regression import (
    build_container_body, create_container, inspect,
    run, validate_staged_runtime, write_private,
)


def require(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def sources(container: str, paths: list[str]) -> dict[str, str]:
    """docker exec 取出容器内 /app/<path> 的 sha256 哈希字典。"""
    result = run('docker', 'exec', container, 'sha256sum', *['/app/' + p for p in paths])
    return {path.removeprefix('/app/'): digest for digest, path in (line.split() for line in result.splitlines())}


def validate_runtime(container: dict, body: dict) -> None:
    """Docker 启动后可能把未禁用 OOM killer 的 false 回读为 null。"""
    normalized = copy.deepcopy(container)
    host = normalized['HostConfig']
    if host.get('OomKillDisable') is None:
        host['OomKillDisable'] = False
    validate_staged_runtime(normalized, body)


def candidate_body(old: dict, metadata: dict, source: str, spec: dict) -> dict:
    """从旧容器 Config 构造候选容器 body，同时拒绝任何 bind mount 遮蔽被覆盖文件。

    新基底镜像可能带有旧容器没有的 OCI 标签（如 codex.hrs_*、buildx version），
    docker create 会把镜像标签并入容器 Config；这里先把镜像标签并入 body，
    保证 staged 运行时与审查过的 body 精确相等。
    """
    body = build_container_body(old, metadata['Id'], source)
    body['Labels'] = {**(metadata['Config'].get('Labels') or {}), **(body.get('Labels') or {})}
    targets = [bind.split(':')[1] for bind in body['HostConfig'].get('Binds') or []]
    targets.extend(m.get('Target', '') for m in body['HostConfig'].get('Mounts') or [])
    for target in targets:
        for path in spec['files']:
            require(
                not (('/app/' + path) == target or ('/app/' + path).startswith(target.rstrip('/') + '/')),
                f'配置 {path} 被未核验的挂载 {target} 覆盖',
            )
    return body


def verify_predecessor(plan: dict) -> None:
    """读取前驱目录，断言 verified.json 哈希、无 rollback、release 字段一致。"""
    predecessor = plan['predecessor']
    folder = ROOT/'.releases'/('daily-dec7-observation-fix-' + predecessor['source'])
    require(folder.is_dir(), f'前驱目录不存在：{folder}')
    require(not (folder/'rollback.json').exists() and not (folder/'pre-rollback-verification.json').exists(),
            '前驱已被回滚')
    raw = (folder/'verified.json').read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    require(actual_sha == predecessor['verified_sha256'],
            f'前驱 verified.json 哈希漂移：期望 {predecessor["verified_sha256"]}，实际 {actual_sha}')
    receipt = json.loads(raw)
    require(receipt.get('source') == predecessor['source'],
            f'前驱 verified.json 里 source 字段不匹配：{receipt.get("source")} != {predecessor["source"]}')
    # 前驱发布只替换了 HRS；其 verified.json 的 HRS 条目必须与本轮锁定的
    # 消费者实例完全一致（id + started_at），证明前驱回执与当前运行身份同源。
    services = receipt.get('services', [])
    hrs_entry = next((row for row in services if row.get('name') == 'trading_system-hrs'), None)
    require(hrs_entry is not None, '前驱 verified.json 缺少 HRS 条目')
    require(hrs_entry.get('new_id') == plan['probe']['consumer_id'],
            '前驱 HRS 实例 id 与计划消费者不一致')
    require(hrs_entry.get('started_at') == plan['probe']['consumer_started_at'],
            '前驱 HRS 实例启动时间与计划消费者不一致')


def audit_permissions(state: Path, label: str, manifest: Path) -> None:
    """数据库权限审计，结果写入 state 目录。"""
    result = json.loads(run('python3', str(BUNDLE/'scripts/database_permissions.py'),
                            'audit', '--manifest', str(manifest)))
    require(result.get('ok') is True and not result.get('issues'), f'{label} 权限审计失败')
    write_private(state/label, result)


def build_probe_script(plan: dict) -> str:
    """market-cap 容器内执行的探针脚本：用 HTTP 请求自身 8080 端口拉 37 候选。

    容器内不能 import /app/deployment/*（镜像里没有 business.py），
    所以把宿主 business.py 的源码 base64 内嵌进来，exec 后调用 verify_quotes。
    MarketCapProvenance 是 dataclass（无 .get），必须显式展开成 dict 风格再喂给 verify_quotes。
    输出 JSON 前加 __CAP_TWO_PROBE__ 前缀，避免容器 stdout 里的 structlog 日志污染解析。
    """
    import base64
    # business.py 源码 base64 内嵌（容器内无 /app/deployment/）
    business_src = (BUNDLE/'deployment/daily-dec7/business.py').read_text()
    business_b64 = base64.b64encode(business_src.encode()).decode()

    probe = plan['probe']
    reqs_json = json.dumps(probe['requested_symbols'])
    # required_symbols：verify_quotes 要求 required ⊆ symbols；这里放 probe.requested_symbols 本身的子集
    # 业务契约：37 候选池里，我们关心 ESPUSDT/AZTECUSDT（本发布修复的两项）；
    # 其他必需身份（MEME/POWER/CKB/AVAAI/1000XEC/ESPORTS）不在 37 里，不在此校验
    required_symbols = [s for s in probe['requested_symbols'] if s in ('ESPUSDT', 'AZTECUSDT')]
    required_syms_json = json.dumps(required_symbols)
    required_ids_json = json.dumps(probe['required_identities'])
    max_age = probe['max_age_seconds']
    minimum = probe['minimum_ratio']  # verify_quotes 用比例
    expected_count = probe['expected_registry_count']

    return f"""import asyncio,json,time,base64,os
os.environ.setdefault('MARKET_CAP_SERVICE_URL','http://localhost:8080')
from shared.market_cap_client import market_cap_from_env,SharedMarketCapClient

# 内嵌 business.py（容器里没有 deployment/ 目录）
_business_src = base64.b64decode('{business_b64}').decode()
_business_ns = {{}}
exec(compile(_business_src, 'business.py', 'exec'), _business_ns)
verify_quotes = _business_ns['verify_quotes']

PROBE_TAG = '__CAP_TWO_PROBE__'

def _row_dict(prov):
    '''把 MarketCapProvenance dataclass 展开成 verify_quotes 要求的 dict 风格
    （verify_quotes 用 .get() 访问字段，而 dataclass 没有 .get——这是最容易踩的坑）。'''
    provider = getattr(prov, 'provider', None)
    provider_asset_id = getattr(prov, 'provider_asset_id', None)
    return dict(
        value=prov.value, source=prov.source, as_of=prov.as_of,
        available_at=prov.available_at, is_proxy=prov.is_proxy,
        missing_reason=prov.missing_reason,
        provider=provider, provider_asset_id=provider_asset_id,
    )

async def main():
    symbols = json.loads('{reqs_json}')
    required_symbols = json.loads('{required_syms_json}')
    required_ids = json.loads('{required_ids_json}')
    client = market_cap_from_env()
    assert isinstance(client, SharedMarketCapClient)
    try:
        provenance = await client.get_batch_market_caps_with_provenance(symbols)
    finally:
        await client.close()

    # 1. dataclass → dict（verify_quotes 要求）
    rows = {{s: _row_dict(prov) for s, prov in provenance.items()}}
    # 2. 资产注册表（容器内默认 /app/services/market_cap/assets.json；
    #    测试时可用 CAP_TWO_ASSETS_PATH 覆盖）
    assets_path = os.getenv('CAP_TWO_ASSETS_PATH',
                            '/app/services/market_cap/assets.json')
    registry = json.loads(open(assets_path).read())
    now = time.time()

    # 3. 业务校验（verify_quotes 会抛 RuntimeError 失败，我们捕获后入 result.error）
    result = {{}}
    try:
        result['verify_quotes'] = verify_quotes(
            symbols, rows, registry, required_symbols,
            now=now, max_age={max_age}, minimum={minimum},
        )
    except (RuntimeError, KeyError, TypeError, ValueError) as exc:
        result['verify_quotes_error'] = str(exc)

    result['now'] = now
    result['registry_count'] = len(registry)
    result['expected_registry_count'] = {expected_count}
    # 4. 8 个必需身份的 provider id / contracts 完整性校验
    result['required_identity_ok'] = []
    result['required_identity_fail'] = []
    for item in required_ids:
        sym = item['symbol']
        if sym not in registry:
            result['required_identity_fail'].append(f'{{sym}}:missing_in_registry')
            continue
        asset = registry[sym]
        cg_ok = asset.get('cg_id') == item['cg_id']
        cmc_ok = asset.get('cmc_id') == item['cmc_id']
        cont_ok = asset.get('contracts', {{}}) == item.get('contracts', {{}})
        if cg_ok and cmc_ok and cont_ok:
            result['required_identity_ok'].append(sym)
        else:
            diffs = []
            if not cg_ok: diffs.append(f'cg_id={{asset.get("cg_id")}}!={{item["cg_id"]}}')
            if not cmc_ok: diffs.append(f'cmc_id={{asset.get("cmc_id")}}!={{item["cmc_id"]}}')
            if not cont_ok: diffs.append('contracts_mismatch')
            result['required_identity_fail'].append(f'{{sym}}:{{";".join(diffs)}}')
    print(PROBE_TAG + json.dumps(result))

asyncio.run(main())
"""


def run_probe(plan: dict, new_id: str, state: Path) -> dict:
    """在新 market-cap 容器内跑探针脚本，解析结果并校验业务契约。

    探针输出前有 __CAP_TWO_PROBE__ 前缀以抵御容器 stdout 被 structlog 日志污染：
    取所有以该前缀开头的行里最后一条（Python print/json.dumps 只有一条），
    其余行视为日志丢弃。解析失败时抛出带最后 200 字符的错误。
    """
    probe = plan['probe']
    script = build_probe_script(plan)
    raw = run('docker', 'exec', '-i', new_id,
              'python', '-B', '-c', script)
    # 找 __CAP_TWO_PROBE__ 前缀行（最后一条才是我们的 JSON，其余是日志）
    tag = '__CAP_TWO_PROBE__'
    tagged = [ln for ln in raw.splitlines() if ln.startswith(tag)]
    if not tagged:
        raise RuntimeError(
            f'探针输出未带 __CAP_TWO_PROBE__ 前缀（可能 stdout 完全被日志污染）；'
            f'最后 200 字符: {raw[-200:]!r}'
        )
    json_line = tagged[-1][len(tag):].strip()
    try:
        output = json.loads(json_line)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f'探针 JSON 解析失败 {exc}; 最后 200 字符: {json_line[-200:]!r}'
        ) from exc

    # 契约断言
    require('verify_quotes' in output and 'verify_quotes_error' not in output,
            f'verify_quotes 业务校验失败：{output.get("verify_quotes_error", "unknown")}')
    vq = output['verify_quotes']
    require(vq['requested_count'] == len(probe['requested_symbols']),
            f'37 候选部分无响应：缺少 {vq["requested_count"] - len(probe["requested_symbols"])} 个')
    # 容器内 fresh_count 至少 minimum_ratio * 37（float）
    require(vq['fresh_count'] >= probe['minimum_fresh'],
            f'新鲜数不足：{vq["fresh_count"]} < {probe["minimum_fresh"]}')
    require(output['registry_count'] == probe['expected_registry_count'],
            f'资产注册表计数错误：{output["registry_count"]} != {probe["expected_registry_count"]}')
    require(not output['required_identity_fail'],
            f'必需身份 provider id / contracts 漂移：{output["required_identity_fail"]}')
    write_private(state/'market-cap-probe.json', output)
    return output


def main() -> None:
    source, image, run_number, run_id, attempt = sys.argv[1:]
    require(bool(re.fullmatch('[a-f0-9]{40}', source)), '发布 SHA 无效')
    require(bool(re.fullmatch(r'ghcr.io/bearflower/trading-hrs:cap-two-[a-f0-9]{40}-market-cap', image)),
            f'镜像引用必须是 cap-two 后缀：{image}')

    deploy_id = f'{(int(run_number)<<8)|int(attempt):08X}'
    state = ROOT/'.releases'/('daily-dec7-cap-two-' + source[:8])
    state.mkdir(mode=0o700, parents=True, exist_ok=True)  # P2: 幂等，已替换场景仍可达

    plan = json.loads((BUNDLE/'deployment/daily-dec7-cap-two/plan.json').read_text())
    manifest = ROOT/'database/postgres/permissions.json'
    require(hashlib.sha256(manifest.read_bytes()).hexdigest() == plan['permission_manifest_sha256'],
            '权限 manifest 已变化，中断发布')
    service = plan['services'][0]  # 单服务 market-cap
    hrs = plan['probe']
    limits = plan['image_limits']  # max_layers / max_size_bytes

    # 回滚状态机标志位（每步更新，except 里据此分支）
    staged_id = None          # docker create 出来的候选容器 id（可能已被 rename 为原名）
    old_stopped = False       # 旧容器已被 docker stop（restart=no 已设置但未 start）
    renamed_old = False       # 旧容器已被 rename 为 -before-cap-two-<sha8>
    swapped = False           # staged 已 rename 为原名（旧容器已 renamed_old 停止）
    old_name = service['container'] + '-before-cap-two-' + source[:8]
    new_failed_name = service['container'] + '-failed-cap-two-' + source[:8]
    old_restart_policy = None  # 从 old['HostConfig']['RestartPolicy']['Name'] 记录

    rollback_triggered = False
    with contextlib.ExitStack() as stack:
        # 多路锁（与 market-cap-identities 一致，避免与其他发布并发）
        for path in (ROOT/'.deploy_tmp/cap-two.lock', ROOT/'.deploy_tmp/compose_deploy.lock', ROOT/'compose_deploy.lock'):
            path.parent.mkdir(parents=True, exist_ok=True)
            h = stack.enter_context(path.open('a'))
            fcntl.flock(h, fcntl.LOCK_EX | fcntl.LOCK_NB)

        try:
            # 前置：前驱回执校验 + protected 容器采样 + 权限审计
            verify_predecessor(plan)

            protected = {}
            for name in run('docker', 'ps', '--format', '{{.Names}}').splitlines():
                if name not in {service['container']}:
                    item = inspect(name)
                    protected[name] = (item['Id'], item['State']['StartedAt'])
            write_private(state/'protected.json', protected)

            audit_permissions(state, 'permission-before.json', manifest)

            # 幂等短路：若目标容器的 assets.json 已经是 patched 版本 → 直接通过
            local_expected = hashlib.sha256((BUNDLE/'services/market_cap/assets.json').read_bytes()).hexdigest()
            current = inspect(service['container'])
            if current['State']['Running']:
                current_sources = sources(service['container'], list(service['files'].keys()))
                if current_sources.get('services/market_cap/assets.json') == local_expected:
                    # 已是新资产，无需替换；仍需校验 HRS 身份并写 verified.json
                    hrs_now = inspect(hrs['consumer_container'])
                    require(hrs_now['Id'] == hrs['consumer_id']
                            and hrs_now['State']['StartedAt'] == hrs['consumer_started_at'],
                            'HRS 消费者身份漂移（幂等短路路径）')
                    write_private(state/'verified.json',
                                  dict(source=source, deploy_id=deploy_id, run_id=run_id,
                                       services=[dict(name=service['container'], image=current['Image'],
                                                      new_id=current['Id'], started_at=current['State']['StartedAt'],
                                                      files=current_sources,
                                                      note='idempotent: assets.json already at patched state')]))
                    print(json.dumps(dict(source=source, deploy_id=deploy_id,
                                          note='idempotent bypass: assets already patched')))
                    return

            # --- 生产 market-cap 当前身份校验 ---
            old = inspect(service['container'])
            require(old['Id'] == service['id'], '生产 market-cap 容器 id 已变化')
            require(old['State']['Running'], '生产 market-cap 已停止')
            old_sources = sources(service['container'], list(service['files'].keys()))
            require(old_sources == service['files'],
                    f'生产 market-cap 前置文件哈希已变化：期望 {service["files"]}，实际 {old_sources}')
            write_private(state/'market-cap-before.json', old)

            # --- HRS 身份前置锁 ---
            hrs_now = inspect(hrs['consumer_container'])
            require(hrs_now['Id'] == hrs['consumer_id']
                    and hrs_now['State']['StartedAt'] == hrs['consumer_started_at'],
                    'HRS 消费者身份前置锁不匹配，中断发布（本轮不得重启 HRS）')
            write_private(state/'hrs-before.json',
                          dict(id=hrs_now['Id'], started_at=hrs_now['State']['StartedAt']))

            # --- pull 新镜像 + revision 标签 + VERSION + 离线文件哈希 ---
            run('docker', 'pull', image, timeout=300)
            metadata = json.loads(run('docker', 'image', 'inspect', image))[0]
            require(metadata['Config'].get('Labels', {}).get('org.opencontainers.image.revision') == source,
                    '镜像 revision 标签与 source 不匹配')
            version = run('docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'cat', image, '/app/VERSION')
            require(f'GIT_SHA={source}' in version and f'DEPLOY_ID={deploy_id}' in version,
                    f'镜像 VERSION 文件不匹配 GIT_SHA={source} DEPLOY_ID={deploy_id}')
            layers = len(metadata['RootFS']['Layers'])
            require(layers <= limits['max_layers'],
                    f'新镜像层数 {layers} > max_layers={limits["max_layers"]}')
            require(metadata['Size'] < limits['max_size_bytes'],
                    f'新镜像过大：{metadata["Size"]/1024/1024:.1f}MB > max_size={limits["max_size_bytes"]/1024/1024:.0f}MB')
            offline = run('docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'sha256sum', image,
                          '/app/services/market_cap/assets.json')
            offline_sha = offline.split()[0] if offline.strip() else ''
            require(offline_sha == local_expected,
                    f'离线 assets.json 哈希错误：期望 {local_expected}，实际 {offline_sha}')

            # --- 从旧容器 Config 构造候选容器（bind 遮蔽检查） ---
            expected = {'services/market_cap/assets.json': local_expected}
            body = candidate_body(old, metadata, source, service)
            new_name = service['container'] + '-cap-two-' + source[:8]
            staged_id = create_container(new_name, body)
            validate_runtime(inspect(staged_id), body)

            # stop → rename → start → 健康 → 守卫哈希 → 日志扫描
            old_restart_policy = old['HostConfig']['RestartPolicy']['Name']
            run('docker', 'update', '--restart=no', old['Id'])
            # P1: 在 docker stop 调用 **之前** 置位 old_stopped=True——即使 stop 抛错，回滚
            #     也会统一恢复 restart policy 并 start，确保原策略不丢
            old_stopped = True
            run('docker', 'stop', '-t', '30', old['Id'], timeout=60)
            run('docker', 'rename', old['Id'], old_name)
            renamed_old = True
            run('docker', 'rename', staged_id, service['container'])
            swapped = True
            run('docker', 'start', service['container'])

            deadline = time.monotonic() + 240
            healthy = False
            while time.monotonic() < deadline:
                current = inspect(service['container'])
                require(current['State']['Running'] and not current['State']['OOMKilled'] and current['RestartCount'] == 0,
                        '新 market-cap 退出、重启或内存异常')
                if current['State'].get('Health', {}).get('Status') == 'healthy':
                    healthy = True
                    break
                time.sleep(3)
            require(healthy, '新 market-cap 健康检查超时（240s）')

            current = inspect(service['container'])
            validate_runtime(current, body)
            new_sources = sources(service['container'], list(expected.keys()))
            require(new_sources == expected,
                    f'新容器运行文件哈希错误：期望 {expected}，实际 {new_sources}')

            output = subprocess.run(
                ['docker', 'logs', '--since', current['State']['StartedAt'], service['container']],
                text=True, capture_output=True, timeout=30, check=True,
            )
            logs = output.stdout + '\n' + output.stderr
            require(not re.search(r'ModuleNotFoundError|permission denied|deadlock detected', logs, re.I),
                    '新 market-cap 日志出现阻断异常')

            # --- 37 候选消费探针（新 market-cap 容器内直接 HTTP 自身 8080） ---
            probe_result = run_probe(plan, service['container'], state)

            # --- HRS 身份前后不变守卫（本轮不得重启 HRS） ---
            hrs_after = inspect(hrs['consumer_container'])
            require(hrs_after['Id'] == hrs['consumer_id']
                    and hrs_after['State']['StartedAt'] == hrs['consumer_started_at'],
                    'HRS 消费者身份在发布期间发生变化（本轮不得重启 HRS）')
            write_private(state/'hrs-after.json',
                          dict(id=hrs_after['Id'], started_at=hrs_after['State']['StartedAt']))

            # --- protected 容器不变守卫 ---
            for name, (ident, started) in protected.items():
                live = inspect(name)
                require((live['Id'], live['State']['StartedAt']) == (ident, started),
                        f'保护实例 {name} 身份发生变化')

            require(inspect('trading_system-kline-monitor')['State']['Health']['Status'] == 'healthy',
                    'K 线监控不健康')

            audit_permissions(state, 'permission-after.json', manifest)

            # --- 退役登记 ---
            sys.path.insert(0, '/root/inspection')
            from inspection_container_inventory import lifecycle_entry, partition
            registry = ROOT/'.ops/container_retirements.json'
            with registry.with_suffix('.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                original = registry.read_bytes()
                value = json.loads(original)
                write_private(state/'retirement-before.json', value)
                retired = inspect(old['Id'])
                value['entries'].append(
                    lifecycle_entry(retired, successor=service['container'],
                                    lifecycle='retired', reason='ESP/AZTEC 两资产身份补齐发布已验证接替',
                                    evidence=str(state/'verified.json')))
                ids = run('docker', 'ps', '-aq').split()
                active, retired_now, issues = partition(json.loads(run('docker', 'inspect', *ids)), value)
                require(not issues, '退役登记核验失败')
                fd, tmp = tempfile.mkstemp(prefix='.cap-two-release-', dir=registry.parent)
                with os.fdopen(fd, 'w') as out:
                    json.dump(value, out, ensure_ascii=False, indent=2); out.flush(); os.fsync(out.fileno())
                os.replace(tmp, registry)

            write_private(state/'verified.json',
                          dict(source=source, deploy_id=deploy_id, run_id=run_id,
                               services=[dict(name=service['container'], image=image,
                                              new_id=current['Id'], started_at=current['State']['StartedAt'],
                                              files=new_sources, version=version,
                                              probe=probe_result)]))
            print(json.dumps(dict(source=source, deploy_id=deploy_id,
                                  new_id=current['Id'], evidence=str(state))))

        except BaseException:
            rollback_triggered = True
            # 显式状态机回滚：每步只动发生过的操作。pull/前失败时 staged_id=None、
            # old_stopped=False、renamed_old=False、swapped=False → 旧容器仍是
            # Running 原名，不得 stop/rename 生产
            failures: list[str] = []
            try:
                current = None
                try:
                    current = inspect(service['container'])
                except Exception:
                    pass

                if swapped:
                    # staged 已 rename 为原名；先停/改回 -failed-，旧容器从 old_name 改回原名
                    if current is not None and current['State']['Running']:
                        try:
                            run('docker', 'stop', '-t', '30', service['container'], timeout=60)
                        except Exception as exc:
                            failures.append(f'stop_new:{type(exc).__name__}')
                    try:
                        if current is not None and current['Name'] == '/' + service['container']:
                            run('docker', 'rename', service['container'], new_failed_name)
                    except Exception as exc:
                        failures.append(f'rename_new:{type(exc).__name__}')
                    try:
                        run('docker', 'rename', old_name, service['container'])
                        run('docker', 'update', '--restart=' + (old_restart_policy or 'on-failure'), old['Id'])
                        run('docker', 'start', service['container'])
                    except Exception as exc:
                        failures.append(f'restore_old:{type(exc).__name__}')
                elif renamed_old:
                    # 旧已 rename 但 staged 没 swap → 旧从 old_name 改回原名 + start；清候选
                    try:
                        run('docker', 'rename', old_name, service['container'])
                        run('docker', 'update', '--restart=' + (old_restart_policy or 'on-failure'), old['Id'])
                        run('docker', 'start', service['container'])
                    except Exception as exc:
                        failures.append(f'restore_old_no_swap:{type(exc).__name__}')
                    if staged_id is not None:
                        try:
                            run('docker', 'rm', '-f', staged_id)
                        except Exception as exc:
                            failures.append(f'rm_staged:{type(exc).__name__}')
                elif old_stopped:
                    # 旧已 stop 没 rename → 恢复 restart 并 start；清候选
                    try:
                        run('docker', 'update', '--restart=' + (old_restart_policy or 'on-failure'), old['Id'])
                        run('docker', 'start', old['Id'])
                    except Exception as exc:
                        failures.append(f'start_old:{type(exc).__name__}')
                    if staged_id is not None:
                        try:
                            run('docker', 'rm', '-f', staged_id)
                        except Exception as exc:
                            failures.append(f'rm_staged:{type(exc).__name__}')
                else:
                    # pull 前失败：旧容器 Running 原名 → 不碰生产；清候选
                    if staged_id is not None:
                        try:
                            run('docker', 'rm', '-f', staged_id)
                        except Exception as exc:
                            failures.append(f'rm_staged_premature:{type(exc).__name__}')

                # HRS 身份不变守卫
                hrs_final = inspect(hrs['consumer_container'])
                require((hrs_final['Id'], hrs_final['State']['StartedAt'])
                        == (hrs['consumer_id'], hrs['consumer_started_at']),
                        '回滚后 HRS 身份漂移（本轮不得重启 HRS）')
            except Exception as exc:
                failures.append(f'rollback_failed:{type(exc).__name__}:{exc}')
            write_private(state/'rollback.json', {'failures': failures})
            write_private(state/'blocked.json', {
                'reason': 'cap-two publish failed, rolled back to predecessor',
                'failures': failures,
                'state_machine': dict(staged_id=staged_id, old_stopped=old_stopped,
                                      renamed_old=renamed_old, swapped=swapped),
            })
            raise


if __name__ == '__main__':
    main()
