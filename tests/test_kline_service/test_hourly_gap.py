"""只回补已闭合的内部小时，且不得覆盖原行。"""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

H = 3600000
END = 1796860800000
TARGET = END - 6*H


def bar(t):
    return [t, "10", "13", "9", "11", "100", t+H-1, "1100", 15, "50", "550", "0"]


def utc(t):
    return datetime.fromtimestamp(t/1000, timezone.utc).replace(tzinfo=None)


@pytest.mark.parametrize("index,value", [(0,True),(1,"nan"),(2,"8"),(3,"0"),(5,"-1"),
                                         (6,TARGET+H),(7,"inf"),(8,1.5),(9,101),(10,1101)])
def test_invalid_hour_is_not_accepted(index, value, monkeypatch):
    from services.kline_service.core.hourly_gap import validated_hour
    from services.kline_service.core import hourly_gap
    monkeypatch.setattr(hourly_gap, 'utc_writer', lambda _: True)
    raw = bar(TARGET)
    raw[index] = value
    with pytest.raises(ValueError):
        validated_hour(raw, TARGET)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["ok", "collision", "invalid", "duplicate", "empty", "db_error", "manual", "fresh_error"])
async def test_fresh_write_has_priority_and_historical_conflicts_never_update(kind, monkeypatch):
    from services.kline_service.core import collector as mod
    from services.kline_service.core import hourly_gap

    now = utc(END + 60000)
    monkeypatch.setattr(mod, 'datetime', MagicMock(now=lambda: now.replace(tzinfo=timezone.utc)))
    monkeypatch.setattr(hourly_gap, 'utc_writer', lambda _: True)
    conn, db, api = AsyncMock(), MagicMock(), AsyncMock()
    db.get_connection.return_value.__aenter__ = AsyncMock(return_value=conn)
    db.get_connection.return_value.__aexit__ = AsyncMock(return_value=False)
    job = mod.KlineCollector(api, db)
    active = [bar(END-2*H), bar(END-H)]
    raw = bar(TARGET)
    if kind == 'invalid':
        raw[8] = 1.5
    api.get_klines.return_value = ([] if kind == 'empty' else [raw]) + (
        [raw] if kind == 'duplicate' else []) + [bar(END-4*H)] + active
    writes = []
    job.store_klines = AsyncMock(side_effect=lambda rows, **kw: writes.append([r.open_time for r in rows]) or 2)

    async def fetch(sql, args):
        if 'INSERT' in sql:
            assert writes == [[END-2*H, END-H]]
            assert 'DO NOTHING' in sql and 'UPDATE' not in sql
            assert args['open_time'] == utc(TARGET)
            writes.append('gap')
            if kind == 'db_error':
                raise TimeoutError()
            return [] if kind == 'collision' else [{'open_time': utc(TARGET)}]
        if 'SELECT *' in sql:
            return [{'open_price': 3}]
        return [dict(open_time=utc(t), close_time=utc(t+H-1)) for t in range(END-10*H, END, H)
                if t != TARGET]
    conn.fetch_all.side_effect = fetch
    if kind == "fresh_error":
        del job.store_klines
        job._batch_insert = AsyncMock(side_effect=TimeoutError())
        with pytest.raises(TimeoutError):
            await job.collect_recent("BTCUSDT", "1h", 120, repair_hour=True)
        assert not writes
        return
    n = await job.collect_recent("BTCUSDT", "1h", 120, repair_hour=kind!='manual')
    api.get_klines.assert_awaited_once()
    if kind == 'manual':
        conn.fetch_all.assert_not_awaited()
    else:
        assert api.get_klines.await_args.kwargs['start_time'] == TARGET
        assert writes[0] == [END-2*H, END-H]
        assert ('gap' in writes) == (kind in {'ok','collision','db_error'})
    assert n == (3 if kind == 'ok' else 2)
