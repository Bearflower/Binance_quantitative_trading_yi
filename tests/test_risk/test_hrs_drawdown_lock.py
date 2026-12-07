"""Durable remaining drawdown budget against isolated real PostgreSQL."""
import asyncio
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from shared.entry_risk_policy import EntryDenied, RiskPolicyStore
from shared.order_submission_authorization import authorize_submission, mark_transport_started
from strategies.hrs.drawdown_budget import build_drawdown_budget
from strategies.hrs.equity_evidence import canonical
from tests.test_risk.test_hrs_scoped_slots import runtime, pytestmark
from tests.test_risk.test_hrs_min_order_lock import enable, plan, proposal, attach_financial_receipt


async def publish_budget(r, *, daily_origin='10000'):
    r.payload['drawdown_budget'] = build_drawdown_budget(equity=D(10000), units=D(1),
        day_origin_nav=D(daily_origin), rolling_peak_nav=D(10000), account_id='test',
        segment_id='seg', daily_segment_id='seg', rolling_segment_id='seg',
        ledger_version=1, as_of=r.at).to_dict()
    encoded, digest = canonical(r.payload)
    await r.admin.execute('INSERT INTO trading.hrs_equity_evidence VALUES($1,$2,$3,$4,$4,$5::jsonb) ON CONFLICT DO NOTHING',
                          'test', digest, 'seg', r.at, encoded)
    await r.admin.execute('UPDATE trading.strategy_equity_gate SET evidence_sha256=$1', digest)


@pytest.mark.asyncio
async def test_minimum_order_cannot_raise_remaining_daily_room(runtime):
    r = runtime
    snapshot = await enable(r)
    await publish_budget(r, daily_origin='10300.5')
    sized, geometry = proposal(plan())
    assert sized.risk > D('.035172')
    with pytest.raises(EntryDenied) as caught:
        await r.store.reserve('hrs', 'A', 'a', sized, 2, snapshot, geometry=geometry)
    assert caught.value.reason_code == 'minimum_order_exceeds_drawdown_budget'
    assert await r.admin.fetchval('SELECT count(*) FROM trading.entry_risk_reservation') == 0


@pytest.mark.asyncio
async def test_concurrent_intents_cannot_spend_same_remaining_drawdown_room(runtime):
    r = runtime
    snapshot = await enable(r)
    await publish_budget(r, daily_origin='10300')
    sized, geometry = proposal(plan())
    stores = [RiskPolicyStore(SimpleNamespace(pool=r.pool), 'test') for _ in range(2)]
    captured = [await attach_financial_receipt(r, await snapshot(), symbol=sym, signal_id=sym)
                for sym in ('A', 'B')]
    async def fixed(index):
        return captured[index]
    outcomes = await asyncio.gather(*(stores[i].reserve('hrs', symbol, symbol, sized, 2,
        lambda i=i: fixed(i), geometry=geometry) for i, symbol in enumerate(('A', 'B'))),
        return_exceptions=True)
    assert sum(isinstance(value, str) for value in outcomes) == 1, outcomes
    denied = next(value for value in outcomes if isinstance(value, EntryDenied))
    assert denied.reason_code == 'minimum_order_exceeds_drawdown_budget'
    committed = await r.admin.fetchval('SELECT sum(pressure_risk) FROM trading.entry_risk_reservation')
    assert committed <= D('.520172')
    assert committed == D('.307851')


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['source', 'quantity', 'risk'])
async def test_last_http_authorization_rejects_changed_drawdown_evidence(runtime, change):
    r = runtime
    snapshot = await enable(r)
    sized, geometry = proposal(plan())
    client = await r.store.reserve('hrs', 'A', 'a', sized, 2, snapshot, geometry=geometry)
    decision = replace(r.store.reservation_audit['risk_decision'], client_order_id=client)
    transport_calls = []
    with pytest.raises(EntryDenied):
        async with r.store.submitting('hrs', client, risk_decision=decision):
            if change == 'source':
                await publish_budget(r, daily_origin='10001')
            else:
                column = 'quantity' if change == 'quantity' else 'pressure_risk'
                await r.admin.execute(f'UPDATE trading.entry_risk_reservation SET {column}={column}-.1 WHERE client_order_id=$1', client)
            await authorize_submission('POST', '/fapi/v1/order', {'symbol':'A'})
            transport_calls.append('POST')
    assert transport_calls == []
    assert await r.admin.fetchval('SELECT state FROM trading.entry_risk_reservation WHERE client_order_id=$1', client) == 'released'


