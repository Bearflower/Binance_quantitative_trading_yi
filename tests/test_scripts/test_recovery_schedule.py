"""Only temporary receipts and simulated child processes, never a live receiver."""
import datetime as dt
import json
import subprocess
from unittest.mock import Mock

import pytest

from database.postgres.scripts import recovery_schedule as s


@pytest.fixture
def vault(tmp_path, monkeypatch):
    monkeypatch.setattr(s.client, 'VAULT', tmp_path)
    monkeypatch.setattr(s.time, 'sleep', Mock())
    today = dt.datetime(2026,12,17,8,tzinfo=s.CST)
    monkeypatch.setattr(s, 'now', lambda: today)
    monkeypatch.setattr(s.client.b.time, 'time', lambda: today.timestamp())
    m = dict(generation='a'*32, started=int(today.timestamp()) - 3600, fingerprint='f'*64)
    (tmp_path/'latest.json').write_text(json.dumps(m))
    (tmp_path/('a'*32+'.receipt')).write_text(json.dumps(m))
    return m


def test_transport_retry_without_leaking_arguments(vault, monkeypatch, capsys):
    cmd=['/usr/bin/ssh','secret',s.client.REMOTE,'ready']
    run=Mock(side_effect=[subprocess.CalledProcessError(255,cmd),subprocess.TimeoutExpired(cmd,300),None])
    monkeypatch.setattr(s.client,'run',run)
    assert s.main()==0
    out=capsys.readouterr().err
    assert 'ready' in out and 'secret' not in out and '255' in out
    assert run.call_count==3


@pytest.mark.parametrize('cmd,code,count',[
    (['/usr/bin/ssh',s.client.REMOTE,'fetch','secret'],255,3),
    (['/usr/bin/ssh',s.client.REMOTE,'verified'],1,1),
    (['/usr/bin/sandbox-exec','secret'],255,1),
    (['/usr/bin/hdiutil','secret'],1,1)])
def test_rejection_and_local_faults_stop(vault,monkeypatch,capsys,cmd,code,count):
    run=Mock(side_effect=subprocess.CalledProcessError(code,cmd))
    monkeypatch.setattr(s.client,'run',run)
    assert s.main()!=0 and run.call_count==count
    assert 'secret' not in capsys.readouterr().err


def test_stale_confirmed_not_success(vault,monkeypatch):
    monkeypatch.setattr(s.client,'run',Mock())
    tomorrow=s.now()+dt.timedelta(days=1)
    monkeypatch.setattr(s,'now',lambda:tomorrow)
    assert s.main()!=0


def test_receipt_mismatch_fails_closed(vault,monkeypatch):
    monkeypatch.setattr(s.client,'run',Mock())
    (s.client.VAULT/('a'*32+'.receipt')).write_text('{}')
    assert s.main()!=0


def test_calendar_covers_morning_and_preserves_hourly_checks():
    assert s.calendar_slots() == [dict(Minute=20)] + [
        dict(Hour=h, Minute=50) for h in range(2, 14)]


def test_lost_ack_rechecks_source_before_accepting_receipt(vault, monkeypatch):
    cmd = ['/usr/bin/ssh', s.client.REMOTE, 'verified']
    run = Mock(side_effect=[subprocess.CalledProcessError(255, cmd), None])
    monkeypatch.setattr(s.client, 'run', run)
    assert s.main() == 0
    assert run.call_count == 2
    s.time.sleep.assert_called_once_with(45)
