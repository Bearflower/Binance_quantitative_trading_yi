"""Fake monotonic clocks: collection cooldown never changes evidence freshness."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from strategies.hrs.equity_service import HrsEquityService


@pytest.mark.asyncio
@pytest.mark.parametrize('prior,now,expected',[(None,0,[0,125]),(100,105,[130,255])])
async def test_run_waits_after_actual_completion_and_first_standalone_attempt_is_immediate(monkeypatch,prior,now,expected):
    import strategies.hrs.equity_service as module
    service=HrsEquityService(None,None,None,None)
    if prior is not None:service._last_refresh_completed=prior
    elapsed=[now];starts=[];waits=[]
    monkeypatch.setattr(module,'monotonic',lambda:elapsed[0])
    async def refresh():
        starts.append(elapsed[0]);elapsed[0]+=95
        service._last_refresh_completed=elapsed[0]
        if len(starts)==2:await service.close()
    async def wait_for(waiter,timeout):
        waiter.close();waits.append(timeout);elapsed[0]+=timeout
        raise asyncio.TimeoutError
    service.refresh=refresh
    monkeypatch.setattr(module.asyncio,'wait_for',wait_for)
    await service.run()
    assert starts==expected
    assert waits==([30] if prior is None else [25,30])


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel',[False,True])
async def test_actual_refresh_records_completion_on_denial_or_cancellation(monkeypatch,cancel):
    import strategies.hrs.equity_service as module
    elapsed=[10]
    async def fail(*args):
        elapsed[0]=105
        if cancel:raise asyncio.CancelledError
        raise RuntimeError('synthetic collection unavailable')
    db=SimpleNamespace(pool=object(),fetch_one=fail)
    service=HrsEquityService(db,None,None,None)
    service._deny=AsyncMock(return_value=dict(ready=False,allowed=False))
    monkeypatch.setattr(module,'monotonic',lambda:elapsed[0])
    if cancel:
        with pytest.raises(asyncio.CancelledError):await service.refresh()
    else:assert (await service.refresh())['ready'] is False
    assert service._last_refresh_completed==105
    assert not service._refresh_lock.locked()


@pytest.mark.asyncio
async def test_close_wakes_cooldown_without_starting_another_refresh(monkeypatch):
    import strategies.hrs.equity_service as module
    service=HrsEquityService(None,None,None,None)
    service._last_refresh_completed=100
    monkeypatch.setattr(module,'monotonic',lambda:105)
    service.refresh=AsyncMock()
    async def wait_for(waiter,timeout):
        assert timeout==25
        waiter.close();await service.close()
    monkeypatch.setattr(module.asyncio,'wait_for',wait_for)
    await service.run()
    service.refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_actual_successful_refresh_records_completion(monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import datetime,timezone
    import strategies.hrs.equity_service as module
    service=HrsEquityService(SimpleNamespace(pool=object(),fetch_one=AsyncMock(return_value=None)),None,None,None)
    elapsed=[10]
    monkeypatch.setattr(module,'monotonic',lambda:elapsed[0])
    service._history_acceptance=AsyncMock(return_value=None)
    service._capture=AsyncMock(return_value=dict(captured_at=datetime(2026,12,4,tzinfo=timezone.utc),inventory=[]))
    for name in ('_collect','_opening_fill_prefixes','_authenticate_order_owners','_funding_publication_evidence','_historical_marks'):
        setattr(service,name,AsyncMock())
    @asynccontextmanager
    async def locked():yield None
    service._locked=locked
    async def commit(*args):
        elapsed[0]=105
        return dict(ready=True,allowed=True)
    service._commit=commit
    assert (await service.refresh())['ready'] is True
    assert service._last_refresh_completed==105


@pytest.mark.asyncio
async def test_cancelling_background_cooldown_propagates_without_refresh(monkeypatch):
    import strategies.hrs.equity_service as module
    service=HrsEquityService(None,None,None,None)
    service._last_refresh_completed=100
    monkeypatch.setattr(module,'monotonic',lambda:105)
    service.refresh=AsyncMock();entered=asyncio.Event()
    async def wait_for(waiter,timeout):
        entered.set()
        await waiter
    monkeypatch.setattr(module.asyncio,'wait_for',wait_for)
    task=asyncio.create_task(service.run())
    await entered.wait();task.cancel()
    with pytest.raises(asyncio.CancelledError):await task
    service.refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreground_completion_during_cooldown_extends_background_wait(monkeypatch):
    import strategies.hrs.equity_service as module
    service=HrsEquityService(None,None,None,None)
    service._last_refresh_completed=100
    elapsed=[105];waits=[];starts=[]
    monkeypatch.setattr(module,'monotonic',lambda:elapsed[0])
    async def wait_for(waiter,timeout):
        waiter.close();waits.append(timeout);elapsed[0]+=timeout
        if len(waits)==1:service._last_refresh_completed=elapsed[0]
        raise asyncio.TimeoutError
    async def refresh():
        starts.append(elapsed[0]);await service.close()
    service.refresh=refresh
    monkeypatch.setattr(module.asyncio,'wait_for',wait_for)
    await service.run()
    assert waits==[25,30] and starts==[160]
