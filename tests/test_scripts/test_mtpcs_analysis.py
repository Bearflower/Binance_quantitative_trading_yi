import importlib
import json
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from apscheduler import events
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from scripts.ops.mtpcs_slots import audit
from shared.job_journal import JobJournal


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['btc_eth', 'btc_eth_aggressive'])
@pytest.mark.parametrize('case,expected', [('missing','data_gap'), ('caught','symbol_error'),
    ('throw','symbol_error'), ('empty','no_symbols'), ('fatal','run_error'), ('signal','signal'),
    ('none','no_signal')])
async def test_unchanged_execution_with_analysis_result(monkeypatch, name, case, expected):
    module = importlib.import_module(f'strategies.{name}.main')
    for key in ['binance_client', 'kline_service', 'notification_client']:
        monkeypatch.setattr(module, key, AsyncMock())
    monkeypatch.setattr(module, 'config', {})
    monkeypatch.setattr(module, 'load_ownership_config', lambda c: {'my_record_name': 'x'})
    monkeypatch.setattr(module, 'filter_owned_positions' if name == 'btc_eth' else 'filter_report_owned',
                        AsyncMock(return_value=({}, {})))
    persist = AsyncMock()
    monkeypatch.setattr(module, 'persist_signal', persist)
    result = dict(symbol='X', grade='D', reason={'caught':'执行异常: secret',
                  'missing':'1h K线数据不完整'}.get(case, '频率限制'))
    if case == 'signal':
        result.update(direction='LONG', skip_reason='not filled')
    strategy = SimpleNamespace(symbols=[] if case=='empty' else ['X'], db_manager=None,
        update_positions=AsyncMock(side_effect=RuntimeError if case=='fatal' else None),
        _sync_positions_with_exchange=AsyncMock(), state_reporting_enabled=False,
        execute_signal=AsyncMock(return_value=False), instance_id='test',
        analyze=AsyncMock(return_value=result, side_effect=ValueError if case=='throw' else None),
        build_positions_report=MagicMock(return_value=({}, {}, {})), _verified_legacy_positions={})
    monkeypatch.setattr(module,'strategy',strategy)
    assert await module.run_strategy() == expected
    strategy.update_positions.assert_awaited_once()
    assert strategy.execute_signal.await_count == persist.await_count == int(case == 'signal')


@pytest.mark.asyncio
async def test_analysis_whitelist_and_legacy(tmp_path):
    journal = JobJournal(tmp_path/'events')
    scheduler = AsyncIOScheduler()
    journal.start(scheduler)
    start = datetime(2026, 12, 13, tzinfo=timezone.utc)
    job = 'btc_eth_strategy'
    for i, value in enumerate(('no_signal', 'run_error', {'secret':'secret'}, 'secret', None)):
        slot = start + timedelta(hours=i,minutes=5)
        scheduler._dispatch_event(events.JobSubmissionEvent(events.EVENT_JOB_SUBMITTED, job,'default',[slot]))
        scheduler._dispatch_event(events.JobExecutionEvent(events.EVENT_JOB_EXECUTED, job,'default',slot,retval=value))
    await journal.close()
    assert 'secret' not in journal.path.read_text()
    records = audit([journal.path],'btc_eth',5,start,start+timedelta(hours=5))
    assert [r['analysis'] for r in records] == ['no_signal','run_error','unknown','unknown','unknown']
