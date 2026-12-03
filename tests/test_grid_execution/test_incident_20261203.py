import asyncio
import json
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from strategies.grid.execution.engine import GridEngine
from strategies.grid.execution.position_recovery import PositionLockRecovery, RecoveryEvidenceError
from strategies.grid.execution.store import DecisionStore, migrate
from strategies.grid.execution.stream import receive_frames


@pytest.fixture
def journal(tmp_path):
    path=tmp_path/'incident.sqlite';migrate(path);s=DecisionStore(path)
    epoch=s.create_epoch('decision');s.conn.execute("UPDATE grid_epoch SET status='CLOSED' WHERE id=?",(epoch,))
    s.conn.execute("INSERT INTO protection VALUES('eg-stop',?,'SELL','1563.79','CANCELED',NULL)",(epoch,))
    yield s
    s.close()


def terminal(**changes):
    row=dict(symbol='ETHUSDT',clientAlgoId='eg-stop',algoId=4000002234572785,
             side='SELL',triggerPrice='1563.79',algoStatus='EXPIRED',actualOrderId='',
             orderType='STOP_MARKET',workingType='MARK_PRICE',positionSide='BOTH',closePosition=True)
    return dict(row,**changes)


def test_protection_id_survives_status_only_update(journal):
    journal.record_protection('eg-stop','NEW','4000002234572785')
    journal.record_protection('eg-stop','CANCELED')
    assert journal.conn.execute('SELECT exchange_algo_id FROM protection').fetchone()[0]=='4000002234572785'
    with pytest.raises(ValueError):journal.record_protection('eg-stop','CANCELED','999')


@pytest.mark.asyncio
async def test_missing_terminal_id_is_recovered_from_full_owned_response(journal):
    ex=SimpleNamespace(query_stop=AsyncMock(return_value=terminal()))
    await PositionLockRecovery(journal,ex)._verify_terminal_protections(journal.latest_epoch())
    assert journal.conn.execute('SELECT exchange_algo_id FROM protection').fetchone()[0]=='4000002234572785'
    assert journal.conn.execute("SELECT count(*) FROM schema_meta WHERE key LIKE 'grid_protection_identity:%'").fetchone()[0]==1


@pytest.mark.asyncio
@pytest.mark.parametrize('changes',[{'triggerPrice':'1563.78'},{'clientAlgoId':'foreign'},
    {'side':'BUY'},{'workingType':'CONTRACT_PRICE'},{'closePosition':False},{'algoStatus':'NEW'},
    {'orderType':'LIMIT'},{'actualOrderId':'99'}])
async def test_missing_id_cannot_adopt_unowned_or_nonterminal_stop(journal,changes):
    ex=SimpleNamespace(query_stop=AsyncMock(return_value=terminal(**changes)))
    with pytest.raises(RecoveryEvidenceError):
        await PositionLockRecovery(journal,ex)._verify_terminal_protections(journal.latest_epoch())
    assert journal.conn.execute('SELECT exchange_algo_id FROM protection').fetchone()[0] is None


@pytest.mark.asyncio
async def test_reconciliation_error_retains_safe_type_and_code(journal,caplog):
    from shared.binance_api import BinanceAPIError
    engine=GridEngine(journal,AsyncMock())
    engine._reconcile_facts=AsyncMock(side_effect=BinanceAPIError(-1003,'private-test-secret'))
    assert not await engine.reconcile()
    record=journal.conn.execute("SELECT value FROM schema_meta WHERE key='grid_reconciliation_failure'").fetchone()
    assert record and json.loads(record[0])['api_code']==-1003
    assert 'BinanceAPIError' in caplog.text and 'private-test-secret' not in caplog.text


@pytest.mark.asyncio
async def test_reader_drains_all_frames_during_slow_business_callback():
    source=asyncio.Queue();calls=[]
    for n in range(3):source.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.TEXT,str(n),None))
    async def receive():calls.append(1);return await source.get()
    async with receive_frames(SimpleNamespace(receive=receive)) as next_frame:
        for _ in range(12):await asyncio.sleep(0)
        assert len(calls)==4
        assert [(await next_frame()).data for _ in range(3)]==['0','1','2']


@pytest.mark.asyncio
async def test_bounded_reader_overflow_fences_submission_and_is_not_silent():
    source=asyncio.Queue();unavailable=[]
    for n in range(4):source.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.TEXT,str(n),None))
    async with receive_frames(SimpleNamespace(receive=source.get),capacity=2,
                              on_unavailable=lambda:unavailable.append(True)) as next_frame:
        for _ in range(12):await asyncio.sleep(0)
        assert unavailable and not next_frame.connected()
        with pytest.raises(RuntimeError,match='overflow'):await next_frame()

@pytest.mark.asyncio
async def test_identity_repairs_are_atomic_across_all_parents(journal):
    epoch=journal.latest_epoch()['id']
    journal.conn.execute("INSERT INTO protection VALUES('eg-second',?,'SELL','1500','CANCELED',NULL)",(epoch,))
    ex=SimpleNamespace(query_stop=AsyncMock(side_effect=[terminal(),terminal(clientAlgoId='eg-second',triggerPrice='1500',algoStatus='NEW')]))
    with pytest.raises(RecoveryEvidenceError):
        await PositionLockRecovery(journal,ex)._verify_terminal_protections(journal.latest_epoch())
    assert journal.conn.execute('SELECT count(*) FROM protection WHERE exchange_algo_id IS NOT NULL').fetchone()[0]==0


@pytest.mark.asyncio
async def test_reader_shutdown_joins_pending_receive():
    ended=[]
    async def receive():
        try:await asyncio.Future()
        finally:ended.append(True)
    async with receive_frames(SimpleNamespace(receive=receive)):
        await asyncio.sleep(0)
    assert ended==[True]


@pytest.mark.asyncio
async def test_reader_failure_fences_ready_and_propagates():
    unavailable=[]
    async def receive():raise ConnectionError('test')
    async with receive_frames(SimpleNamespace(receive=receive),on_unavailable=lambda:unavailable.append(True)) as frame:
        await asyncio.sleep(0)
        assert unavailable and not frame.connected()
        with pytest.raises(ConnectionError):await frame()


def test_dashboard_soft_cooldown_uses_server_minute_but_preserves_hard_backoff():
    from strategies.grid.execution.request_budget import RequestBudget
    budget=RequestBudget(clock=lambda:10,ip_soft_limit=1500)
    budget.align_soft_cooldown_to_server_minute=True
    headers={'X-MBX-USED-WEIGHT-1M':'1596','Date':'Thu, 03 Dec 2026 01:07:48 GMT'}
    budget.observe(200,headers)
    assert budget.cooldown_until==23
    budget.observe(429,dict(headers,**{'Retry-After':'120'}))
    assert budget.cooldown_until==130
    budget.observe(200,headers)
    assert budget.cooldown_until==130


def test_dashboard_soft_cooldown_invalid_date_keeps_conservative_fallback():
    from strategies.grid.execution.request_budget import RequestBudget
    budget=RequestBudget(clock=lambda:10,ip_soft_limit=1500)
    budget.align_soft_cooldown_to_server_minute=True
    budget.observe(200,{'X-MBX-USED-WEIGHT-1M':'1596','Date':'invalid'})
    assert budget.cooldown_until==70
