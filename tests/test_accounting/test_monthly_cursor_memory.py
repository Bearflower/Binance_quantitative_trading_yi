import pytest
from scripts.collect_execution_facts import _monthly_frontier
from shared.accounting.account_cutover import coverage_watermark, FILL_SOURCES


class Stream:
    def __init__(self, rows):
        self.rows = rows

    async def consume_readonly(self, query, *args, consume):
        assert args == ('default', 'X', FILL_SOURCES[1])
        assert 'ORDER BY window_start_ms' in query
        for row in self.rows:
            consume(row)


def history():
    return [dict(account_id='default', symbol='X', income_type=None,
                 source=FILL_SOURCES[1], window_start_ms=i, covered_until_ms=i+1,
                 request_status='ok', page_complete=True) for i in range(100, 1700)]


@pytest.mark.asyncio
@pytest.mark.parametrize('gap', [None, 0, 511, 512, 513, 1023, 1599])
async def test_prefix(monkeypatch, gap):
    monkeypatch.setenv('TRADE_ACCOUNT_ID', 'default')
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS', '100')
    rows = history()
    if gap is not None:
        rows[gap]['page_complete'] = False
    expected = coverage_watermark(rows, 'default', 100, 1700, FILL_SOURCES, None, 'X')
    assert await _monthly_frontier(Stream(rows), 'default', 'X', 100, 1700) == expected


@pytest.mark.asyncio
async def test_unordered_or_interrupted(monkeypatch):
    monkeypatch.setenv('BINANCE_CLASSIC_CUTOVER_MS', '100')
    monkeypatch.setenv('TRADE_ACCOUNT_ID', 'default')
    with pytest.raises(ValueError, match='monthly_cursor_order'):
        await _monthly_frontier(Stream(history()[::-1]), 'default', 'X', 100, 1700)

    def interrupted():
        yield from history()
        raise TimeoutError

    with pytest.raises(TimeoutError):
        await _monthly_frontier(Stream(interrupted()), 'default', 'X', 100, 1700)


def test_healthcheck_isolated_process(tmp_path):
    import json
    import subprocess
    import sys
    import time
    path = tmp_path / 'health.json'
    now = int(time.time() * 1000)
    for row, code in [
        (dict(complete=True, observed_at_ms=now, common_covered_until_ms=now), 0),
        (dict(complete=False, observed_at_ms=now, common_covered_until_ms=now), 1),
        (dict(complete=True, observed_at_ms=now, common_covered_until_ms=now-121000), 1),
        (dict(complete=True, observed_at_ms=now+60000, common_covered_until_ms=now), 1),
    ]:
        path.write_text(json.dumps(row))
        result = subprocess.run([sys.executable, '-ISB', 'scripts/execution_facts_health.py',
                                 '--health-path', str(path)], timeout=5)
        assert result.returncode == code
