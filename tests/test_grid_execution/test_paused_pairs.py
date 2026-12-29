from decimal import Decimal as D
from unittest.mock import AsyncMock

import pytest

from strategies.grid.execution.exchange import GridExchange
from strategies.grid.execution.fills import FillCoordinator
from strategies.grid.execution.store import DecisionStore, migrate
from strategies.grid.execution.planner import ExchangeFilters

LEVELS = tuple(map(D, ('1900', '1950', '2000')))
FILTERS = ExchangeFilters(D('.01'), D('.001'), D('.001'), D('5'))


def setup_store(tmp_path):
    path = tmp_path / 'pairs.db'
    migrate(path)
    store = DecisionStore(path)
    epoch = store.create_epoch('signal')
    store.prepare_order(epoch, 1, 'ENTRY', 'BUY', D('1950'), D('.02'), 'eg-source')
    store.record_order('eg-source', '1', 'FILLED', D('.02'))
    store.record_fill('eg-source', '1', '1', D('.02'), D('1950'))
    store.set_engine_state('PAUSED')
    return store, epoch


def test_paused_pair_cap_and_no_reverse_survive_restart(tmp_path):
    store, epoch = setup_store(tmp_path)
    pair = FillCoordinator(store).prepare_reverse(
        'eg-source', LEVELS, FILTERS.step_size, FILTERS.min_qty, FILTERS.min_notional,
        max_quantity=D('.0119'), reduce_only=True)
    assert pair.quantity == D('.011')
    path = tmp_path / 'pairs.db'
    store.close()
    store = DecisionStore(path)
    assert store.adjacent_level(store.get_order(pair.client_order_id), LEVELS) is None
    store.close()


@pytest.mark.asyncio
async def test_pause_limit_is_exchange_reduce_only():
    client = type('Client', (), {'use_unified_account': True})()
    client._request_once = AsyncMock(return_value={'status': 'NEW', 'orderId': 1})
    exchange = GridExchange(client)
    await exchange.place_limit('SELL', D('.01'), D('2000'), 'eg-pause', reduce_only=True)
    assert client._request_once.call_args.args[2]['reduceOnly'] == 'true'


def test_negative_pause_capacity_rejected_without_intent(tmp_path):
    store, _ = setup_store(tmp_path)
    with pytest.raises(ValueError):
        FillCoordinator(store).prepare_reverse('eg-source', LEVELS, D('.001'), D('.001'), D('5'),
                                               max_quantity=D('-1'), reduce_only=True)
    assert not store.active_orders()
    store.close()


@pytest.mark.asyncio
async def test_pause_rebuilds_only_reducing_pair_and_is_idempotent(tmp_path):
    from strategies.grid.execution.engine import GridEngine
    from strategies.grid.execution.paused_pairs import PausedPairs
    store, epoch = setup_store(tmp_path)
    store.conn.execute('UPDATE grid_epoch SET levels_json=? WHERE id=?', ('["1900","1950","2000"]', epoch))
    exchange = type('Exchange', (), {})()
    exchange.position = AsyncMock(return_value=[{'symbol': 'ETHUSDT', 'positionSide': 'BOTH', 'positionAmt': '.02'}])
    exchange.open_orders = AsyncMock(return_value=[])
    exchange.mark_price = AsyncMock(return_value=D('1960'))
    async def place(side, qty, price, client_id, **kwargs):
        row = dict(symbol='ETHUSDT', positionSide='BOTH', clientOrderId=client_id,
                   orderId=2, status='NEW', side=side, origQty=str(qty), executedQty='0',
                   price=str(price), reduceOnly=kwargs['reduce_only'])
        exchange.open_orders.return_value = [row]
        return row
    exchange.place_limit = AsyncMock(side_effect=place)
    engine = GridEngine(store, exchange)
    engine.reconcile = AsyncMock(return_value=True)
    manager = PausedPairs(engine)
    manager.set_mode(epoch, 'signal_pause:EARLY_WARNING_15M')
    assert await manager.maintain(epoch, FILTERS)
    assert exchange.place_limit.call_count == 1
    assert exchange.place_limit.call_args.kwargs['reduce_only'] is True
    assert await manager.maintain(epoch, FILTERS)
    assert exchange.place_limit.call_count == 1
    assert len(store.active_orders()) == 1
    manager.set_mode(epoch, 'signal_pause:VOLATILITY_ABNORMAL')
    assert not manager.enabled(epoch)
    store.close()


