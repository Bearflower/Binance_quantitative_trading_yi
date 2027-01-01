"""四策略切换后的生产 Compose / 部署脚本静态守护测试。"""
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
EGRESS = (
    'execution-facts-collector', 'income-attribution', 'btc-eth-strategy',
    'btc-eth-aggressive-strategy', 'new-coin-strategy', 'grid-strategy',
    'grid-executor', 'grid-realtime', 'aggtrade-collector', 'ai-tuner',
    'ai-tuner-funding-schedule', 'kline-service', 'mtcps-xau-shadow',
    'mtcps-xau-calibrated-shadow', 'user-data-stream',
)
RETIRED = ('hrs-strategy', 'hrs-acceptance-reporter', 'ai-tuner-snapshot')
JANUARY_PIN = 'fea6f138f2d5be5d0759d1412c4b6a868d780ba97d6732b76b3e8b5b5542420a'
OBSERVER_PIN = '84233b39ff2a954c317969484a2aade2920deeab4567c82ca21c751f4601d0d3'


def _compose():
    return yaml.safe_load((ROOT / 'docker-compose.yml').read_text(encoding='utf-8'))['services']


def test_live_services_bind_four_v1_and_shared_budget():
    services = _compose()
    for name in EGRESS:
        service = services[name]
        assert 'TRADING_PORTFOLIO=four-v1' in service['environment'], name
        assert 'BINANCE_EGRESS_BUDGET_DB=/app/data/egress/egress.db' in service['environment'], name
        assert './data/egress123:/app/data/egress' in service['volumes'], name


def test_retired_services_are_profile_disabled():
    services = _compose()
    for name in RETIRED:
        assert services[name]['profiles'] == ['retired'], name
        assert services[name]['restart'] == 'no', name


def test_ai_tuner_runs_as_external_worker_with_three_strategy_publication():
    tuner = _compose()['ai-tuner']
    env = tuner['environment']
    for item in (
        'TRADING_PORTFOLIO=four-v1',
        'AI_RISK_OWNER=worker',
        'BINANCE_TESTNET=false',
        'THREE_STRATEGY_PUBLICATION=three_strategy_v1',
        f'JANUARY_SETTLEMENT_PIN={JANUARY_PIN}',
        'BINANCE_EGRESS_BUDGET_DB=/app/data/egress/egress.db',
    ):
        assert item in env, item
    assert './data/egress123:/app/data/egress' in tuner['volumes']


def test_main_risk_sampler_is_official_with_read_only_identity():
    services = _compose()
    sampler = services['main-risk-sampler']
    assert sampler['container_name'] == 'main-risk-sampler'
    assert sampler['restart'] == 'unless-stopped'
    assert sampler['user'] == '0:0'
    assert sampler['command'] == [
        'python', '/opt/sampler-id17/idlaunch.py', '-m', 'ai_tuner.monitor.sampler'
    ]
    env = sampler['environment']
    names = {item.split('=', 1)[0] for item in env}
    assert not ({'BINANCE_API_KEY', 'BINANCE_API_SECRET'} & names)
    assert 'AI_RISK_OWNER=worker' in env
    assert 'TRADE_ACCOUNT_ID=default' in env
    assert 'TRADING_PORTFOLIO=four-v1' in env
    assert 'BINANCE_TESTNET=false' in env
    assert f'SAMPLER_EXPECTED_UID_SHA256={OBSERVER_PIN}' in env
    assert 'BINANCE_EGRESS_BUDGET_DB=/app/data/egress/egress.db' in env
    volumes = sampler['volumes']
    assert './deployment/sampler-id17/idlaunch.py:/opt/sampler-id17/idlaunch.py:ro' in volumes
    assert '/etc/main-observer111:/run/sampler-observer:ro' in volumes
    assert './data/egress123:/app/data/egress' in volumes
    assert (ROOT / 'deployment/sampler-id17/idlaunch.py').is_file()


def test_january_publication_pin_matches_revision7_and_deploy_host_assets():
    from ai_tuner.allocation.three_publication import JANUARY, JANUARY_PIN
    from shared.accounting.monthly_math import digest
    assert JANUARY['revision'] == 8
    assert JANUARY['history'] == '3cc7ce0f98023a68a4abaa45dfb2ce79b67a46366e6463c2cb10388f657e027a'
    assert digest(JANUARY) == JANUARY_PIN
    runtime = (ROOT / 'scripts/remote_deploy_runtime.sh').read_text(encoding='utf-8')
    assert 'install_funding_schedule_restore' in runtime
    assert 'install_host_inspection' in runtime
    for path in ('deployment/host-inspection/server_check.sh',
                 'deployment/host-inspection/activate.py',
                 'deployment/funding-restore/funding-schedule-restore.sh',
                 'deployment/systemd/trading-funding-schedule-restore.service'):
        assert (ROOT / path).is_file(), path


