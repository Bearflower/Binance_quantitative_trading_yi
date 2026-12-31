"""Non-trading boundary and internal reference tests, no external service."""
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
import runpy

import pytest

ROOT = Path(__file__).resolve().parents[2]
guard = runpy.run_path(str(ROOT/'strategies/grid/execution/locked_resident.py'))['guard']
reference = runpy.run_path(str(ROOT/'deployment/grid-locked/reference.py'))
BASE = dict(GRID_AUTO_UNLOCK_RISK_CYCLE='false', GRID_RESIDENT='locked-only')


@pytest.mark.parametrize('env,uid,interfaces,caps', [
    (dict(BASE, GRID_EXECUTION_MODE='live'), 886, ['lo'], 0),
    (dict(BASE, GRID_AUTO_UNLOCK_RISK_CYCLE='true'), 886, ['lo'], 0),
    (dict(BASE, GRID_SUBACCOUNT_API_SECRET='synthetic'), 886, ['lo'], 0),
    (BASE, 0, ['lo'], 0), (BASE, 886, ['lo','eth0'], 0), (BASE, 886, ['lo'], 1),
])
def test_no_authority(env, uid, interfaces, caps):
    guard(BASE, 886, ['lo'], 0)
    with pytest.raises(PermissionError):
        guard(env, uid, interfaces, caps)


@pytest.mark.parametrize('outer,inner', [
    ({'session':3},{}), ({'calculated':1500},{}), ({'version':'old'},{}),
    ({'calculated':700},{}), ({'kind':'wrong'},{}), ({},{'source':'signal_bot'}),
    ({},{'grid_lower':'2.1'}), ({},{'message_id':'x'}), ({},{'symbol':'BTCUSDT'}),
    ({},{'grid_lower':'NaN'}),
])
def test_private_reference(outer, inner):
    prices = list(map(Decimal, ['2','3','1','4']))
    key = reference['make_reference_id'](1000, *prices)
    x = reference['ReferenceSnapshot'](key, 'ETHUSDT', 1000, 1000, *prices,
                                       config_hash='v', source='internal_locked')
    session = dict(status='ACTIVE', pending_seq=None, session_id=4, updated_at_ms=1300)
    row = dict(session=4, version='v', calculated=1000, symbol='ETHUSDT',
               kind='numeric', snapshot=asdict(x))

    def read(data):
        return reference['decode'](data, session, 1400, 'v', 500, 200)

    assert read(row) == (x, 'VALID')
    assert read(dict(row, snapshot=None, kind='non_numeric')) == (None, 'NO_ACTIVE_REFERENCE')
    with pytest.raises(ValueError):
        read(dict(row, snapshot=dict(asdict(x), **inner), **outer))


def test_cold_gate_rate_limit_in_unit_section():
    from configparser import ConfigParser

    unit = ConfigParser()
    unit.read(ROOT / 'deployment/systemd/grid-custody-restore.service')
    assert unit['Unit']['StartLimitIntervalSec'] == '600'
    assert unit['Unit']['StartLimitBurst'] == '5'
    assert 'StartLimitIntervalSec' not in unit['Service']
    assert unit['Service']['Restart'] == 'on-failure'


def test_business_roles_read_only_execution_and_no_auto_unlock():
    import json

    overlay = json.loads((ROOT / 'deployment/grid-locked/business.json').read_text())
    for role in ('notifier', 'projector'):
        spec = overlay['services'][role + '-business']
        assert spec['environment']['GRID_EXECUTION_MODE'] == 'off'
        assert spec['environment']['GRID_AUTO_UNLOCK_RISK_CYCLE'] == 'false'
        assert not any('API_KEY' in k or 'SECRET' in k for k in spec['environment'])
        mounts = {v['target']: v for v in spec['volumes']}
        for suffix in ('', '-wal', '-shm'):
            assert mounts['/journal/live.db' + suffix]['read_only']
            assert mounts['/delivery/live.db' + suffix].get('read_only', False) == (role == 'projector')
        for path in ('/run/reader.json', '/run/role.json', '/business.py'):
            assert mounts[path]['read_only']
