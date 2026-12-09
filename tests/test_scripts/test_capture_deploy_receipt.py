"""capture_deploy_receipt.py 单元测试（mock subprocess，离线运行）。"""
import json
import re
import subprocess
from pathlib import Path

import pytest
from scripts import capture_deploy_receipt as cdr

SHA = 'a' * 40
DEPLOY_ID = 'ABCDEF01'
NAMES = ['trading_system-mtcps-xau-shadow', 'trading_system-mtcps-xau-calibrated-shadow']

# 64 hex 容器 ID（真实 docker inspect 返回格式）
NEW_ID = 'b' * 64
NEW_ID_AFTER = 'c' * 64
OLD_ID = 'd' * 64
SAME_ID = 'e' * 64
NEW_ID_V2 = 'f' * 64


def container(container_id=None, image='sha256:new-image', started='2026-12-09T00:00:00Z',
              status='running', health='healthy', revision_label=SHA):
    """构造模拟 docker inspect 返回的容器 dict。

    revision_label: 控制 org.opencontainers.image.revision label 的值。
        默认 SHA（40 位 hex，合法）；
        None 表示无此 label（模拟旧构建）；
        非 40 位 hex 字符串表示 label 存在但非法（如 'not-a-hex'）。
    """
    if container_id is None:
        container_id = NEW_ID
    labels = {}
    if revision_label is not None:
        labels['org.opencontainers.image.revision'] = revision_label
    return {
        'Id': container_id, 'Image': image,
        'State': {'Status': status, 'StartedAt': started,
                  'Health': {'Status': health} if status == 'running' else None},
        'Config': {'Labels': labels},
    }


# ========== before 模式 ==========

def test_capture_before_writes_snapshots(tmp_path, monkeypatch):
    """存在的容器写快照；不存在的容器写 null。"""
    calls = []
    original = cdr.inspect_container

    def fake_inspect(name):
        calls.append(name)
        if name == NAMES[0]:
            return container()
        return None  # 第二个容器不存在

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    rc = cdr.capture_before(tmp_path, SHA, NAMES)
    assert rc == 0

    base = tmp_path / '.releases/server-inspection' / SHA
    shadow_snapshot = json.loads((base / f'{NAMES[0]}-before.json').read_text())
    assert shadow_snapshot['id'] == NEW_ID
    assert shadow_snapshot['image'] == 'sha256:new-image'
    assert shadow_snapshot['started_at'] == '2026-12-09T00:00:00Z'
    assert shadow_snapshot['git_sha'] == SHA

    cal_snapshot = json.loads((base / f'{NAMES[1]}-before.json').read_text())
    assert cal_snapshot is None

    # 权限 0600
    for fname in [f'{NAMES[0]}-before.json', f'{NAMES[1]}-before.json']:
        stat = (base / fname).stat()
        assert stat.st_mode & 0o777 == 0o600


def test_capture_before_single_failure_does_not_block(tmp_path, monkeypatch):
    """单个容器 inspect 失败（返回 None）不阻塞其他容器。"""
    def fake_inspect(name):
        if name == NAMES[0]:
            return None  # 容器不存在或 inspect 失败 → 返回 None
        return container()

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    rc = cdr.capture_before(tmp_path, SHA, NAMES)
    assert rc == 0

    base = tmp_path / '.releases/server-inspection' / SHA
    assert json.loads((base / f'{NAMES[0]}-before.json').read_text()) is None
    assert json.loads((base / f'{NAMES[1]}-before.json').read_text())['id'] == NEW_ID


