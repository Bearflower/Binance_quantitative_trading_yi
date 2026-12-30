#!/usr/bin/env python3
"""Install four-v1 host inspection assets and reporting environment.

Runs only during full deployment on the production host. Source files are the
reviewed release-tree copies; existing inspection files are backed up before
any replacement. Idempotent: unchanged files are left untouched.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


REPORTING_UNITS = (
    'trading-hrs-acceptance', 'trading-btc-xau-inspection', 'trading-daily-digest',
    'trading-log-retention', 'trading-grid-shadow', 'trading-server-inspection',
    'trading-hrs-observation-report', 'trading-mtpcs-observation-report',
)
DROPIN = '[Service]\nEnvironment=TRADING_PORTFOLIO=four-v1\n'
MARKER = '# managed by deployment/host-inspection/activate.py\n'
# 需要执行位的安装目标：systemd runner 以 `flock --shared ... server_check.sh`
# 直接执行该脚本，0644 会导致 Permission denied（exit 69）。其余文件保持 0644。
EXECUTABLE_TARGETS = frozenset({'server_check.sh'})


def _read(path: Path) -> bytes:
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError(f'host inspection source invalid: {path}')
    return path.read_bytes()


def _atomic_write(path: Path, body: bytes, mode: int, backup_path: Path | None) -> bool:
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f'host inspection target invalid: {path}')
        if path.read_bytes() == body:
            return False
        if backup_path is not None:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        try:
            stream.write(body)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)
    return True


def _validate_sources(root: Path) -> tuple[dict[str, bytes], dict[str, bytes]]:
    inspection = root / 'deployment/host-inspection'
    ops = root / 'ai_tuner/ops'
    server = _read(inspection / 'server_check.sh')
    subprocess.run(['bash', '-n'], input=server, check=True)
    result = {
        'server_check.sh': server,
        'send_feishu_report.py': _read(inspection / 'send_feishu_report.py'),
        'inspection_container_inventory.py': _read(ops / 'container_inventory.py'),
        'morning_split.py': _read(ops / 'morning_split.py'),
    }
    for name in ('send_feishu_report.py', 'inspection_container_inventory.py', 'morning_split.py'):
        compile(result[name], name, 'exec')
    labs = json.loads(_read(inspection / 'four-labs.json'))
    if not isinstance(labs, dict):
        raise ValueError('four-labs manifest must be an object')
    return result, {'four-labs.json': json.dumps(labs, sort_keys=True).encode() + b'\n'}


def activate(root: Path, inspect_dir: Path, systemd_dir: Path, *, reload_systemd: bool = True) -> list[str]:
    files, labs = _validate_sources(root)
    stamp = dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup = root / '.ops' / f'host-inspection-backup-{stamp}'
    changes = []
    for name, body in files.items():
        # server_check.sh 由 systemd runner 直接执行（flock --shared ... 该脚本），
        # 必须保留可执行位；其余资产为 0644。备份目录整体 0700，备份权限不另设。
        target_mode = 0o755 if name in EXECUTABLE_TARGETS else 0o644
        if _atomic_write(inspect_dir / name, body, target_mode, backup / 'inspection' / name):
            changes.append(f'{inspect_dir / name}')
    legacy_copy = inspect_dir / 'morning-reporting' / 'container_inventory.py'
    if legacy_copy.is_file():
        if _atomic_write(legacy_copy, files['inspection_container_inventory.py'], 0o644,
                         backup / 'inspection/morning-reporting/container_inventory.py'):
            changes.append(str(legacy_copy))
    labs_path = inspect_dir / 'four-labs.json'
    if not labs_path.exists():
        if _atomic_write(labs_path, labs['four-labs.json'], 0o644, None):
            changes.append(str(labs_path))
    else:
        existing = json.loads(_read(labs_path))
        if not isinstance(existing, dict):
            raise ValueError('existing four-labs manifest must be an object')
    for unit in REPORTING_UNITS:
        dropin = systemd_dir / f'{unit}.service.d' / '10-four-v1.conf'
        if _atomic_write(dropin, (MARKER + DROPIN).encode(), 0o644,
                         backup / 'systemd' / dropin.name):
            changes.append(str(dropin))
    if changes:
        if backup.exists():
            os.chmod(backup, 0o700)
        if reload_systemd:
            subprocess.run(['systemctl', 'daemon-reload'], check=True)
    if reload_systemd:
        for unit in REPORTING_UNITS:
            env = subprocess.check_output(
                ['systemctl', 'show', f'{unit}.service', '-p', 'Environment', '--value'],
                text=True).strip()
            if 'TRADING_PORTFOLIO=four-v1' not in env.split():
                raise RuntimeError(f'four-v1 reporting environment missing: {unit}')
    return changes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path('/root/trading_system'))
    parser.add_argument('--inspect-dir', type=Path, default=Path('/root/inspection'))
    parser.add_argument('--systemd-dir', type=Path, default=Path('/etc/systemd/system'))
    parser.add_argument('--no-systemctl', action='store_true')
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    changes = activate(root, args.inspect_dir, args.systemd_dir,
                       reload_systemd=not args.no_systemctl)
    print(json.dumps({'host_inspection_changes': changes}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
