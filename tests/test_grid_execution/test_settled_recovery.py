from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from strategies.grid.execution.engine import GridEngine
from strategies.grid.execution.position_recovery import PositionLockRecovery
from strategies.grid.execution.risk import RiskStatus
from strategies.grid.execution.store import DecisionStore, migrate


@pytest.fixture
def journal(tmp_path):
    path = tmp_path / "recovery.sqlite"
    migrate(path)
    store = DecisionStore(path)
    store.conn.execute("INSERT INTO schema_meta VALUES('account_identity','classic:test')")
    epoch = store.create_epoch("decision")
    store.prepare_order(epoch, 0, "ENTRY", "BUY", Decimal(1700), Decimal(".01"), "eg-a")
    store.record_order("eg-a", "42", "CANCELED", 0)
    store.conn.execute("update grid_epoch set status='CLOSED' where id=?", (epoch,))
    yield store
    store.close()


@pytest.mark.asyncio
async def test_settled_technical_lock_needs_two_fresh_checks_and_retains_history(journal):
    store = journal
    engine = GridEngine(store, AsyncMock())
    engine._lock("exchange reconciliation failed")
    state = store.engine_state()
    recovery = PositionLockRecovery(store, AsyncMock())
    recovery.exchange.journal_identity.return_value = "classic:test"
    recovery._verify_flat = AsyncMock(return_value=frozenset())
    assert recovery.can_recover(state)
    now = state["updated_at_ms"]
    risk = SimpleNamespace(status=RiskStatus.ALLOW)
    stream = SimpleNamespace(ready=True)
    await recovery.check(state, risk, stream, now)
    assert store.engine_state()["state"] == "LOCKED"
    import asyncio
    await asyncio.sleep(.002)
    await recovery.check(state, risk, stream, now + 5000)
    assert store.engine_state()["state"] == "FLAT"
    assert store.conn.execute("select count(*) from schema_meta where key like 'grid_recovery:%'").fetchone()[0] == 1


def test_cleanup_keeps_original_lock_and_records_followup(journal):
    engine = GridEngine(journal, AsyncMock())
    engine._lock("exchange reconciliation failed")
    first = journal.engine_state()
    engine._lock("locked epoch requires reconciliation")
    assert journal.engine_state() == first
    assert journal.conn.execute("select count(*) from schema_meta where key like 'grid_lock_step:%'").fetchone()[0] == 2


@pytest.mark.parametrize("reason", ["risk: account_transfer", "risk: daily_loss",
                                   "foreign or unknown ETHUSDT ordinary order",
                                   "locked epoch requires reconciliation", "manual"])
def test_risk_foreign_and_unknown_roots_require_operator(journal, reason):
    journal.set_engine_state("LOCKED", reason)
    assert not PositionLockRecovery(journal, AsyncMock()).can_recover(journal.engine_state())


@pytest.mark.asyncio
async def test_repeated_recoveries_escalate_before_exchange_requests(journal):
    import json
    engine = GridEngine(journal, AsyncMock())
    engine._lock("exchange reconciliation failed")
    state = journal.engine_state()
    now = state["updated_at_ms"]
    journal.conn.executemany("INSERT INTO schema_meta VALUES(?,?)", [
        ("grid_recovery:1:1", json.dumps(dict(recovered_at_ms=now - 20000))),
        ("grid_recovery:2:2", json.dumps(dict(recovered_at_ms=now - 10000)))])
    recovery = PositionLockRecovery(journal, AsyncMock())
    recovery._verify_flat = AsyncMock()
    await recovery.check(state, SimpleNamespace(status=RiskStatus.ALLOW),
                         SimpleNamespace(ready=True), now)
    assert journal.engine_state()["lock_reason"] == "repeated technical recovery requires operator"
    recovery._verify_flat.assert_not_awaited()


def test_changed_journal_and_changed_lock_prevent_atomic_recovery(journal):
    engine = GridEngine(journal, AsyncMock())
    engine._lock("exchange reconciliation failed")
    state = journal.engine_state()
    digest = journal.recovery_journal_digest()
    journal.conn.execute("update order_intent set quantity='.02' where client_order_id='eg-a'")
    assert not journal.finish_position_recovery(state["updated_at_ms"], 1, 0,
        state["updated_at_ms"] + 5000, reason=state["lock_reason"], journal_digest=digest)
    assert journal.engine_state()["state"] == "LOCKED"
    journal.set_engine_state("LOCKED", "risk: account_transfer")
    assert not journal.finish_position_recovery(state["updated_at_ms"], 1, 0,
        state["updated_at_ms"] + 5000, reason=state["lock_reason"])


@pytest.mark.asyncio
@pytest.mark.parametrize("child", ["", "99"])
async def test_unsettled_protection_cannot_recover(journal, child):
    from strategies.grid.execution.position_recovery import RecoveryEvidenceError
    epoch = journal.latest_epoch()
    journal.conn.execute("INSERT INTO protection VALUES('eg-stop',?,'SELL','1600','CANCELED','3')", (epoch["id"],))
    exchange = AsyncMock()
    exchange.query_stop.return_value = dict(
        symbol="ETHUSDT", clientAlgoId="eg-stop", algoId=3, side="SELL",
        algoStatus="NEW", actualOrderId=child)
    with pytest.raises(RecoveryEvidenceError):
        await PositionLockRecovery(journal, exchange)._verify_terminal_protections(epoch)