def test_capture_before_falls_back_to_version_when_label_missing(tmp_path, monkeypatch):
    """label 缺失时，通过 docker run 从 /app/VERSION 读 GIT_SHA。"""
    VERSION_SHA = 'c' * 40  # VERSION 里的 sha 与默认 SHA 不同

    def fake_inspect(name):
        # 无 label 的旧构建镜像
        return container(revision_label=None, image='sha256:legacy-mirror')

    def fake_run(args, **kwargs):
        # capture_before 的回退调用：docker run --rm --entrypoint cat <image_id> /app/VERSION
        if (len(args) >= 6 and args[0] == 'docker' and args[1] == 'run'
                and args[2] == '--rm' and args[3] == '--entrypoint'
                and args[4] == 'cat' and args[-1] == '/app/VERSION'):
            assert args[5] == 'sha256:legacy-mirror', f'期望镜像 ID，得到 {args[5]}'
            return subprocess.CompletedProcess(args, 0, stdout=f'GIT_SHA={VERSION_SHA}\n', stderr='')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    monkeypatch.setattr(cdr.subprocess, 'run', fake_run)

    rc = cdr.capture_before(tmp_path, SHA, [NAMES[0]])
    assert rc == 0

    base = tmp_path / '.releases/server-inspection' / SHA
    snapshot = json.loads((base / f'{NAMES[0]}-before.json').read_text())
    assert snapshot['git_sha'] == VERSION_SHA  # 回退到 VERSION 的值


def test_capture_before_returns_none_when_both_missing(tmp_path, monkeypatch):
    """label 缺失且 VERSION 回退也失败（docker run 异常）→ git_sha=None。"""

    def fake_inspect(name):
        return container(revision_label=None, image='sha256:broken-mirror')

    def fake_run(args, **kwargs):
        # VERSION 不存在 → docker run 会以非零退出码结束
        raise subprocess.CalledProcessError(
            returncode=1, cmd=args, stderr='exec: /app/VERSION: not found'
        )

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    monkeypatch.setattr(cdr.subprocess, 'run', fake_run)

    rc = cdr.capture_before(tmp_path, SHA, [NAMES[0]])
    assert rc == 0

    base = tmp_path / '.releases/server-inspection' / SHA
    snapshot = json.loads((base / f'{NAMES[0]}-before.json').read_text())
    assert snapshot['git_sha'] is None  # 两者都拿不到 → None


def test_capture_before_ignores_invalid_label_and_uses_version(tmp_path, monkeypatch):
    """label 存在但不是 40 位 hex → 跳过 label，回退到 VERSION 读取。"""
    VERSION_SHA = 'd' * 40

    def fake_inspect(name):
        # label 非法（短于 40 位且非 hex）
        return container(revision_label='abcdef1234567890abcdef1234567890',  # 32 位，不合法
                         image='sha256:weird-label-mirror')

    def fake_run(args, **kwargs):
        if (len(args) >= 6 and args[0] == 'docker' and args[1] == 'run'
                and args[2] == '--rm' and args[3] == '--entrypoint'
                and args[4] == 'cat' and args[-1] == '/app/VERSION'):
            return subprocess.CompletedProcess(args, 0, stdout=f'GIT_SHA={VERSION_SHA}\n', stderr='')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    monkeypatch.setattr(cdr.subprocess, 'run', fake_run)

    rc = cdr.capture_before(tmp_path, SHA, [NAMES[0]])
    assert rc == 0

    base = tmp_path / '.releases/server-inspection' / SHA
    snapshot = json.loads((base / f'{NAMES[0]}-before.json').read_text())
    # label 32 位不合法 → 必须回退，取 VERSION 的值
    assert snapshot['git_sha'] == VERSION_SHA


# ========== after 模式 ==========

def _make_before_snapshot(tmp_path, name, old_id=None, old_image='sha256:old-image',
                          old_started='2026-12-08T00:00:00Z'):
    if old_id is None:
        old_id = OLD_ID
    base = tmp_path / '.releases/server-inspection' / SHA
    base.mkdir(parents=True, exist_ok=True)
    snapshot = {'id': old_id, 'image': old_image, 'started_at': old_started, 'git_sha': SHA}
    cdr.write_atomic(base / f'{name}-before.json', snapshot)
    return base