@pytest.mark.asyncio
async def test_pause_does_not_write_when_reconciliation_fails(tmp_path):
    from strategies.grid.execution.engine import GridEngine
    from strategies.grid.execution.paused_pairs import PausedPairs
    store, epoch = setup_store(tmp_path)
    exchange = type('Exchange', (), {})()
    exchange.place_limit = AsyncMock()
    engine = GridEngine(store, exchange)
    engine.reconcile = AsyncMock(return_value=False)
    manager = PausedPairs(engine)
    manager.set_mode(epoch, 'signal_pause:TREND_ACCELERATING')
    assert not await manager.maintain(epoch, FILTERS)
    exchange.place_limit.assert_not_called()
    store.close()


@pytest.mark.asyncio
async def test_pause_sweep_preserves_verified_reduce_only_pair(tmp_path, monkeypatch):
    from strategies.grid.execution.engine import GridEngine
    from strategies.grid.execution.paused_pairs import PausedPairs
    from strategies.grid.execution.fills import ProtectionCoordinator
    store, epoch = setup_store(tmp_path)
    pair = FillCoordinator(store).prepare_reverse('eg-source', LEVELS, D('.001'), D('.001'), D('5'),
                                                   max_quantity=D('.02'), reduce_only=True)
    store.record_order(pair.client_order_id, '2', 'NEW', D('0'))
    exchange = type('Exchange', (), {})()
    exchange.position = AsyncMock(return_value=[{'symbol': 'ETHUSDT', 'positionSide': 'BOTH', 'positionAmt': '.02'}])
    exchange.open_orders = AsyncMock(return_value=[dict(symbol='ETHUSDT', positionSide='BOTH',
        clientOrderId=pair.client_order_id, orderId=2, status='NEW', side='SELL',
        origQty='.02', executedQty='0', price='2000', reduceOnly=True)])
    exchange.cancel_order = AsyncMock(side_effect=AssertionError('must retain reducing pair'))
    engine = GridEngine(store, exchange)
    engine.reconcile = AsyncMock(return_value=True)
    monkeypatch.setattr(ProtectionCoordinator, 'ensure', AsyncMock(return_value=True))
    assert await engine.pause(epoch, stop_loss_low=D('1800'), stop_loss_high=D('2100'),
                              trigger='signal_pause:EARLY_WARNING_15M')
    exchange.cancel_order.assert_not_called()
    assert PausedPairs(engine).enabled(epoch)
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('position,executed,reduce_only,expected', [
    ('.012', '.008', True, True),
    ('.005', '.008', True, False),
    ('-.012', '.008', True, False),
    ('.012', '.008', False, False),
    ('0', '.008', True, False),
])
async def test_retained_pairs_use_remaining_qty_and_venue_reduce_only(tmp_path, position, executed, reduce_only, expected):
    from strategies.grid.execution.engine import GridEngine
    from strategies.grid.execution.paused_pairs import PausedPairs
    store, epoch = setup_store(tmp_path)
    pair = FillCoordinator(store).prepare_reverse('eg-source', LEVELS, D('.001'), D('.001'), D('5'),
                                                   max_quantity=D('.02'), reduce_only=True)
    store.record_order(pair.client_order_id, '2', 'PARTIALLY_FILLED', D(executed))
    exchange = type('Exchange', (), {})()
    exchange.position = AsyncMock(return_value=[{'positionSide': 'BOTH', 'positionAmt': position}])
    exchange.open_orders = AsyncMock(return_value=[dict(symbol='ETHUSDT', positionSide='BOTH',
        clientOrderId=pair.client_order_id, orderId=2, status='PARTIALLY_FILLED', side='SELL',
        origQty='.02', executedQty=executed, price='2000', reduceOnly=reduce_only)])
    keep, _, capacity = await PausedPairs(GridEngine(store, exchange)).retained(epoch)
    assert (pair.client_order_id in keep) == expected
    assert capacity >= 0
    store.close()


