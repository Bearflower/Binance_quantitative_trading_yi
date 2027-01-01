"""No real accounts or exchange access. All example fingerprints are synthetic."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ai_tuner.allocation import three_publication as tp
from scripts.ops.four_strategy import INVENTORY


class Snapshot:
    def __init__(self):
        self.previous = {}
        self.active = {}
        self.hrs = 0
        for sid in tp.MAIN:
            start = datetime(2027, 1, 13, tzinfo=tp.CST)
            row = dict(account_id=tp.ACCOUNT, strategy_id=sid, revision=7, mode='capped',
                       multiplier=1, ratio_cap='0.2', entry_ceiling='50', allow_add=False,
                       freeze_allocation=True, effective_at=start, expires_at=start+timedelta(days=31),
                       reason='simulation', created_at=start)
            self.active[sid] = row
            self.previous[sid] = dict(row, revision=6, effective_at=start-timedelta(days=30),
                                      expires_at=start+timedelta(days=1))

    async def fetchrow(self, sql, *args):
        if sql == INVENTORY:
            return dict(positions=self.hrs, claims=0, reservations=0, entry_permissions=0)
        return (self.active if sql == tp.ACTIVE_POLICY else self.previous).get(args[1])

    @asynccontextmanager
    async def transaction(self, *, isolation, readonly):
        assert readonly and isolation == 'repeatable_read'
        yield

    async def fetchval(self, sql, *args):
        return datetime(2027, 2, 1, 9, 30, tzinfo=tp.CST)


@pytest.fixture
def case(monkeypatch):
    db = Snapshot()
    monkeypatch.delenv('JANUARY_SETTLEMENT_PIN', raising=False)
    monkeypatch.delenv(tp.FEBRUARY_ENV, raising=False)
    january = dict(tp.JANUARY, history='a'*64,
                   policies={s: tp.risk_policy_digest(row) for s, row in db.previous.items()})
    monkeypatch.setattr(tp, 'JANUARY', january)
    monkeypatch.setattr(tp, 'JANUARY_PIN', tp.digest(january))
    caps = {name: '100' for name in (*tp.MAIN, 'hrs')}
    policy = SimpleNamespace(automatic_allocation=True, revision=8, account_id='default',
                             receipt_sha256='a'*64, payload=dict(entry_risk_ceilings_usdt=caps,
                             allocation_ceilings_usdt=caps, allocation_freeze_overrides={
                             s: dict(revision=7, policy_sha256=tp.risk_policy_digest(row))
                             for s, row in db.active.items()}))
    monkeypatch.setattr(tp, 'read_history_acceptance', AsyncMock(return_value=policy))
    return db, policy


@pytest.mark.asyncio
async def test_draft_does_not_activate(case, monkeypatch):
    db, policy = case
    draft = await tp.preview_february(db)
    assert draft['status'] == 'DRAFT_NOT_AUTHORIZED'
    assert draft['manifest']['period'] == '2027-02'
    assert draft['manifest']['retired_in_pool'] == '0'
    for month in (None, '2027-02', '2027-03'):
        with pytest.raises(ValueError):
            await tp.authorize(db, policy, month)
    monkeypatch.setenv(tp.FEBRUARY_ENV, draft['candidate_sha256'])
    assert await tp.authorize(db, policy, '2027-02') == {
        s: tp.risk_policy_digest(r) for s, r in db.active.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize('period', [None, '2027-01', '2027-03', '2028-02', '2027-2'])
async def test_replay(case, monkeypatch, period):
    db, policy = case
    monkeypatch.setenv(tp.FEBRUARY_ENV, (await tp.preview_february(db))['candidate_sha256'])
    with pytest.raises(ValueError):
        await tp.authorize(db, policy, period)


@pytest.mark.asyncio
@pytest.mark.parametrize('sid', tp.MAIN)
@pytest.mark.parametrize('field,value', [
    ('reason', 'changed'), ('revision', 8), ('account_id', 'other'), ('strategy_id', 'hrs'),
    ('multiplier', 0), ('ratio_cap', '0.19'), ('entry_ceiling', '49'), ('mode', 'reduced'),
    ('allow_add', True), ('freeze_allocation', False), ('created_at', None),
    ('expires_at', datetime(2027, 2, 12, tzinfo=tp.CST))])
async def test_final_recheck_rejects_drift(case, monkeypatch, sid, field, value):
    db, policy = case
    monkeypatch.setenv(tp.FEBRUARY_ENV, (await tp.preview_february(db))['candidate_sha256'])
    await tp.authorize(db, policy, tp.FEBRUARY)
    db.active[sid][field] = value
    with pytest.raises(ValueError):
        await tp.authorize(db, policy, tp.FEBRUARY)


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', ['wrong_pin', 'blank', 'dual', 'old', 'absent', 'hrs', 'history', 'uid'])
async def test_reject(case, monkeypatch, bad):
    db, policy = case
    pin = (await tp.preview_february(db))['candidate_sha256']
    monkeypatch.setenv(tp.FEBRUARY_ENV, {'wrong_pin': 'b'*64, 'blank': ''}.get(bad, pin))
    if bad == 'dual':
        monkeypatch.setenv('JANUARY_SETTLEMENT_PIN', tp.JANUARY_PIN)
    if bad == 'old':
        db.previous['btc_eth']['reason'] = 'other'
    if bad == 'absent':
        db.active.pop('new_coin')
    if bad == 'hrs':
        db.hrs = 1
    if bad == 'history':
        policy.receipt_sha256 = 'b'*64
    if bad == 'uid':
        policy.account_id = 'unexpected'
    with pytest.raises(ValueError):
        await tp.authorize(db, policy, tp.FEBRUARY)


@pytest.mark.asyncio
async def test_january_preserved(case, monkeypatch):
    db, policy = case
    db.active = db.previous
    monkeypatch.setenv('JANUARY_SETTLEMENT_PIN', tp.JANUARY_PIN)
    assert await tp.authorize(db, policy, '2027-01') == tp.JANUARY['policies']
    with pytest.raises(ValueError):
        await tp.authorize(db, policy, '2027-02')
