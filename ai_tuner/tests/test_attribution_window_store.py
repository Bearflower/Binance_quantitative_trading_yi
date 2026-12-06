"""Filesystem-only proof capture; no cache acceptance or cursor advancement."""
import importlib.util
import json
from pathlib import Path

import pytest

MODULE = Path(__file__).parents[1] / 'monitor/attribution_window_store.py'


def load():
    assert MODULE.exists(), 'raw attribution proof-window store required'
    spec = importlib.util.spec_from_file_location('window_store', MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def identity(**changes):
    return dict(account_id='default', uid_sha256='a'*64, account_mode='classic',
                endpoint='/fapi/v1/allAlgoOrders', parser_version='algo-v1',
                symbol='BTCUSDT', start_ms=1000, end_ms=2000, **changes)


def test_commit_preserves_pending_raw_rows_idempotently_without_reuse(tmp_path):
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    rows = [dict(algoId=1, symbol='BTCUSDT', algoStatus='NEW', actualOrderId='0')]
    first = store.commit(identity(), rows, observed_at_ms=2100, source_claimed_complete=True)
    assert store.commit(identity(), rows, observed_at_ms=2100, source_claimed_complete=True) == first
    records = store.read(identity())
    assert len(records) == 1
    assert records[0]['raw_rows'] == rows
    assert records[0]['cache_reusable'] is False
    assert records[0]['coverage_verified'] is False
    assert records[0]['source_claimed_complete'] is True
    assert not list(tmp_path.rglob('*cursor*'))


def test_terminal_and_empty_responses_never_create_negative_cache(tmp_path):
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    store.commit(identity(), [], observed_at_ms=2100, source_claimed_complete=True)
    store.commit(identity(), [dict(symbol='BTCUSDT', algoStatus='FINISHED', actualOrderId='12')],
                 observed_at_ms=2200, source_claimed_complete=True)
    assert all(not r['cache_reusable'] and not r['coverage_verified'] for r in store.read(identity()))
    assert len(store.read(identity())) == 2


def test_limit_response_cannot_even_record_effective_completeness(tmp_path):
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    rows = [dict(symbol='BTCUSDT', algoId=i) for i in range(1000)]
    store.commit(identity(), rows, observed_at_ms=2100, source_claimed_complete=True)
    record = store.read(identity())[0]
    assert record['possibly_truncated'] is True
    assert record['coverage_verified'] is False
    assert record['source_claimed_complete'] is True


def test_identity_and_source_versions_isolate_proofs(tmp_path):
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    base = identity()
    store.commit(base, [], observed_at_ms=2100)
    for key, value in [('account_id', 'other'), ('uid_sha256', 'b'*64), ('parser_version', 'algo-v2'),
                       ('symbol', 'ETHUSDT'), ('end_ms', 3000), ('account_mode', 'pm')]:
        other = dict(base, **{key:value})
        assert store.read(other) == []


def test_tampered_proof_is_rejected_not_silently_skipped(tmp_path):
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    path = store.commit(identity(), [], observed_at_ms=2100)
    record = json.loads(path.read_text())
    record['raw_rows'] = [{'algoId': 999}]
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='integrity'):
        store.read(identity())


def test_failed_publication_leaves_no_readable_progress(tmp_path, monkeypatch):
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    def fail(*args):
        raise OSError('simulated interruption before publish')
    monkeypatch.setattr(m.os, 'link', fail)
    with pytest.raises(OSError):
        store.commit(identity(), [], observed_at_ms=2100)
    assert store.read(identity()) == []
    assert not list(tmp_path.rglob('*.json'))
    assert not list(tmp_path.rglob('.pending-*'))


def test_invalid_inputs_cannot_publish(tmp_path):
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    for key, value in [('uid_sha256', 'bad'), ('start_ms', 2000), ('symbol', '../BTC'),
                       ('account_mode', 'unknown'), ('parser_version', '')]:
        with pytest.raises(ValueError):
            store.commit(dict(identity(), **{key:value}), [], observed_at_ms=2100)
    with pytest.raises(ValueError):
        store.commit(identity(), [{'symbol':'ETHUSDT'}], observed_at_ms=2100)
    with pytest.raises(ValueError):
        store.commit(identity(), [{'symbol':'BTCUSDT', 'value':float('nan')}], observed_at_ms=2100)
    assert not list(tmp_path.rglob('*.json'))


@pytest.mark.asyncio
async def test_cancel_before_commit_never_publishes_progress(tmp_path):
    import asyncio
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    entered = asyncio.Event()
    async def collect_then_commit():
        entered.set()
        await asyncio.Event().wait()
        store.commit(identity(), [], observed_at_ms=2100)
    task = asyncio.create_task(collect_then_commit())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.read(identity()) == []
    assert not list(tmp_path.rglob('*.json'))


def test_concurrent_duplicate_publish_and_reopen_preserve_one_receipt(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    def commit():
        return store.commit(identity(), [], observed_at_ms=2100)
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(lambda _: commit(), range(8)))
    assert len(set(paths)) == 1
    assert len(m.AttributionWindowStore(tmp_path).read(identity())) == 1


def test_integrity_checks_json_types_not_python_boolean_equality(tmp_path):
    m = load()
    store = m.AttributionWindowStore(tmp_path)
    path = store.commit(identity(), [], observed_at_ms=2100)
    record = json.loads(path.read_text())
    record['coverage_verified'] = 0
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='integrity'):
        store.read(identity())
