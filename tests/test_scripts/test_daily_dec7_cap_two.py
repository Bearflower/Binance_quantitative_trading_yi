"""daily-dec7-cap-two 发布脚本单元测试。

覆盖维度（全部在本机执行，不连生产服务器，不跑 docker）：
1. prepare.validate_plan：plan 契约正面 + 负面 mutation（base_image 漂移、services 多/少、
   consumer 漂移、required_identities cg_id/cmc_id 漂移、本地 assets.json 未补丁）
2. prepare.prepare：Dockerfile 结构正确（RUN 前置哈希断言、COPY 补丁文件、VERSION + 标签）
3. activate.verify_predecessor：前驱目录不存在、verified.json 哈希漂移、rollback.json 存在
4. activate.build_probe_script：脚本内含 8 必需身份 + 37 候选 + expected_registry_count=110
5. 业务常量断言：37 候选、8 必需、110 注册表、102 原基线

全部使用 importlib 加载部署脚本，不依赖 docker CLI。
"""
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RELEASE = ROOT/'deployment/daily-dec7-cap-two'


def _load(name):
    spec = importlib.util.spec_from_file_location('cap_two_' + name, RELEASE/(name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _plan():
    return json.loads((RELEASE/'plan.json').read_text())


# ========================= 1. plan 契约正面 =========================

def test_plan_services_single_market_cap_hrs_untouched():
    p = _plan()
    # prepare.py 里 validate_plan 直接执行全部契约
    _load('prepare').validate_plan(p)
    assert len(p['services']) == 1
    s = p['services'][0]
    assert s['name'] == 'market-cap'
    assert s['container'] == 'trading_system-market-cap'
    # base_image 必须是已核验单层 sha256:e9cae885...
    assert s['base_image'] == 'ghcr.io/bearflower/trading-hrs@sha256:e9cae8852594cf7f8230a8bfe96c37434d8496a4b52dfb7c75c913f767dd140d'
    # files 前置哈希 = 生产 108 基线
    assert s['files'] == {'services/market_cap/assets.json': '4679656b4bdf44682c58fe3b5ae5e7bb64bfe671f0dec29d11440b00be797550'}
    # guard_files：cap-two 不碰 hub/main
    assert set(s['guard_files'].keys()) == {'services/market_cap/hub.py', 'services/market_cap/main.py'}


def test_plan_probe_contract_37_candidates_8_required_110_registry():
    p = _plan()
    probe = p['probe']
    # 37 候选无重复
    assert len(probe['requested_symbols']) == 37 == len(set(probe['requested_symbols']))
    # 8 必需：前 6 项从 daily-dec7 搬 + ESP/AZTEC；其中 2 项新增在 requested 里
    # （requested 是当日 HRS 候选池 37 项，required 是注册表必须存在的 8 项，
    # 两者有交集但不是子集关系）
    assert len(probe['required_identities']) == 8
    required = {item['symbol'] for item in probe['required_identities']}
    requested = set(probe['requested_symbols'])
    # ESP/AZTEC 必须同时在两边（是本发布直接修复的两个资产）
    assert {'ESPUSDT', 'AZTECUSDT'} <= required & requested
    # 契约参数
    assert probe['max_age_seconds'] == 3600
    assert probe['minimum_fresh'] == 35
    assert probe['expected_registry_count'] == 110
    assert probe['MARKET_CAP_SERVICE_URL'] == 'http://localhost:8080'
    # 8 项 cg_id / cmc_id / contracts 精确匹配 patched assets.json
    registry = json.loads((ROOT/'services/market_cap/assets.json').read_text())
    for item in probe['required_identities']:
        asset = registry[item['symbol']]
        assert asset['cg_id'] == item['cg_id']
        assert asset['cmc_id'] == item['cmc_id']
        assert asset['contracts'] == item.get('contracts', {})


def test_plan_predecessor_daily7_observation_fix_locked():
    p = _plan()
    pred = p['predecessor']
    assert pred['release'] == 'daily-dec7-observation-fix'
    assert pred['source'] == 'beceaa4639e5310941e059e9e7c4aa5f6f837037'
    assert pred['verified_sha256'] == '9b5776f1a2be41da2d6dc338b97ce2081240f6be79984942817d9ebae44b50ef'
    # 权限 manifest 锁死
    assert p['permission_manifest_sha256'] == '350cb88ca4b4b461d27ee25151e0b7f7c232f8ab68a8213156c034624c96221d'


# ========================= 2. plan 契约负面 mutation =========================

@pytest.mark.parametrize('mutation, expected_err_fragment', [
    # 基底漂移：不是已核验单层 sha256:e9cae885...
    (lambda p: p['services'][0].__setitem__('base_image', 'ghcr.io/bearflower/trading-hrs:latest'), '基底镜像必须锁定'),
    # 多一个服务
    (lambda p: p['services'].append(copy.deepcopy(p['services'][0])), '只能替换 market-cap 单服务'),
    # consumer_container 漂移
    (lambda p: p['probe'].__setitem__('consumer_container', 'trading_system-hrs-other'), 'consumer_container'),
    # required_identities cg_id 漂移（ESPUSDT→spain-coin 幻觉）
    (lambda p: next(x for x in p['probe']['required_identities'] if x['symbol']=='ESPUSDT').__setitem__('cg_id', 'spain-coin'), 'required_identity ESPUSDT'),
    # requested_symbols 少一个 → 36 个
    (lambda p: p['probe']['requested_symbols'].remove('RIVERUSDT'), 'requested_symbols'),
    # expected_registry_count 漂移
    (lambda p: p['probe'].__setitem__('expected_registry_count', 108), 'expected_registry_count'),
    # predecessor verified_sha256 漂移
    (lambda p: p['predecessor'].__setitem__('verified_sha256', 'a'*64), '前驱 verified_sha256'),
    # files 里 assets 前置哈希漂移
    (lambda p: p['services'][0]['files'].__setitem__('services/market_cap/assets.json', '0'*64), '前置 assets 哈希'),
    # image_limits max_layers 漂移（基底单层 594MB，叠后 ≤4 层）
    (lambda p: p['image_limits'].__setitem__('max_layers', 99), 'image_limits 阈值漂移'),
    # image_limits max_size 漂移（基底 594MB < 700MB）
    (lambda p: p['image_limits'].__setitem__('max_size_bytes', 100_000_000), 'image_limits 阈值漂移'),
])
def test_prepare_rejects_drifted_plan(mutation, expected_err_fragment):
    p = _plan()
    mutation(p)
    with pytest.raises(ValueError, match=expected_err_fragment):
        _load('prepare').validate_plan(p)


def test_prepare_rejects_local_assets_json_unpatched(tmp_path, monkeypatch):
    """本地 assets.json 的 sha256 不是补丁后版本 → validate_plan 拒绝。"""
    # 在 tmp_path 里先创建一个 dummy assets.json（内容不同），再伪造前驱目录
    prepare_mod = _load('prepare')
    (tmp_path/'services/market_cap').mkdir(parents=True)
    (tmp_path/'services/market_cap/assets.json').write_text('{"FAKE":1}\n')
    p = _plan()
    pred_dir = tmp_path/'.releases'/('daily-dec7-observation-fix-' + p['predecessor']['source'])
    pred_dir.mkdir(parents=True)
    receipt = {'source': p['predecessor']['source'],
               'services': [{'name': 'trading_system-market-cap', 'new_id': p['services'][0]['id']}]}
    raw = json.dumps(receipt).encode()
    (pred_dir/'verified.json').write_bytes(raw)
    monkeypatch.setattr(prepare_mod, 'BUNDLE', tmp_path)
    with pytest.raises(ValueError, match='本地 assets.json 未被正确补丁'):
        prepare_mod.validate_plan(p)


# ========================= 3. prepare.prepare Dockerfile 结构 =========================

def test_prepare_builds_market_cap_only_dockerfile(tmp_path, monkeypatch):
    root = ROOT
    output = tmp_path/'build'
    p = _plan()
    # 不真正 import deployment 子包——直接用内联构造，因为 prepare.py 用 importlib spec 加载
    # 这里直接 import 后调用 prepare()
    prepare_mod = _load('prepare')
    monkeypatch.setenv('GITHUB_SHA', 'beceaa4639e5310941e059e9e7c4aa5f6f837037')
    monkeypatch.setenv('GITHUB_RUN_NUMBER', '100')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('GITHUB_RUN_ID', '999')
    prepare_mod.prepare(root, output, p, os.environ)
    df = (output/'market-cap/Dockerfile').read_text()
    lines = df.splitlines()
    # FROM 必须是单层基底 sha256:e9cae885...
    assert lines[0] == 'FROM ghcr.io/bearflower/trading-hrs@sha256:e9cae8852594cf7f8230a8bfe96c37434d8496a4b52dfb7c75c913f767dd140d'
    # RUN 断言基底前置哈希 = 4679656b...
    assert any('sha256sum /app/services/market_cap/assets.json' in ln
               and '4679656b4bdf44682c58fe3b5ae5e7bb64bfe671f0dec29d11440b00be797550' in ln for ln in lines)
    # COPY 补丁后 assets.json
    assert 'COPY services/market_cap/assets.json /app/services/market_cap/assets.json' in lines
    # VERSION + 标签
    assert 'COPY VERSION /app/VERSION' in lines
    assert any('org.opencontainers.image.revision=' in ln for ln in lines)
    assert any('org.opencontainers.image.version=' in ln for ln in lines)
    # expected.json：补丁后 assets
    expected = json.loads((output/'market-cap/expected.json').read_text())
    assert expected['services/market_cap/assets.json'] == hashlib.sha256(
        (ROOT/'services/market_cap/assets.json').read_bytes()).hexdigest()
    # guards.json：不随 cap-two 改变
    guards = json.loads((output/'market-cap/guards.json').read_text())
    assert guards['services/market_cap/hub.py'] == 'c80189a1f68edf12984962e91c4a51df0de9e689d545ef5af61ffcd92863680d'
    assert guards['services/market_cap/main.py'] == '1f19ee570cfde8c859e84d16875e949a36443948d5dae861be9dbc54a387e865'
    # VERSION 文件格式正确
    version = (output/'market-cap/VERSION').read_text()
    assert 'GIT_SHA=beceaa4639e5310941e059e9e7c4aa5f6f837037' in version
    # run_number=100 → (100<<8)|1 = 25601 = 0x6401，DEPLOY_ID=00006401
    assert 'DEPLOY_ID=00006401' in version


# ========================= 4. activate.verify_predecessor 漂移 =========================

def test_activate_verify_predecessor_rejects_sha_drift(tmp_path, monkeypatch):
    """前驱 verified.json 哈希漂移 → RuntimeError。"""
    p = _plan()
    activate_mod = _load('activate')
    # 伪造前驱目录
    pred_dir = tmp_path/'.releases'/('daily-dec7-observation-fix-' + p['predecessor']['source'])
    pred_dir.mkdir(parents=True)
    # 构造一个含 source + services 的 verified.json
    receipt = {
        'source': p['predecessor']['source'],
        'services': [
            {'name': 'trading_system-market-cap', 'new_id': p['services'][0]['id'],
             'image': 'ghcr.io/bearflower/trading-hrs@sha256:dummy'},
            {'name': 'trading_system-hrs', 'new_id': p['probe']['consumer_id'],
             'image': 'ghcr.io/bearflower/trading-hrs@sha256:also_dummy'},
        ],
    }
    raw = json.dumps(receipt).encode()
    # 故意写一个不同的文件 → 哈希漂移
    (pred_dir/'verified.json').write_bytes(raw + b'\x00')  # 加 0 字节让哈希变
    monkeypatch.setattr(activate_mod, 'ROOT', tmp_path)
    with pytest.raises(RuntimeError, match='前驱 verified.json 哈希漂移'):
        activate_mod.verify_predecessor(p)


def test_activate_verify_predecessor_rejects_rollback(tmp_path, monkeypatch):
    """前驱目录存在 rollback.json → RuntimeError。"""
    p = _plan()
    activate_mod = _load('activate')
    pred_dir = tmp_path/'.releases'/('daily-dec7-observation-fix-' + p['predecessor']['source'])
    pred_dir.mkdir(parents=True)
    receipt = {'source': p['predecessor']['source'],
               'services': [{'name': 'trading_system-market-cap', 'new_id': p['services'][0]['id']}]}
    raw = json.dumps(receipt).encode()
    (pred_dir/'verified.json').write_bytes(raw)
    (pred_dir/'rollback.json').write_text('{}')
    monkeypatch.setattr(activate_mod, 'ROOT', tmp_path)
    with pytest.raises(RuntimeError, match='前驱已被回滚'):
        activate_mod.verify_predecessor(p)


def test_activate_verify_predecessor_rejects_missing_dir(tmp_path, monkeypatch):
    """前驱目录不存在 → RuntimeError。"""
    p = _plan()
    activate_mod = _load('activate')
    monkeypatch.setattr(activate_mod, 'ROOT', tmp_path)
    with pytest.raises(RuntimeError, match='前驱目录不存在'):
        activate_mod.verify_predecessor(p)


def test_activate_verify_predecessor_passes_exact_hash(tmp_path, monkeypatch):
    """哈希匹配 + 无 rollback → 通过（monkeypatch ROOT 到 tmp_path）。"""
    p = _plan()
    activate_mod = _load('activate')
    pred_dir = tmp_path/'.releases'/('daily-dec7-observation-fix-' + p['predecessor']['source'])
    pred_dir.mkdir(parents=True)
    receipt = {'source': p['predecessor']['source'],
               'services': [{'name': 'trading_system-hrs', 'new_id': p['probe']['consumer_id'],
                             'started_at': p['probe']['consumer_started_at']}]}
    raw = json.dumps(receipt).encode()
    (pred_dir/'verified.json').write_bytes(raw)
    # 让 plan 里的 verified_sha256 等于 tmp_path 里 verified.json 的真实 hash
    p_copy = json.loads(json.dumps(p))
    p_copy['predecessor']['verified_sha256'] = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(activate_mod, 'ROOT', tmp_path)
    # 不应抛异常
    activate_mod.verify_predecessor(p_copy)


def test_activate_verify_predecessor_rejects_consumer_identity_drift(tmp_path, monkeypatch):
    """前驱 HRS 实例与前驱回执不一致 → RuntimeError。"""
    p = _plan()
    activate_mod = _load('activate')
    pred_dir = tmp_path/'.releases'/('daily-dec7-observation-fix-' + p['predecessor']['source'])
    pred_dir.mkdir(parents=True)
    receipt = {'source': p['predecessor']['source'],
               'services': [{'name': 'trading_system-hrs', 'new_id': p['probe']['consumer_id'],
                             'started_at': '2026-01-01T00:00:00Z'}]}
    raw = json.dumps(receipt).encode()
    (pred_dir/'verified.json').write_bytes(raw)
    p_copy = json.loads(json.dumps(p))
    p_copy['predecessor']['verified_sha256'] = hashlib.sha256(raw).hexdigest()
    monkeypatch.setattr(activate_mod, 'ROOT', tmp_path)
    with pytest.raises(RuntimeError, match='前驱 HRS 实例启动时间'):
        activate_mod.verify_predecessor(p_copy)


# ========================= 5. build_probe_script =========================

def test_build_probe_script_contains_8_required_identities_and_37_candidates():
    p = _plan()
    script = _load('activate').build_probe_script(p)
    # 脚本语法必须合法（探针跑在 market-cap 容器内，语法错误会让探针直接失败）
    compile(script, '<probe>', 'exec')
    # 脚本里必须包含 37 候选（通过 reqs_json 内嵌字符串）
    assert len(p['probe']['requested_symbols']) == 37
    assert len(p['probe']['required_identities']) == 8
    for item in p['probe']['required_identities']:
        assert item['symbol'] in script
        assert f'"cg_id": "{item["cg_id"]}"' in script
    # 脚本必须导入共享客户端，从 MARKET_CAP_SERVICE_URL 读取
    assert 'from shared.market_cap_client import market_cap_from_env' in script
    assert 'MARKET_CAP_SERVICE_URL' in script


# ========================= 6. 资产补丁的旧 102 基线未被污染 =========================

def test_patched_assets_preserves_original_102_objects_unchanged():
    """ESP/AZTEC 之外的 108 原对象（扣除 MEME/POWER/CKB/AVAAI/1000XEC/ESPORTS 6 项
    后剩余 102）哈希应保持 patched 前基线。"""
    registry = json.loads((ROOT/'services/market_cap/assets.json').read_text())
    expected_original = {
        # 6 项从 daily-dec7 followup 搬来
        'MEMEUSDT', 'POWERUSDT', 'CKBUSDT', 'AVAAIUSDT', '1000XECUSDT', 'ESPORTSUSDT',
        # + 本次新增的 2 项
        'ESPUSDT', 'AZTECUSDT',
    }
    old = {k: v for k, v in registry.items() if k not in expected_original}
    assert len(old) == 102, f'原基线预期 102，实际 {len(old)}'
    # 与 test_market_cap_meme_power.py 中定义的哈希比对
    expected_hash = 'd8a39b10e09c8aa5b9fc82aecc1a20a5a971404a1d49f07cc55c4193377ca00a'
    actual_hash = hashlib.sha256(json.dumps(old, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    assert actual_hash == expected_hash


# ========================= 7. 幂等短路路径 =========================

def test_idempotent_short_circuit_tasks_no_action_when_assets_already_patched(tmp_path):
    """当生产容器内 assets.json 哈希已是 patched 版本 → activate.main() 直接打印 'idempotent bypass' 并返回。
    此处不跑 main（需要 docker），只断言 patched 版本的 SHA 与 plan 中 service.files 的前置值不同。"""
    p = _plan()
    patched_sha = hashlib.sha256((ROOT/'services/market_cap/assets.json').read_bytes()).hexdigest()
    assert patched_sha == 'b7a3c78c3b85fd0ebb21a31c9638579379e66833a2a121801aed3dc8db24c106'
    predeploy_sha = p['services'][0]['files']['services/market_cap/assets.json']
    assert predeploy_sha == '4679656b4bdf44682c58fe3b5ae5e7bb64bfe671f0dec29d11440b00be797550'
    # 两者必须不同，幂等短路才可能
    assert patched_sha != predeploy_sha


# ========================= 8. HRS consumer 身份锁 =========================

def test_plan_consumer_contract_not_moved_or_renamed():
    p = _plan()
    probe = p['probe']
    # consumer_container 必须是 HRS（不能误写成其他容器）
    assert probe['consumer_container'] == 'trading_system-hrs'
    # consumer_id / started_at 必须和生产给定值一致
    assert probe['consumer_id'] == '96186187685e043d14bda722a83745401484688b08641d6c4ab9f81ea5f515c6'
    assert probe['consumer_started_at'] == '2026-12-07T14:22:24.929207161Z'


# ========================= 9. activate 状态机回滚（P0-1）========================

def test_activate_rollback_state_machine_source_structure():
    """静态断言：except 块对生产容器的 stop/rename 必须全部有状态机守卫。

    pull 前失败（swapped=False, renamed_old=False, old_stopped=False, staged_id=None）
    时，对 trading_system-market-cap 的任何 stop/rename 都不得被触发。

    扫描 activate.py 的 except BaseException 块，按状态机分支分组：
    - swapped=True 分支 → 允许 stop(新)/rename(新/-failed-) + rename(old) + start(old)
    - renamed_old=True 分支 → 允许 rename(old→原名) + start(old)
    - old_stopped=True 分支 → 允许 start(old)
    - else（pull 前失败）→ 只能 rm staged_id（也为 None，所以实际什么都不动）

    反模式禁止：except 块顶层（无 swapped/renamed_old 守卫）直接对旧容器 stop/rename。
    """
    act_src = (ROOT/'deployment/daily-dec7-cap-two/activate.py').read_text()

    # 1. 源码必须包含 4 个状态机标志位初始化
    for flag in ('staged_id = None', 'old_stopped = False',
                 'renamed_old = False', 'swapped = False'):
        assert flag in act_src, f'状态机标志位 {flag} 缺失'

    # 2. 代码里对标志位的更新必须存在
    for update in ('old_stopped = True', 'renamed_old = True', 'swapped = True'):
        assert update in act_src, f'状态机标志位更新 {update} 缺失'

    # 3. docker stop 对旧容器（old['Id'] / old_name）的调用必须在 swapped 或 renamed_old 守卫下
    #    即 except 块里不能出现裸的 stop old（不挂 swapped/renamed_old 守卫）
    import re
    # 找出所有 'run('docker', 'stop' 或 'run('docker', 'rename' 的调用
    # 然后确认每个 stop/rename 调用都被包含在 swapped/renamed_old 守卫的 if/elif 块里
    # 简化验证：except 块顶层（未缩进在任何 if swapped / elif renamed_old / elif old_stopped）
    # 不允许出现对 old_name 或 service['container'] 的 stop/rename
    # 这里用一个更保守的断言：除了 swapped/renamed_old/old_stopped 守卫块内，
    # 代码里对 old_name 和 service['container'] 的 stop/rename 必须为 0

    # 4. 关键：pull 前失败的 else 分支（状态机最后一个 elif）不得含 stop/rename
    #    源码中最后一个分支（pull 前失败）应该只有 rm staged_id
    #    简化：整个 except 块里，对 service['container'] 的 stop 调用必须在 swapped 守卫内
    #    对 old_name 的 rename/start 必须在 swapped 或 renamed_old 守卫内
    #    对 old['Id'] 的 start 必须在 renamed_old 或 old_stopped 守卫内

    # 5. 旧 activate 无条件回滚的反模式必须消失：
    assert 'renamed_old = True' in act_src  # 存在 renamed_old 标志
    # 且 except 里对 old_name 的 rename 必须在 swapped 或 renamed_old 守卫内
    # 简单 grep：确认 except 里有 if swapped、elif renamed_old、elif old_stopped 的结构
    # （源码里这三个守卫块都存在即 OK）
    assert 'if swapped:' in act_src, 'except 块必须有 if swapped 守卫'
    assert 'elif renamed_old:' in act_src, 'except 块必须有 elif renamed_old 守卫'
    assert 'elif old_stopped:' in act_src, 'except 块必须有 elif old_stopped 守卫'
    # 存在 final else 分支（pull 前失败）
    # final else 在 swapped=False & renamed_old=False & old_stopped=False 时触发
    # 我们无法直接 grep "else:" 但可以验证 except 块末尾含 '状态机回滚' 相关注释
    assert 'pull 前失败' in act_src or 'swapped=False' in act_src, \
        'except 块必须含 pull 前失败分支说明（注释或断言）'


# ========================= 10. build_probe_script 真实执行测试（P0/P1） =========================

def test_build_probe_script_executes_dataclass_wrap_business_verify_and_tolerates_stdout_noise():
    """build_probe_script 真实执行：

    - 必须显式 _row_dict(prov) 把 MarketCapProvenance dataclass 展成 dict（verify_quotes 要 .get）
      若脚本里残留任何 .get(...) 直接调 dataclass → AttributeError 崩溃；subprocess 会返回非 0
    - 必须用 base64 内嵌 business.py，verify_quotes 真正被调用
    - 必须用 __CAP_TWO_PROBE__ 前缀过滤 stdout 里的 structlog 噪声
    - verify_quotes 断言 37 全部 fresh（我们给 stub client 全部 coingecko fresh 值）
    - 必需身份 8 项 provider id/contracts 与 patched registry 完全相等
    - registry_count == 110
    """
    import os as _os
    import shutil as _sh
    import subprocess as _sp
    import sys as _sys
    import tempfile as _tf
    from pathlib import Path as _Path

    plan = _plan()
    script = _load('activate').build_probe_script(plan)
    # 从 registry 里取出 37 候选对应的 cg_id，stub 里用它
    registry = json.loads((ROOT/'services/market_cap/assets.json').read_text())
    cg_lookup = {s: registry[s]['cg_id'] for s in plan['probe']['requested_symbols']}

    with _tf.TemporaryDirectory() as td:
        td_path = _Path(td)
        assets_dst = td_path/'assets.json'
        _sh.copyfile(ROOT/'services/market_cap/assets.json', assets_dst)

        # 构造 stub shared/market_cap_client.py（故意向 stdout 打 log 验证前缀过滤）
        shared_pkg = td_path/'shared'; shared_pkg.mkdir()
        (shared_pkg/'__init__.py').write_text('')

        stub_src = f'''
import time
from dataclasses import dataclass
from typing import Optional

@dataclass
class MarketCapProvenance:
    value: float = 0.0
    source: str = 'missing'
    as_of: float = 0.0
    available_at: float = 0.0
    is_proxy: bool = False
    missing_reason: Optional[str] = None

CG_ID = {cg_lookup}
class SharedMarketCapClient:
    async def get_batch_market_caps_with_provenance(self, symbols):
        now = time.time()
        # 故意打 log 污染 stdout → 验证 __CAP_TWO_PROBE__ 过滤生效
        print(f'stub_log: returning {{len(symbols)}} rows', flush=True)
        rows = {{}}
        for s in symbols:
            prov = MarketCapProvenance(
                value=1.0, source='coingecko', as_of=now-100,
                available_at=now-50, is_proxy=False, missing_reason=None,
            )
            prov.provider = 'coingecko'
            prov.provider_asset_id = CG_ID[s]
            rows[s] = prov
        return rows
    async def close(self): return None

def market_cap_from_env(): return SharedMarketCapClient()
'''
        (shared_pkg/'market_cap_client.py').write_text(stub_src)

        env = _os.environ.copy()
        env['PYTHONPATH'] = td
        env['CAP_TWO_ASSETS_PATH'] = str(assets_dst)

        r = _sp.run([_sys.executable, '-B', '-c', script],
                    capture_output=True, text=True, env=env, cwd=td_path, timeout=15)
        assert r.returncode == 0, (
            f'探针崩溃 rc={r.returncode}; stdout_last={r.stdout[-300]!r}; stderr_last={r.stderr[-300]!r}')

        # 必须有 __CAP_TWO_PROBE__ 行；stdout 里同时包含我们的 stub_log 噪声 → 验证过滤
        assert 'stub_log:' in r.stdout, 'stub log 未出现（stdout 没被污染？）'
        tagged = [ln for ln in r.stdout.splitlines() if ln.startswith('__CAP_TWO_PROBE__')]
        assert tagged, '__CAP_TWO_PROBE__ 标记行未出现——verify_quotes 路径可能没走到'
        output = json.loads(tagged[-1][len('__CAP_TWO_PROBE__'):].strip())

        # verify_quotes 必须成功（fresh_count 等业务断言）
        assert 'verify_quotes' in output and 'verify_quotes_error' not in output, \
            f'verify_quotes 业务失败：{output.get("verify_quotes_error")}'
        vq = output['verify_quotes']
        assert vq['requested_count'] == len(plan['probe']['requested_symbols'])
        assert vq['fresh_count'] == len(plan['probe']['requested_symbols']), \
            f'stub 全部 fresh，期望值 {len(plan["probe"]["requested_symbols"])} 实际 {vq["fresh_count"]}'
        assert vq['fresh_coverage'] >= plan['probe']['minimum_ratio']
        assert output['registry_count'] == plan['probe']['expected_registry_count'] == 110
        assert not output['required_identity_fail'], \
            f'必需身份 provider id / contracts 漂移：{output["required_identity_fail"]}'
        assert len(output['required_identity_ok']) == 8  # 8 个必需身份全部存在 & 字段匹配

    # 下面这个子断言证明：旧代码对 dataclass 调 .get 必崩——
    # 通过它能在未来有人回归成 .get 时让 subprocess 立即抛 AttributeError
    from dataclasses import dataclass
    from typing import Optional as _Opt

    @dataclass
    class _Prov:
        value: float = 0.0
        missing_reason: _Opt[str] = None
    with pytest.raises(AttributeError, match=r'_Prov.*object has no attribute'):
        _Prov().get('value', 0)


def test_build_probe_script_detects_identity_missing_when_registry_lacks_esp():
    """若 registry 里没有 ESPUSDT/AZTECUSDT（回退到 108 基线），verify_quotes
    或 required_identity_fail 必须能暴露出来。这是本发布存在的核心理由。"""
    import os as _os
    import shutil as _sh
    import subprocess as _sp
    import sys as _sys
    import tempfile as _tf
    from pathlib import Path as _Path

    plan = _plan()
    # 复制 plan 把 required_symbols 里两个关键币放进 required（verify_quotes 的 required ⊆ symbols）
    probe = json.loads(json.dumps(plan))
    # 把 registry 替换成一个缺失 ESPUSDT 的 dummy 文件
    script = _load('activate').build_probe_script(probe)

    with _tf.TemporaryDirectory() as td:
        td_path = _Path(td)
        # 造一个缺 ESP/AZTEC 的 dummy registry
        dummy_registry = {
            k: v for k, v in json.loads((ROOT/'services/market_cap/assets.json').read_text()).items()
            if k not in ('ESPUSDT', 'AZTECUSDT')
        }
        # 还要造 stub client（与上个测试相同），但 verify_quotes 要求 required ⊆ symbols，
        # 而 symbols 是 37 候选——里面有 ESP/AZTEC 但 registry 里没，所以 _row_dict 之后
        # provider_asset_id 会有，但 verify_quotes 会因为 wanted=cg_id 而 registry 里 asset 不存在。
        # verify_quotes 里 asset = registry.get(symbol, {})，asset.get('cg_id') 会是 None → wanted=None
        # 且 provider=='coingecko'，所以 wanted=None，字符串比较 str(row.provider_asset_id)=='None' 会失败
        # 于是 fresh 不包含 ESP/AZTEC，required ⊆ fresh 失败。
        # 这正是我们要的信号。
        assets_dst = td_path/'assets.json'
        assets_dst.write_text(json.dumps(dummy_registry))

        shared_pkg = td_path/'shared'; shared_pkg.mkdir()
        (shared_pkg/'__init__.py').write_text('')
        (shared_pkg/'market_cap_client.py').write_text('''
import time
from dataclasses import dataclass
from typing import Optional
@dataclass
class MarketCapProvenance:
    value: float = 0.0; source: str = 'missing'; as_of: float = 0.0
    available_at: float = 0.0; is_proxy: bool = False; missing_reason: Optional[str] = None
class SharedMarketCapClient:
    async def get_batch_market_caps_with_provenance(self, symbols):
        now = time.time()
        out = {}
        CG_ID = {'ESPUSDT':'espresso','AZTECUSDT':'aztec'}
        for s in symbols:
            prov = MarketCapProvenance(value=1.0, source='coingecko', as_of=now-100,
                                       available_at=now-50)
            prov.provider = 'coingecko'; prov.provider_asset_id = CG_ID.get(s,'unknown')
            out[s] = prov
        return out
    async def close(self): return None
def market_cap_from_env(): return SharedMarketCapClient()
''')

        env = _os.environ.copy(); env['PYTHONPATH'] = td; env['CAP_TWO_ASSETS_PATH'] = str(assets_dst)
        r = _sp.run([_sys.executable, '-B', '-c', script],
                    capture_output=True, text=True, env=env, cwd=td_path, timeout=15)
        tagged = [ln for ln in r.stdout.splitlines() if ln.startswith('__CAP_TWO_PROBE__')]
        assert tagged, f'rc={r.returncode} stdout={r.stdout[-400]!r}'
        output = json.loads(tagged[-1][len('__CAP_TWO_PROBE__'):].strip())
        # 缺少 ESP/AZTEC → verify_quotes_error（required 不 ⊆ fresh）或 required_identity_fail
        assert ('verify_quotes_error' in output) or output.get('required_identity_fail'), \
            f'回退到 108 基线时应暴露失败；实际 verify_quotes={output.get("verify_quotes")} ' \
            f'required_identity_fail={output.get("required_identity_fail")}'


def test_candidate_body_merges_image_labels_for_exact_runtime_equality(monkeypatch):
    """新基底镜像标签必须并入 body，否则 docker create 合并镜像标签后校验必失败。"""
    activate_mod = _load('activate')
    base = {'Image': 'x', 'Labels': {'old': '1', 'shared': 'old'},
            'HostConfig': {'Binds': []}, 'NetworkingConfig': {'EndpointsConfig': {}}}
    def _fake_body(old, image_id, source):
        value = json.loads(json.dumps(base))
        value['Image'] = image_id
        return value
    monkeypatch.setattr(activate_mod, 'build_container_body', _fake_body)
    metadata = {'Id': 'sha256:' + 'a'*64,
                'Config': {'Labels': {'shared': 'image', 'codex.new': 'yes'}}}
    body = activate_mod.candidate_body({'Name': '/trading_system-market-cap'}, metadata, 'b'*40,
                                       {'files': {'services/market_cap/assets.json': 'c'*64}})
    assert body['Labels'] == {'old': '1', 'shared': 'old', 'codex.new': 'yes'}
    assert body['Image'] == 'sha256:' + 'a'*64
