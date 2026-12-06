from ai_tuner.ops import grid_shadow_check as module


def test_retry_rechecks_against_a_new_time_boundary(monkeypatch):
    calls = []
    def window(conn, now):
        calls.append(now)
        return {'latest_sample_ms': now - (70000 if len(calls) == 1 else 1000)}
    monkeypatch.setattr(module, 'market_window', window)
    monkeypatch.setattr(module.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(module.time, 'time', lambda: 200)
    report, stale = module.market_window_with_retry(object(), 100000)
    assert calls == [100000, 200000]
    assert not stale
    assert report['latest_sample_ms'] == 199000


def test_retry_retains_real_staleness_and_has_a_finite_wait(monkeypatch):
    sleeps = []
    monkeypatch.setattr(module, 'market_window', lambda conn, now: {'latest_sample_ms': 1000})
    monkeypatch.setattr(module.time, 'sleep', sleeps.append)
    monkeypatch.setattr(module.time, 'time', lambda: 200)
    report, stale = module.market_window_with_retry(object(), 100000)
    assert stale
    assert sleeps == [11]
