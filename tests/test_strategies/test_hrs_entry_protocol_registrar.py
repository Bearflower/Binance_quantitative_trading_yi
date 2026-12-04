import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from strategies.hrs import main as mod


@pytest.mark.asyncio
async def test_registrar_claims_under_account_fence_and_releases_before_sleep(monkeypatch):
    events=[]
    class Conn:
        @asynccontextmanager
        async def transaction(self):
            events.append('begin')
            yield
            events.append('commit')
        async def execute(self,sql,*args):
            assert '7183' in sql and args==('default',)
            events.append('fence')
    class Pool:
        @asynccontextmanager
        async def acquire(self):yield Conn()
    async def claim(db,client):
        assert events==['begin','fence']
        events.append('claim')
        return {'generation':1,'boot_id':'test'}
    async def sleep(delay):
        assert events==['begin','fence','claim','commit']
        assert delay==15
        raise asyncio.CancelledError()
    monkeypatch.setattr(mod,'claim_entry_protocol_runtime',claim,raising=False)
    monkeypatch.setattr(mod,'entry_protocol_sleep',sleep,raising=False)
    with pytest.raises(asyncio.CancelledError):
        await mod.run_entry_protocol_registrar(SimpleNamespace(pool=Pool()),
            SimpleNamespace(entry_capture_account_id='default'))


@pytest.mark.asyncio
async def test_registrar_failure_does_not_terminate_exit_monitoring(monkeypatch):
    monkeypatch.setattr(mod,'ProtectionObserver',lambda *a,**k:None)
    entered=asyncio.Event()
    stopped=asyncio.Event()
    async def registrar(*a):
        try:
            entered.set()
            await asyncio.Event().wait()
        finally:stopped.set()
    async def trade(*a):
        await entered.wait()
        return 'exits_running'
    monkeypatch.setattr(mod,'run_entry_protocol_registrar',registrar,raising=False)
    monkeypatch.setattr(mod,'run_with_equity_service',trade)
    result=await mod.run_with_protection_observer(SimpleNamespace(decision_recorder=None),object(),
        SimpleNamespace(entry_capture_slot='11111111-1111-4111-8111-111111111111'))
    assert result=='exits_running' and stopped.is_set()


@pytest.mark.asyncio
async def test_missing_slot_never_starts_boot_registrar(monkeypatch):
    registrar=AsyncMock()
    monkeypatch.setattr(mod,'run_entry_protocol_registrar',registrar,raising=False)
    monkeypatch.setattr(mod,'run_with_equity_service',AsyncMock(return_value='done'))
    assert await mod.run_with_protection_observer(SimpleNamespace(decision_recorder=None),object(),object())=='done'
    registrar.assert_not_awaited()