@pytest.mark.asyncio
async def test_reduce_only_position_race_releases_draft_without_exit(tmp_path):
    from strategies.grid.execution.engine import GridEngine
    from strategies.grid.execution.paused_pairs import PausedPairs
    from shared.binance_api import BinanceAPIError
    store, epoch = setup_store(tmp_path)
    store.conn.execute('UPDATE grid_epoch SET levels_json=? WHERE id=?', ('["1900","1950","2000"]', epoch))
    client = type('Client', (), {'use_unified_account': True})()
    client._request_once = AsyncMock(side_effect=BinanceAPIError(-2022, 'ReduceOnly Order is rejected.'))
    client._request = AsyncMock(side_effect=BinanceAPIError(-2013, 'Order does not exist.'))
    exchange = GridExchange(client)
    exchange.position = AsyncMock(return_value=[{'positionSide': 'BOTH', 'positionAmt': '.02'}])
    exchange.open_orders = AsyncMock(return_value=[])
    exchange.mark_price = AsyncMock(return_value=D('1960'))
    engine = GridEngine(store, exchange)
    engine.reconcile = AsyncMock(return_value=True)
    engine.exit_all = AsyncMock()
    manager = PausedPairs(engine)
    manager.set_mode(epoch, 'signal_pause:EARLY_WARNING_15M')
    assert await manager.maintain(epoch, FILTERS)
    assert store.engine_state()['state'] == 'PAUSED'
    assert not store.active_orders()
    assert not store.conn.execute('SELECT * FROM pair').fetchall()
    engine.exit_all.assert_not_called()
    client._request.assert_not_called()
    store.close()


@pytest.mark.asyncio
async def test_unknown_pause_write_persists_intent_and_lock(tmp_path):
    from strategies.grid.execution.engine import GridEngine
    from strategies.grid.execution.paused_pairs import PausedPairs
    from strategies.grid.execution.exchange import UnknownOrderResultError
    store, epoch = setup_store(tmp_path)
    store.conn.execute('UPDATE grid_epoch SET levels_json=? WHERE id=?', ('["1900","1950","2000"]', epoch))
    exchange = type('Exchange', (), {})()
    exchange.position = AsyncMock(return_value=[{'positionSide': 'BOTH', 'positionAmt': '.02'}])
    exchange.open_orders = AsyncMock(return_value=[])
    exchange.mark_price = AsyncMock(return_value=D('1960'))
    exchange.place_limit = AsyncMock(side_effect=UnknownOrderResultError('unknown'))
    engine = GridEngine(store, exchange)
    engine.reconcile = AsyncMock(return_value=True)
    manager = PausedPairs(engine)
    manager.set_mode(epoch, 'signal_pause:EARLY_WARNING_15M')
    assert not await manager.maintain(epoch, FILTERS)
    assert store.engine_state()['state'] == 'LOCKED'
    assert len(store.active_orders()) == 1
    assert store.active_orders()[0]['status'] == 'PREPARED'
    store.close()


def test_paused_pair_semantics_in_projection_snapshot(tmp_path):
    from strategies.grid.execution.pg_projection import read_snapshot
    store, epoch = setup_store(tmp_path)
    pair = FillCoordinator(store).prepare_reverse('eg-source', LEVELS, D('.001'), D('.001'), D('5'),
                                                   max_quantity=D('.02'), reduce_only=True)
    orders, _, _ = read_snapshot(tmp_path / 'pairs.db')
    projected = next(o for o in orders if o['client_order_id'] == pair.client_order_id)
    assert projected['pause_pair_source'] == 'eg-source'
    store.close()


def test_pause_pair_interval_configuration():
    from strategies.grid.execution.paused_pairs import pause_pair_interval
    assert pause_pair_interval({'GRID_PAUSED_PAIR_INTERVAL_SECONDS': '15'}) == 15
    for invalid in ('0', '-1', 'nan', 'inf', 'bad'):
        with pytest.raises(ValueError):
            pause_pair_interval({'GRID_PAUSED_PAIR_INTERVAL_SECONDS': invalid})