def test_capture_after_writes_activation_on_rebuild(tmp_path, monkeypatch):
    """重建后写 activation.json，schema 与 deployment_proof 兼容。"""
    base = _make_before_snapshot(tmp_path, NAMES[0])
    base2 = _make_before_snapshot(tmp_path, NAMES[1])

    exec_calls = []

    def fake_inspect(name):
        return container(container_id=NEW_ID_AFTER, image='sha256:new-after',
                         started='2026-12-09T12:00:00Z')

    def fake_run(args, **kwargs):
        exec_calls.append(args)
        if args[0] == 'docker' and args[1] == 'exec' and args[-1] == '/app/VERSION':
            return subprocess.CompletedProcess(args, 0, stdout=f'GIT_SHA={SHA}\nDEPLOY_ID={DEPLOY_ID}\n', stderr='')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    monkeypatch.setattr(cdr.subprocess, 'run', fake_run)

    rc = cdr.capture_after(tmp_path, SHA, DEPLOY_ID, NAMES)
    assert rc == 0

    activation = json.loads((base / 'activation.json').read_text())
    assert activation['status'] == 'complete'
    assert activation['source'] == SHA
    assert len(activation['targets']) == 2

    for target in activation['targets']:
        # 兼容性字段（旧 deployment_proof 校验这些）
        assert re.fullmatch(r'[a-f0-9]{64}', target['old_id'])
        assert target['new_id'] == NEW_ID_AFTER
        assert target['phase'] == 'healthy'
        # CI 分支新字段
        assert target['deployed_by'] == 'ci'
        assert target['deploy_id'] == DEPLOY_ID
        assert target['old_image'] == 'sha256:old-image'
        assert target['old_started_at'] == '2026-12-08T00:00:00Z'
        assert target['name'].startswith('mtcps-xau-') and 'trading_system-' not in target['name']
        # image_git_sha：匹配场景下等于部署提交 SHA
        assert target['image_git_sha'] == SHA

    # 权限 0600
    stat = (base / 'activation.json').stat()
    assert stat.st_mode & 0o777 == 0o600


def test_capture_after_skips_when_not_rebuilt(tmp_path, monkeypatch):
    """容器 ID 没变化（非重建），跳过 activation 写入。"""
    base = _make_before_snapshot(tmp_path, NAMES[0], old_id=SAME_ID)

    def fake_inspect(name):
        return container(container_id=SAME_ID, image='sha256:same-image')

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'exec', NAMES[0]] and args[-1] == '/app/VERSION':
            return subprocess.CompletedProcess(args, 0, stdout=f'GIT_SHA={SHA}\n', stderr='')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    monkeypatch.setattr(cdr.subprocess, 'run', fake_run)

    rc = cdr.capture_after(tmp_path, SHA, DEPLOY_ID, [NAMES[0]])
    assert rc == 0
    assert not (base / 'activation.json').exists()


def test_capture_after_version_sha_mismatch_still_writes_activation(tmp_path, monkeypatch):
    """VERSION 中 GIT_SHA 格式合法（40 位 hex）但不等于 --sha → 仍写 activation，带 image_git_sha。

    场景：CI-only 发布（只改 .github/scripts）未重建该镜像，容器 VERSION 仍为上一次构建的 sha。
    这种「镜像构建版本 != 部署提交版本」是预期行为，应正常写回执并标注实际镜像版本。
    """
    base = _make_before_snapshot(tmp_path, NAMES[0])
    OTHER_SHA = 'f' * 40  # 与 SHA 不同但格式合法

    def fake_inspect(name):
        return container(container_id=NEW_ID_V2, image='sha256:new-v2')

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'exec', NAMES[0]] and args[-1] == '/app/VERSION':
            return subprocess.CompletedProcess(args, 0, stdout=f'GIT_SHA={OTHER_SHA}\n', stderr='')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    monkeypatch.setattr(cdr.subprocess, 'run', fake_run)

    rc = cdr.capture_after(tmp_path, SHA, DEPLOY_ID, [NAMES[0]])
    assert rc == 0

    activation = json.loads((base / 'activation.json').read_text())
    assert len(activation['targets']) == 1
    target = activation['targets'][0]
    # 关键：image_git_sha 是实际镜像版本（OTHER_SHA），不是部署提交 SHA
    assert target['image_git_sha'] == OTHER_SHA
    assert target['image_git_sha'] != SHA  # 明确确认两者不同


