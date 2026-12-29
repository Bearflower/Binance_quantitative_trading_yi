import asyncio
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import yaml
from apscheduler import events
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from scripts.ops.mtpcs_slots import audit

START = datetime(2026, 12, 12, tzinfo=timezone.utc)
END = START.replace(hour=2)


@pytest.mark.asyncio
@pytest.mark.parametrize('strategy,minute', [('btc_eth',5), ('btc_eth_aggressive',10)])
@pytest.mark.parametrize('failed', [False, True])
async def test_real_schedule(monkeypatch, tmp_path, strategy, minute, failed):
    module = importlib.import_module('strategies.' + strategy + '.main')
    config = yaml.safe_load(Path(module.__file__).with_name('config.yaml').read_text())
    assert config['strategy']['schedule']['cron'] == f'{minute} * * * *'
    monkeypatch.setattr(module, 'initialize', AsyncMock(return_value=config))
    monkeypatch.setattr(module, 'setup_logging', lambda **kw: None)
    monkeypatch.setattr(module, 'run_strategy', AsyncMock(side_effect=asyncio.CancelledError))
    scheduler = AsyncIOScheduler()
    monkeypatch.setattr(module, 'AsyncIOScheduler', lambda: scheduler)
    path = tmp_path / 'slots'
    monkeypatch.setattr(module, 'JOURNAL_PATH', path)
    if failed:
        def fail(*args):
            raise OSError
        monkeypatch.setattr(scheduler, 'add_listener', fail)
    def launch():
        job_id = strategy + '_strategy'
        assert scheduler.get_job(job_id).func is module.run_strategy
        slot = START.replace(minute=minute)
        scheduler._dispatch_event(events.JobSubmissionEvent(events.EVENT_JOB_SUBMITTED, job_id, 'default', [slot]))
        scheduler._dispatch_event(events.JobExecutionEvent(events.EVENT_JOB_EXECUTED, job_id, 'default', slot))
    monkeypatch.setattr(scheduler, 'start', launch)
    with pytest.raises(asyncio.CancelledError):
        await module.main()
    module.run_strategy.assert_awaited_once()
    if failed:
        assert not path.exists()
    else:
        report = audit([path], strategy, minute, START, END)
        assert [r['status'] for r in report] == ['returned', 'unknown']


@pytest.mark.parametrize('statuses,expected', [
    (['submitted'], 'incomplete'), (['completed'], 'incomplete'),
    (['submitted', 'missed'], 'missed'), (['max_instances'], 'max_instances'),
    (['submitted','error'], 'error'), (['submitted','submitted','completed'], 'ambiguous'),
])
def test_slots(tmp_path, statuses, expected):
    path = tmp_path / 'records'
    rows = [dict(status=s, job_id='btc_eth_strategy', generation='a'*32,
                 scheduled_utc=START.replace(minute=5).isoformat()) for s in statuses]
    path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
    assert audit([path], 'btc_eth', 5, START, END)[0]['status'] == expected
    rows.append(dict(rows[0],generation='b'*32))
    path.write_text(''.join(json.dumps(r)+'\n' for r in rows))
    assert audit([path], 'btc_eth', 5, START, END)[0]['status'] == 'ambiguous'
    with pytest.raises(ValueError):
        audit([path], 'btc_eth', 10, START, END)
    path.write_text('{')
    with pytest.raises(ValueError):
        audit([path], 'btc_eth', 5, START, END)


def test_rotation_and_late_return(tmp_path):
    current, prior = tmp_path/'events', tmp_path/'events.1'
    row = dict(status='submitted', job_id='btc_eth_strategy', generation='a'*32,
               scheduled_utc=START.replace(minute=5).isoformat())
    prior.write_text(json.dumps(row))
    current.write_text(json.dumps(dict(row, status='completed', observed_utc=END.isoformat())))
    assert audit([current, prior], 'btc_eth', 5, START, END)[0]['status'] == 'returned'
    with pytest.raises(ValueError):
        audit([current, prior], 'btc_eth_aggressive', 5, START, END)


def test_duplicate_status_is_corrupt(tmp_path):
    path = tmp_path/'events'
    row = dict(status='submitted', job_id='btc_eth_strategy', generation='a'*32,
               scheduled_utc=START.replace(minute=5).isoformat())
    path.write_text(json.dumps(row)+'\n'+json.dumps(dict(row, status='error'))[:-1]+',"status":"completed"}')
    with pytest.raises(ValueError):
        audit([path], 'btc_eth', 5, START, END)