@pytest.mark.asyncio
async def test_unknown_http_and_restart_keep_persistent_pending_risk(runtime):
    r = runtime
    snapshot = await enable(r)
    sized, geometry = proposal(plan())
    client = await r.store.reserve('hrs', 'A', 'a', sized, 2, snapshot, geometry=geometry)
    decision = replace(r.store.reservation_audit['risk_decision'], client_order_id=client)
    with pytest.raises(TimeoutError):
        async with r.store.submitting('hrs', client, risk_decision=decision):
            await authorize_submission('POST', '/fapi/v1/order', {'symbol':'A'})
            mark_transport_started('POST', '/fapi/v1/order', {'symbol':'A'})
            raise TimeoutError('unknown exchange acknowledgement')
    assert await r.admin.fetchval('SELECT state FROM trading.entry_risk_reservation WHERE client_order_id=$1', client) == 'submitting'
    restarted = RiskPolicyStore(SimpleNamespace(pool=r.pool), 'test')
    with pytest.raises(EntryDenied, match='parent unavailable'):
        await restarted.hrs_drawdown_budget(fee_rate=D('.0005'), pressure_slippage=D('.02'))
    # A new independently authorized observation restores readiness; unknown HTTP
    # occupancy must survive both the process restart and this evidence refresh.
    r.at = await r.admin.fetchval('SELECT clock_timestamp()')
    r.payload.update(as_of=r.at, available_at=r.at)
    await publish_budget(r)
    await r.admin.execute("UPDATE trading.strategy_equity_gate SET ready=true,allowed=true,as_of=$1,valid_until=$1::timestamptz+interval '120 seconds'", r.at)
    budget = await restarted.hrs_drawdown_budget(fee_rate=D('.0005'), pressure_slippage=D('.02'))
    assert D(budget['pending_risk']['A']) == decision.worst_loss
    assert D(budget['risk_limit']) == D(budget['gross_room']) - D(budget['existing_incremental_risk'])
    assert restarted.reservation_audit is None


async def install_midnight_clock(r, monkeypatch):
    """Real isolated PG queries with a deterministic database clock at midnight.

    Explicit search_path shadows only this UUID database's unqualified clock
    function; production SQL and its account locks remain unchanged.
    """
    from datetime import datetime, timezone
    import tests.test_risk.test_hrs_min_order_lock as financial_fixtures
    current = [datetime.now(timezone.utc).replace(hour=15,minute=59,second=59,microsecond=500000)]
    await r.admin.execute('''CREATE SCHEMA test_clock;
        CREATE TABLE test_clock.current_time(value timestamptz NOT NULL);
        CREATE FUNCTION test_clock.clock_timestamp() RETURNS timestamptz
          LANGUAGE sql VOLATILE AS 'SELECT value FROM test_clock.current_time';
        GRANT USAGE ON SCHEMA test_clock TO trading_user;
        GRANT SELECT ON test_clock.current_time TO trading_user;
        GRANT EXECUTE ON FUNCTION test_clock.clock_timestamp() TO trading_user;''')
    await r.admin.execute('INSERT INTO test_clock.current_time VALUES($1)', current[0])
    await r.admin.execute('SET search_path=test_clock,pg_catalog,public')
    await r.admin.execute('ALTER TABLE hrs.hrs_decision_evidence ALTER COLUMN recorded_at SET DEFAULT test_clock.clock_timestamp()')
    async def setup(connection):
        await connection.execute('SET ROLE trading_user; SET search_path=test_clock,pg_catalog,public')
    # asyncpg's setup runs on every checkout, including existing pool members.
    for holder in r.pool._holders:
        holder._setup = setup
    class FixtureDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return current[0].astimezone(tz) if tz is not None else current[0].replace(tzinfo=None)
    monkeypatch.setattr(financial_fixtures, 'datetime', FixtureDateTime)
    r.at = current[0]
    r.payload.update(as_of=r.at, available_at=r.at)
    await publish_budget(r)
    # Intentionally retain a pre-fix 120-second TTL across midnight: consumer
    # day validation must independently reject it after the daily origin expires.
    await r.admin.execute("UPDATE trading.strategy_equity_gate SET as_of=$1,valid_until=$1::timestamptz+interval '120 seconds'", r.at)
    return current


@pytest.mark.asyncio
@pytest.mark.parametrize('stage', ['reservation', 'final_http'])
async def test_previous_day_budget_cannot_cross_midnight_even_with_remaining_ttl(runtime, monkeypatch, stage):
    from datetime import timedelta
    r = runtime
    snapshot = await enable(r)
    clock = await install_midnight_clock(r, monkeypatch)
    sized, geometry = proposal(plan())
    client = await r.store.reserve('hrs', 'A', 'a', sized, 2, snapshot, geometry=geometry)
    decision = replace(r.store.reservation_audit['risk_decision'], client_order_id=client)
    async def cross_midnight():
        clock[0] += timedelta(seconds=1)
        await r.admin.execute('UPDATE test_clock.current_time SET value=$1', clock[0])
    if stage == 'reservation':
        await cross_midnight()
        base = await attach_financial_receipt(r, await snapshot(), symbol='B', signal_id='b')
        async def fixed():
            return base
        with pytest.raises(EntryDenied):
            await r.store.reserve('hrs', 'B', 'b', sized, 2, fixed, geometry=geometry)
        assert await r.admin.fetchval("SELECT count(*) FROM trading.entry_risk_reservation WHERE symbol='B'") == 0
    else:
        transport_calls = []
        with pytest.raises(EntryDenied):
            async with r.store.submitting('hrs', client, risk_decision=decision):
                await cross_midnight()
                await authorize_submission('POST', '/fapi/v1/order', {'symbol':'A'})
                transport_calls.append('POST')
        assert transport_calls == []
        assert await r.admin.fetchval('SELECT state FROM trading.entry_risk_reservation WHERE client_order_id=$1', client) == 'released'
