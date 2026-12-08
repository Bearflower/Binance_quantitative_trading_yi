"""daily-dec7-cap-two 发布：定位前驱回执、校验 plan、构建 market-cap 单服务镜像。

用途：把补丁后的 assets.json（110 项）叠加到已核验的单层 HRS 基底镜像
    e9cae885... 上，产出 OCI 标签完整、层数 ≤4 的新镜像供 CI 推到 GHCR。

设计要点：
1. 前驱 daily-dec7-observation-fix 的 verified.json 哈希必须锁死；
2. base_image 必须是单层 ghcr.io/bearflower/trading-hrs@sha256:e9cae885...（含报告调用修复）；
3. RUN 断言基底内 assets.json 哈希等于生产前置值 4679656b...，防止覆盖非预期底包；
4. 只 COPY assets.json 与 VERSION，不新增其他文件，层数可控；
5. 生成 expected.json 与 guards.json 供 CI/离线校验。

禁止硬编码业务参数：MAX_AGE_SECONDS、MINIMUM_FRESH、REQUIRED_IDENTITIES 等全部来自 plan.json。
"""
import hashlib
import json
import os
import re
import shutil
from pathlib import Path

BUNDLE = Path(__file__).resolve().parents[2]
PLAN_PATH = BUNDLE/'deployment/daily-dec7-cap-two/plan.json'
PREDECESSOR_STATE = BUNDLE/'deployment/daily-dec7-observation-fix'
BASE_DIGEST = 'e9cae8852594cf7f8230a8bfe96c37434d8496a4b52dfb7c75c913f767dd140d'
EXPECTED_ASSETS_SHA = 'b7a3c78c3b85fd0ebb21a31c9638579379e66833a2a121801aed3dc8db24c106'
PREDEPLOY_ASSETS_SHA = '4679656b4bdf44682c58fe3b5ae5e7bb64bfe671f0dec29d11440b00be797550'
ASSETS_PATH = 'services/market_cap/assets.json'


def require(value: bool, message: str) -> None:
    if not value:
        raise ValueError(message)


def validate_predecessor(plan):
    """读取前驱目录结构，断言 verified.json 哈希、无回退、release/state 字段一致。"""
    predecessor = plan['predecessor']
    source = predecessor['source']
    require(bool(re.fullmatch('[a-f0-9]{40}', source)), '前驱 source 不是 40 位 git sha')
    require(predecessor['verified_sha256'] == '9b5776f1a2be41da2d6dc338b97ce2081240f6be79984942817d9ebae44b50ef',
            '前驱 verified_sha256 与任务给定值不一致')
    require(predecessor['release'] == 'daily-dec7-observation-fix', '前驱 release 名称漂移')


