import importlib.util
import json
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location(
        'host_inspection_activate', ROOT / 'deployment/host-inspection/activate.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_activation_installs_rendered_inspection_and_env_dropins(tmp_path):
    module = _load()
    root = tmp_path / 'root'
    src = root / 'deployment/host-inspection'
    ops = root / 'ai_tuner/ops'
    src.mkdir(parents=True)
    ops.mkdir(parents=True)
    for name in ('server_check.sh', 'send_feishu_report.py', 'four-labs.json'):
        shutil.copy2(ROOT / 'deployment/host-inspection' / name, src / name)
    for name in ('container_inventory.py', 'morning_split.py'):
        shutil.copy2(ROOT / 'ai_tuner/ops' / name, ops / name)
    inspect, systemd = tmp_path / 'inspection', tmp_path / 'systemd'
    inspect.mkdir()
    systemd.mkdir()
    legacy = inspect / 'morning-reporting' / 'container_inventory.py'
    legacy.parent.mkdir()
    legacy.write_text('old = 1\n')
    changes = module.activate(root, inspect, systemd, reload_systemd=False)
    assert any(c.endswith('/server_check.sh') for c in changes)
    assert any(c.endswith('10-four-v1.conf') for c in changes)
    assert 'four-v1' in (inspect / 'server_check.sh').read_text()
    # server_check.sh 由 systemd runner 直接执行（flock --shared ... 该脚本），
    # 安装后必须含可执行位，否则 Permission denied（exit 69）。
    installed_mode = (inspect / 'server_check.sh').stat().st_mode
    assert installed_mode & 0o111 == 0o111, oct(installed_mode)
    # 非执行位资产保持 0644，不被顺带提权。
    assert (inspect / 'inspection_container_inventory.py').stat().st_mode & 0o111 == 0
    assert legacy.read_bytes() == (ROOT / 'ai_tuner/ops/container_inventory.py').read_bytes()
    assert json.loads((inspect / 'four-labs.json').read_text()) == {}
    dropin = systemd / 'trading-log-retention.service.d/10-four-v1.conf'
    assert 'Environment=TRADING_PORTFOLIO=four-v1' in dropin.read_text()
    assert module.activate(root, inspect, systemd, reload_systemd=False) == []


def test_activation_keeps_existing_lab_manifest_and_backs_up_change(tmp_path):
    module = _load()
    root = tmp_path / 'root'
    src = root / 'deployment/host-inspection'
    ops = root / 'ai_tuner/ops'
    src.mkdir(parents=True)
    ops.mkdir(parents=True)
    for name in ('server_check.sh', 'send_feishu_report.py', 'four-labs.json'):
        shutil.copy2(ROOT / 'deployment/host-inspection' / name, src / name)
    for name in ('container_inventory.py', 'morning_split.py'):
        shutil.copy2(ROOT / 'ai_tuner/ops' / name, ops / name)
    inspect, systemd = tmp_path / 'inspection', tmp_path / 'systemd'
    inspect.mkdir()
    systemd.mkdir()
    (inspect / 'four-labs.json').write_text('{"S0USDT": {"owner": "x"}}')
    (inspect / 'server_check.sh').write_text('old = 1\n')
    module.activate(root, inspect, systemd, reload_systemd=False)
    assert json.loads((inspect / 'four-labs.json').read_text()) == {'S0USDT': {'owner': 'x'}}
    assert 'four-v1' in (inspect / 'server_check.sh').read_text()
    backups = list((root / '.ops').glob('host-inspection-backup-*/inspection/server_check.sh'))
    assert backups and backups[0].read_text() == 'old = 1\n'
