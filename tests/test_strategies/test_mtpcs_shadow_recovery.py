"""用合成的闭合 K 线复现跨三天的停采。"""
import datetime as dt
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from strategies.btc_eth.shadow import entry_ledger as ledger

AT = dt.datetime(2026, 12, 10)
HOUR = dt.timedelta(hours=1)


class Source:
    def __init__(self, gap=False):
        self.calls = []
        self.gap = gap

    async def get_klines(self, symbol, frame, *, closed_before_ms=None):
        self.calls.append(closed_before_ms)
        delta = int(ledger.FRAMES[frame].total_seconds()*1000)
        end = (closed_before_ms or 1797123600000)//delta*delta
        return [dict(open_time=end-i*delta, close_time=end-(i-1)*delta-1,
                     open=10, close=11, high=12, low=9, volume=2)
                for i in range(100, 0, -1) if not (frame == '1h' and i == self.gap)]


def setup():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE hours (at TEXT PRIMARY KEY, state TEXT, records TEXT)')
    strategies = [(None, SimpleNamespace(atr_filter=None, symbol_extreme_pause_until={})) for _ in ledger.VARIANTS]
    state = json.dumps(dict(positions={}, filters=ledger.save_filters(strategies)))
    db.execute('INSERT INTO hours VALUES (?,?,?)', ((AT-HOUR).isoformat(), state, '[]'))
    db.commit()
    return db, strategies


@pytest.mark.asyncio
async def test_stalled_collector_uses_earliest_due_hour_without_future_bars(monkeypatch):
    db, strategies = setup()
    source = Source()
    ev = AsyncMock(return_value={})
    monkeypatch.setattr(ledger, 'evaluate', ev)
    await ledger.collect_cycle(db, source, strategies, SimpleNamespace(), ['BTCUSDT'], AT+72*HOUR, .0005)
    assert source.calls == [1796860800000]*3
    assert ev.await_count == 2
    for bars in ev.await_args.args[3].values():
        assert len(bars) == 100 and bars[-1]['close_time'] < AT
    at, records = db.execute('select at,records from hours order by at desc limit 1').fetchone()
    assert at == AT.isoformat()
    assert all(r['replay'] for r in json.loads(records))


@pytest.mark.asyncio
@pytest.mark.parametrize('gap', [1, 55, 100])
async def test_incomplete_hour_never_moves_cursor_or_filters(gap, monkeypatch):
    db, strategies = setup()
    ev = AsyncMock()
    monkeypatch.setattr(ledger, 'evaluate', ev)
    with pytest.raises(RuntimeError, match='BTCUSDT/1h'):
        await ledger.collect_cycle(db, Source(gap), strategies, None, ['BTCUSDT'], AT, .0005)
    ev.assert_not_called()
    assert db.execute('select count(*) from hours').fetchone() == (1,)


@pytest.mark.asyncio
async def test_nonconsecutive_existing_ledger_must_not_advance():
    db, strategies = setup()
    db.execute("INSERT INTO hours SELECT ?,state,records FROM hours", ((AT-4*HOUR).isoformat(),))
    source = Source()
    with pytest.raises(RuntimeError, match='历史'):
        await ledger.collect_cycle(db, source, strategies, None, ['BTCUSDT'], AT, .0005)
    assert not source.calls


@pytest.mark.parametrize('before', [{}, {'pending': {'side': 1, 'stop': 9, 'target': 13}}])
def test_mixed_position_is_excluded_even_after_live_resumes(before):
    from ai_tuner.ops.mtpcs_shadow_summary import summarize

    signal = dict(direction='LONG', initial_stop_loss=9, tp1_price=13)
    bar = dict(open=10, high=11, low=10, close=10)
    row, _ = ledger.advance(before, signal, bar, .0005, replay=True)
    assert next(iter(row.values()))['replay']
    _, event = ledger.advance(row, None, dict(bar, high=14), .0005)
    assert event['replay'] and event['net_r'] > 0
    records = [dict(variant=v, symbol=str(s), candidate={}, arms=[], exits={})
               for v in ledger.VARIANTS for s in range(5)]
    records[0]['exits']['trend'] = event
    state = json.dumps(dict(positions={'btc_eth:0:trend': row}))
    stats = summarize([(AT.isoformat(), state, json.dumps(records))], AT.replace(tzinfo=dt.timezone.utc))
    assert all(not (a['closed'] or a['pending'] or a['open']) for a in stats['arms'])


def test_overheat_gap_carries_replay_marker():
    positions = {}
    signal = dict(direction='LONG', initial_stop_loss=9, tp1_price=13)
    record = dict(candidate=signal, replay=True, exits={})
    ledger.advance_overheat_study(positions, 'ETH', record, {}, .0005, 'start', blocked=False)
    record.update(candidate=None, replay=False)
    ledger.advance_overheat_study(positions, 'ETH', record, dict(open=8), .0005, 'start', blocked=None)
    assert len(record['exits']) == 2
    assert all(e['reason'] == 'entry_gap' and e['replay'] for e in record['exits'].values())


@pytest.mark.asyncio
async def test_last_offline_hour_is_still_replay(monkeypatch):
    db, strategies = setup()
    monkeypatch.setattr(ledger, 'evaluate', AsyncMock(return_value={}))
    await ledger.collect_cycle(db, Source(), strategies, SimpleNamespace(), ['BTCUSDT'], AT, .0005,
                               offline_replay=True)
    rows = db.execute('select records from hours order by at desc limit 1').fetchone()
    assert all(r['replay'] for r in json.loads(rows[0]))


@pytest.mark.asyncio
async def test_full_but_shifted_window_fails():
    bars = await Source().get_klines('BTCUSDT', '1h', closed_before_ms=1796860800000)
    bars[43] = bars[42]
    with pytest.raises(ledger.IncompleteMarket):
        ledger.check_window(bars, 'BTCUSDT', '1h', 1796860800000)