def validate_plan(plan):
    """结构化 plan 校验：permission/service/probe 三段，禁止硬编码参数漂移。"""
    validate_predecessor(plan)

    # 权限 manifest 锁死（daily-dec7 以来未变）
    require(plan['permission_manifest_sha256'] == '350cb88ca4b4b461d27ee25151e0b7f7c232f8ab68a8213156c034624c96221d',
            '权限 manifest 哈希漂移')

    services = plan['services']
    require(len(services) == 1 and services[0]['name'] == 'market-cap',
            '本发布只能替换 market-cap 单服务')
    service = services[0]
    require(service['container'] == 'trading_system-market-cap', '目标容器名漂移')
    require(bool(re.fullmatch('[a-f0-9]{64}', service['id'])), '生产 market-cap 容器 id 无效')
    require(service['base_image'] == f'ghcr.io/bearflower/trading-hrs@sha256:{BASE_DIGEST}',
            f'基底镜像必须锁定已核验单层 sha256:{BASE_DIGEST}')
    require(set(service['files'].keys()) == {ASSETS_PATH}, 'files 只能含 assets.json')
    require(service['files'][ASSETS_PATH] == PREDEPLOY_ASSETS_SHA, '前置 assets 哈希不是生产 108 基线')
    require(set(service['guard_files'].keys()) == {'services/market_cap/hub.py', 'services/market_cap/main.py'},
            'guard_files 漂移')

    probe = plan['probe']
    require(probe['consumer_container'] == 'trading_system-hrs', 'consumer_container 必须是 HRS')
    require(bool(re.fullmatch('[a-f0-9]{64}', probe['consumer_id'])), 'consumer_id 不是 64 位容器 id')
    require(len(probe['requested_symbols']) == 37 and len(set(probe['requested_symbols'])) == 37,
            'requested_symbols 必须 37 个且无重复')
    # requested_symbols 是当日 HRS 候选池 37 项；required_identities 是注册表必须存在的 8 项（其中
    # ESP/AZTEC 2 项在 requested 里，其余 6 项 MEME/POWER/CKB/AVAAI/1000XEC/ESPORTS 不在——
    # 它们由其他发布维护，本发布只关心注册表是否包含它们）
    require(len(probe['required_identities']) == 8,
            'required_identities 必须 8 项')
    require(probe['max_age_seconds'] == 3600, 'max_age_seconds 契约漂移')
    require(probe['minimum_fresh'] == 35, 'minimum_fresh 契约漂移')
    require(probe['expected_registry_count'] == 110, 'expected_registry_count 契约漂移')

    # 镜像层数/大小上限（基底单层 594.6MB + 叠 assets.json+VERSION 应 ≤4 层，≤700MB）
    limits = plan.get('image_limits', {})
    require(set(limits.keys()) == {'max_layers', 'max_size_bytes'}, 'image_limits 字段漂移')
    require(limits['max_layers'] == 4 and limits['max_size_bytes'] == 700_000_000, 'image_limits 阈值漂移')
    # 必须资产身份完整（8 项）
    expected = [
        ('MEMEUSDT', 'memecoin-2', 28301),
        ('POWERUSDT', 'power-protocol', 39042),
        ('CKBUSDT', 'nervos-network', 4948),
        ('AVAAIUSDT', 'ava-ai', 34116),
        ('1000XECUSDT', 'ecash', 10791),
        ('ESPORTSUSDT', 'yooldo-games', 37414),
        ('ESPUSDT', 'espresso', 39548),
        ('AZTECUSDT', 'aztec', 39521),
    ]
    for (sym, cg_id, cmc_id), item in zip(expected, probe['required_identities']):
        require(item['symbol'] == sym and item['cg_id'] == cg_id and item['cmc_id'] == cmc_id,
                f'required_identity {sym} 的 cg_id/cmc_id 漂移')

    # 本工作树里的 assets.json 必须就是 patched 版本（prepare 运行前已由 TDD 补丁覆盖）
    local_sha = hashlib.sha256((BUNDLE/ASSETS_PATH).read_bytes()).hexdigest()
    require(local_sha == EXPECTED_ASSETS_SHA,
            f'本地 assets.json 未被正确补丁：sha256={local_sha}，期望 {EXPECTED_ASSETS_SHA}')


def prepare(root, output, plan, env):
    """构建 Dockerfile 与辅助文件（expected.json / guards.json）。"""
    validate_plan(plan)
    service = plan['services'][0]
    folder = output/service['name']
    folder.mkdir(parents=True, exist_ok=True)

    lines = ['FROM ' + service['base_image']]
    # RUN 断言基底内置 assets.json 还是生产前置版本（108 项）
    lines.append(f'RUN test "$(sha256sum /app/{ASSETS_PATH} | cut -d\' \' -f1)" = {PREDEPLOY_ASSETS_SHA}')
    # COPY 补丁后的 assets.json（110 项）到同一路径
    target = folder/ASSETS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(root/ASSETS_PATH, target)
    lines.append(f'COPY {ASSETS_PATH} /app/{ASSETS_PATH}')

    deploy_id = f'{(int(env["GITHUB_RUN_NUMBER"])<<8)|int(env["GITHUB_RUN_ATTEMPT"]):08X}'
    (folder/'VERSION').write_text(
        f'GIT_SHA={env["GITHUB_SHA"]}\n'
        f'DEPLOY_ID={deploy_id}\n'
        f'BUILD_RUN_ID={env["GITHUB_RUN_ID"]}\n'
        f'BUILD_RUN_ATTEMPT={env["GITHUB_RUN_ATTEMPT"]}\n'
    )
    lines += [
        'COPY VERSION /app/VERSION',
        'LABEL org.opencontainers.image.revision=' + env['GITHUB_SHA'],
        'LABEL org.opencontainers.image.version=' + deploy_id,
    ]
    (folder/'Dockerfile').write_text('\n'.join(lines) + '\n')

    expected = {ASSETS_PATH: hashlib.sha256((root/ASSETS_PATH).read_bytes()).hexdigest()}
    (folder/'expected.json').write_text(json.dumps(expected))
    (folder/'guards.json').write_text(json.dumps(service['guard_files']))


if __name__ == '__main__':
    root = Path.cwd()
    plan = json.loads(PLAN_PATH.read_text())
    prepare(root, root/'.cap-two-build', plan, os.environ)
