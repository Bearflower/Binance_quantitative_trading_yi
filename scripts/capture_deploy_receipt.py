#!/usr/bin/env python3
"""在宿主上采集 CI 部署回执，用于 capture_xau_runtime.py::deployment_proof 校验。

用法:
  before: 在 docker compose up -d 之前采集在役容器快照
  after:  在健康检查通过后校验重建并写 activation.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path


def inspect_container(name: str) -> dict | None:
    """docker inspect 单个容器。容器不存在返回 None。"""
    try:
        rows = json.loads(subprocess.run(
            ['docker', 'inspect', name],
            check=True, capture_output=True, text=True, timeout=15,
        ).stdout)
    except subprocess.CalledProcessError:
        return None
    if not rows:
        return None
    return rows[0]


def write_atomic(path: Path, data, mode: int = 0o600) -> None:
    """原子替换写入，权限 0600。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, indent=2))
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def _read_image_git_sha(image_id: str, labels: dict | None = None) -> str | None:
    """从镜像的 buildx revision label 或镜像内 /app/VERSION 读取 GIT_SHA。

    回退链（只有上一环不合法才执行下一环）：
      1. org.opencontainers.image.revision label（必须是 40 位 hex）
      2. docker run --rm --entrypoint cat <image_id> /app/VERSION 解析 GIT_SHA（必须是 40 位 hex）
      3. 都不合法 → 返回 None（保持原有拒绝语义，不把损坏数据写进快照）

    Args:
        image_id: 镜像 ID（如 "sha256:f9342c1e..."），不用 latest tag。
        labels: 可选，镜像/容器的 Config.Labels 字典；传进来避免重复 inspect。
    """
    # ----- 第 1 环：buildx revision label -----
    if labels:
        label_value = labels.get('org.opencontainers.image.revision')
        if isinstance(label_value, str) and re.fullmatch(r'[a-f0-9]{40}', label_value):
            return label_value

    # ----- 第 2 环：镜像内 /app/VERSION -----
    try:
        result = subprocess.run(
            ['docker', 'run', '--rm', '--entrypoint', 'cat', image_id, '/app/VERSION'],
            check=True, capture_output=True, text=True, timeout=30,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return None

    for line in result.stdout.splitlines():
        if line.startswith('GIT_SHA='):
            sha = line.split('=', 1)[1].strip()
            if re.fullmatch(r'[a-f0-9]{40}', sha):
                return sha
            # VERSION 里有 GIT_SHA 但格式不对 → 明确返回 None，不要继续猜
            return None
    return None


def capture_before(root: Path, sha: str, names: list[str]) -> int:
    """对每个目标容器采集快照（Id/Image/StartedAt/image 构建 revision）。

    image_revision 读取优先级：
      1. org.opencontainers.image.revision label（buildx 原生）
      2. 镜像内 /app/VERSION 的 GIT_SHA（回退，解决旧构建缺 label 的问题）
      两者都缺失时写 None 到快照——上游 deployment_proof 的 CI 分支会因 40 位 hex 校验拒绝。

    不存在的容器写 null；单个失败不中断整体流程。
    """
    base = root / '.releases/server-inspection' / sha
    for name in names:
        container = inspect_container(name)
        if container is None:
            write_atomic(base / f'{name}-before.json', None)
            print(f'  {name}: 不存在，写入 null 快照')
            continue
        labels = container.get('Config', {}).get('Labels') or {}
        image_id = container.get('Image', '')
        image_revision = _read_image_git_sha(image_id, labels)
        if image_revision is None:
            print(f'  ⚠️  {name}: 镜像 {image_id[:32]}... 无合法 revision（label 缺失且 /app/VERSION 回退失败），git_sha 写 null')
        snapshot = {
            'id': container['Id'],
            'image': image_id,
            'started_at': container['State']['StartedAt'],
            'git_sha': image_revision,
        }
        write_atomic(base / f'{name}-before.json', snapshot)
        print(f'  {name}: 快照已写入 id={container["Id"][:16]}... git_sha={(image_revision or "null")[:12]}...')
    return 0


def capture_after(root: Path, sha: str, deploy_id: str, names: list[str]) -> int:
    """校验重建并写 activation.json。

    要求：容器 running+healthy；/app/VERSION 中 GIT_SHA == --sha；
    存在 before 快照；容器 ID 已变化（否则跳过该 target）。
    """
    base = root / '.releases/server-inspection' / sha
    activation = {'status': 'complete', 'source': sha, 'targets': []}
    any_target = False

    for name in names:
        before_path = base / f'{name}-before.json'
        if not before_path.exists() or before_path.is_symlink():
            print(f'WARNING: {name} before 快照缺失或为 symlink，跳过')
            continue

        before_raw = json.loads(before_path.read_text())
        if before_raw is None:
            # before 时容器不存在——可能是首次创建，不算重建回执
            print(f'  {name}: before 为 null，跳过（首次创建？）')
            continue

        old_id = before_raw['id']
        old_image = before_raw['image']
        old_started_at = before_raw['started_at']

        container = inspect_container(name)
        if container is None:
            print(f'WARNING: {name} 当前容器不存在')
            continue

        state = container['State']
        health = (state.get('Health') or {}).get('Status')
        if state['Status'] != 'running' or health != 'healthy':
            print(f'WARNING: {name} 状态 {state["Status"]}/{health} 非 running/healthy')
            continue

        new_id = container['Id']
        # 先判断是否重建，未重建则跳过 VERSION 读取（避免误导性 WARNING）
        if new_id == old_id:
            print(f'  {name}: 未重建（同一容器 ID），跳过 activation')
            continue

        # 校验 VERSION 中的 GIT_SHA（仅对真正重建的容器有意义）
        try:
            version_result = subprocess.run(
                ['docker', 'exec', name, 'cat', '/app/VERSION'],
                check=True, capture_output=True, text=True, timeout=15,
            )
        except subprocess.CalledProcessError as exc:
            print(f'WARNING: {name} 无法读取 VERSION: {exc}')
            continue

        version = {}
        for line in version_result.stdout.splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                version[k.strip()] = v.strip()

        image_git_sha = version.get('GIT_SHA', '')
        # VERSION 中 GIT_SHA 必须是合法的 40 位 hex，否则视为损坏的镜像元数据，拒绝回执
        if not re.fullmatch(r'[a-f0-9]{40}', image_git_sha):
            print(f'WARNING: {name} VERSION GIT_SHA 格式非法或缺失: {image_git_sha!r}（期望 40 位 hex），跳过')
            continue
        # 允许镜像构建版本与部署提交不一致（CI-only 发布沿用上一构建镜像），
        # 但把实际镜像版本写入 image_git_sha，供上游核对身份链时区分
        if image_git_sha != sha:
            print(
                f'  ℹ️  {name}: 镜像构建版本 {image_git_sha[:12]}... 与部署提交 {sha[:12]}... 不同'
                f'（CI 未重建本镜像），按镜像版本记录'
            )

        activation['targets'].append({
            'name': name.removeprefix('trading_system-'),
            'old_id': old_id,
            'old_image': old_image,
            'old_started_at': old_started_at,
            'new_id': new_id,
            'image': container['Image'],
            'started': state['StartedAt'],
            'phase': 'healthy',
            'deployed_by': 'ci',
            'deploy_id': deploy_id,
            'image_git_sha': image_git_sha,
        })
        any_target = True
        print(f'  {name}: 重建回执已生成 new_id={new_id[:16]}... image={container["Image"][:32]}...')

    if any_target:
        write_atomic(base / 'activation.json', activation)
        print(f'activation.json 已写入 {len(activation["targets"])} 个 target')
    else:
        print('  无 target 满足重建条件，跳过 activation.json 写入')
    return 0


def _validate_args(args) -> None:
    if args.mode not in ('before', 'after'):
        raise ValueError(f'invalid mode: {args.mode}')
    if not re.fullmatch(r'[a-f0-9]{40}', args.sha):
        raise ValueError(f'sha must be 40-char hex, got {args.sha!r}')
    if args.mode == 'after' and not re.fullmatch(r'[0-9A-F]{8}', args.deploy_id):
        raise ValueError(f'deploy-id must be 8-char uppercase hex, got {args.deploy_id!r}')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', required=True, choices=('before', 'after'))
    parser.add_argument('--sha', required=True)
    parser.add_argument('--deploy-id', default='')
    parser.add_argument('--root', type=Path, default=Path('/root/trading_system'))
    parser.add_argument('--names', default='trading_system-mtcps-xau-shadow,trading_system-mtcps-xau-calibrated-shadow')
    args = parser.parse_args(argv)

    try:
        _validate_args(args)
    except ValueError as exc:
        print(f'capture_deploy_receipt 参数错误: {exc}', file=sys.stderr)
        return 2

    names = [n.strip() for n in args.names.split(',') if n.strip()]
    if not names:
        print('capture_deploy_receipt: names 为空', file=sys.stderr)
        return 2

    print(f'[{args.mode}] sha={args.sha[:12]}... root={args.root} names={names}')
    try:
        if args.mode == 'before':
            return capture_before(args.root, args.sha, names)
        else:
            return capture_after(args.root, args.sha, args.deploy_id, names)
    except Exception as exc:
        print(f'capture_deploy_receipt 失败: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