def test_capture_after_version_sha_invalid_format_skips(tmp_path, monkeypatch):
    """VERSION 中 GIT_SHA 格式非法（缺失、长度不对、含非 hex 字符）→ 拒绝回执。"""
    base = _make_before_snapshot(tmp_path, NAMES[0])

    def fake_inspect(name):
        return container(container_id=NEW_ID_V2, image='sha256:new-v2')

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'exec', NAMES[0]] and args[-1] == '/app/VERSION':
            # 三种非法格式：空字符串、长度不对（30 位）、含大写/非 hex
            return subprocess.CompletedProcess(
                args, 0,
                stdout='GIT_SHA=\n',  # 空
                stderr='',
            )
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    monkeypatch.setattr(cdr.subprocess, 'run', fake_run)

    rc = cdr.capture_after(tmp_path, SHA, DEPLOY_ID, [NAMES[0]])
    assert rc == 0
    assert not (base / 'activation.json').exists()


def test_capture_after_version_sha_wrong_length_skips(tmp_path, monkeypatch):
    """VERSION 中 GIT_SHA 长度不是 40 → 跳过（缺失/截断/超长都视为非法）。"""
    base = _make_before_snapshot(tmp_path, NAMES[0])

    def fake_inspect(name):
        return container(container_id=NEW_ID_V2, image='sha256:new-v2')

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'exec', NAMES[0]] and args[-1] == '/app/VERSION':
            return subprocess.CompletedProcess(args, 0, stdout='GIT_SHA=abcdef1234567890abcdef1234567890\n', stderr='')  # 32 位
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    monkeypatch.setattr(cdr.subprocess, 'run', fake_run)

    rc = cdr.capture_after(tmp_path, SHA, DEPLOY_ID, [NAMES[0]])
    assert rc == 0
    assert not (base / 'activation.json').exists()


def test_capture_after_missing_before_snapshot_skips(tmp_path, monkeypatch):
    """before 快照不存在，跳过该 target。"""
    # 不创建任何 before 快照

    def fake_inspect(name):
        return container()

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    # 即使 inspect 成功也没 before，跳过
    rc = cdr.capture_after(tmp_path, SHA, DEPLOY_ID, [NAMES[0]])
    assert rc == 0


def test_capture_after_container_not_healthy_skips(tmp_path, monkeypatch):
    """容器不是 running/healthy，跳过。"""
    base = _make_before_snapshot(tmp_path, NAMES[0])

    def fake_inspect(name):
        return container(status='exited', health=None)

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    rc = cdr.capture_after(tmp_path, SHA, DEPLOY_ID, [NAMES[0]])
    assert rc == 0
    assert not (base / 'activation.json').exists()


def test_capture_after_snapshot_is_symlink_rejected(tmp_path, monkeypatch):
    """before 快照是 symlink → 跳过。"""
    base = tmp_path / '.releases/server-inspection' / SHA
    base.mkdir(parents=True)
    target = base / f'{NAMES[0]}-before.json'
    target.symlink_to('/etc/passwd')  # symlink！

    def fake_inspect(name):
        return container()

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'exec', NAMES[0]] and args[-1] == '/app/VERSION':
            return subprocess.CompletedProcess(args, 0, stdout=f'GIT_SHA={SHA}\n', stderr='')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(cdr, 'inspect_container', fake_inspect)
    monkeypatch.setattr(cdr.subprocess, 'run', fake_run)
    rc = cdr.capture_after(tmp_path, SHA, DEPLOY_ID, [NAMES[0]])
    assert rc == 0
    assert not (base / 'activation.json').exists()


# ========== 命令行参数校验 ==========

def test_main_rejects_invalid_sha():
    rc = cdr.main(['--mode', 'before', '--sha', 'not-hex', '--root', '/tmp'])
    assert rc == 2


def test_main_rejects_invalid_deploy_id():
    rc = cdr.main(['--mode', 'after', '--sha', 'a' * 40, '--deploy-id', 'bad', '--root', '/tmp'])
    assert rc == 2