def test_deploy_retires_hrs_and_waits_for_sampler():
    runtime = (ROOT / 'scripts/remote_deploy_runtime.sh').read_text(encoding='utf-8')
    assert 'retire_retired_service()' in runtime
    for spec in ('hrs-strategy:trading_system-hrs',
                 'hrs-acceptance-reporter:trading_system-hrs-acceptance',
                 'ai-tuner-snapshot:ai-tuner-snapshot'):
        assert spec in runtime
    assert 'main-risk-sampler' in runtime
    readiness = runtime.split('for container in \\', 1)[1].split('; do', 1)[0]
    assert 'main-risk-sampler' in readiness
    assert 'trading_system-hrs' not in readiness
    assert 'ai-tuner-snapshot' not in readiness
    assert 'restart ai-tuner-snapshot' not in runtime
    assert '--profile hrs-acceptance' not in runtime


def test_deploy_installs_grid_custody_restore_unit_without_starting_it():
    runtime = (ROOT / 'scripts/remote_deploy_runtime.sh').read_text(encoding='utf-8')
    assert 'install_grid_custody_restore()' in runtime
    assert 'install_grid_custody_restore\nfi' in runtime
    assert 'systemctl enable grid-custody-restore.service' in runtime
    assert 'systemctl start grid-custody-restore.service' not in runtime
    assert 'systemctl restart grid-custody-restore.service' not in runtime
    unit = (ROOT / 'deployment/systemd/grid-custody-restore.service').read_text(encoding='utf-8')
    env = (ROOT / 'deployment/systemd/grid-custody-restore.env').read_text(encoding='utf-8')
    for key in ('GRID_CUSTODY_DB_PATH', 'GRID_CUSTODY_STATE_DIR', 'GRID_CUSTODY_RUN_DIR',
                'GRID_CUSTODY_LOCK_PATH', 'GRID_CUSTODY_HOLDER_UID',
                'GRID_CUSTODY_SCHEMA_VERSION', 'GRID_OBSERVER_DIR',
                'GRID_CUSTODY_HOLDER_CONTAINER', 'GRID_CUSTODY_WATCH_CONTAINER'):
        assert f'{key}=' in env, key
    assert 'EnvironmentFile=/etc/grid-custody-restore.env' in unit
    assert 'deployment/grid-custody/restore-custody.sh' in unit
    for path in ('deployment/grid-custody/issue_gate.py',
                 'deployment/grid-custody/restore-custody.sh',
                 'deployment/systemd/grid-custody-restore.service',
                 'deployment/systemd/grid-custody-restore.env',
                 'deployment/sampler-id17/idlaunch.py'):
        assert (ROOT / path).is_file(), path


def test_workflow_and_release_inputs_stage_new_deployment_artifacts():
    workflow = (ROOT / '.github/workflows/deploy.yml').read_text(encoding='utf-8')
    for fragment in (
        'deployment/grid-custody/issue_gate.py',
        'deployment/grid-custody/restore-custody.sh',
        'deployment/systemd/grid-custody-restore.service',
        'deployment/systemd/grid-custody-restore.env',
        'deployment/sampler-id17/idlaunch.py',
    ):
        assert fragment in workflow, fragment
    from scripts import release_inputs
    for fragment in (
        'deployment/grid-custody/issue_gate.py',
        'deployment/grid-custody/restore-custody.sh',
        'deployment/systemd/grid-custody-restore.service',
        'deployment/systemd/grid-custody-restore.env',
        'deployment/sampler-id17/idlaunch.py',
    ):
        assert fragment in release_inputs.COMMON, fragment


def test_monthly_settlement_receipt_ddl_is_idempotent():
    ddl = (ROOT / 'database/postgres/init-scripts/21-monthly-settlement-receipt.sql').read_text(
        encoding='utf-8'
    )
    assert 'CREATE TABLE IF NOT EXISTS trading.monthly_settlement_receipt' in ddl
    for fragment in (
        "account_id = 'default'::text",
        "jsonb_typeof(evidence) = 'object'::text",
        "fingerprint ~ '^[0-9a-f]{64}$'::text",
        "period ~ '^[0-9]{4}-(0[1-9]|1[012])$'::text",
        'PRIMARY KEY (account_id, period)',
        'UNIQUE (allocation_id)',
    ):
        assert fragment in ddl, fragment


def test_monthly_publication_inventory_is_packaged_and_imported_at_build():
    dockerfile = (ROOT / 'ai_tuner/Dockerfile').read_text()
    copy = 'COPY scripts/ops/four_strategy.py /app/scripts/ops/four_strategy.py'
    smoke = next(line for line in dockerfile.splitlines()
                 if line.startswith('RUN python') and 'three_publication' in line)
    assert 'from scripts.ops.four_strategy import INVENTORY' in smoke
    assert dockerfile.index(copy) < dockerfile.index(smoke)
