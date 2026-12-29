import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

MODULE = Path(__file__).parents[1] / 'monitor/classic_income_windows.py'
UID = 'a'*64


def load():
    assert MODULE.exists(), 'immutable native full-income window capture required'
    spec = importlib.util.spec_from_file_location('income_windows', MODULE)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def event(at=1500, kind='TRANSFER', amount='10', identifier=1):
    return dict(time=at, incomeType=kind, income=amount, tranId=identifier, asset='USDT', symbol='')


def make_client(m, monkeypatch, rows):
    client = m.ReadOnlyBinanceClient('key', 'secret', use_unified_account=False, instance_id='income-window')
    async def verify(client, **kwargs):
        return None
    async def uid(client, **kwargs):
        return UID
    calls = []
    async def request(method, endpoint, params=None, signed=True):
        calls.append((method, endpoint, params, signed))
        return [r for r in rows if params['startTime'] <= r['time'] <= params['endTime']]
    monkeypatch.setattr(m, 'verify_trading_mode', verify)
    monkeypatch.setattr(m, 'signed_spot_uid_sha256', uid)
    monkeypatch.setattr(client, '_request', request)
    return client, calls


async def capture(m, root, client, start=1000, end=2000):
    return await m.capture_income_window(client, root, account_id='default', expected_uid_sha256=UID,
                                        start_ms=start, end_ms=end, clock=lambda: 10)


@pytest.mark.asyncio
async def test_all_type_source_rows_and_exact_bounds_are_preserved(tmp_path, monkeypatch):
    m = load()
    rows = [event(1000), event(2000, 'REALIZED_PNL', '-2', 2)]
    client, calls = make_client(m, monkeypatch, rows)
    first = await capture(m, tmp_path, client)
    assert await capture(m, tmp_path, client) == first
    proof = m.read_contiguous_income(tmp_path, account_id='default', uid_sha256=UID, start_ms=1000, end_ms=2000)
    assert proof['raw_rows'] == rows
    assert proof['coverage_start_ms'] == 1000 and proof['coverage_end_ms'] == 2000
    assert proof['native_coverage_complete'] is True
    assert proof['financial_evidence_verified'] is False
    assert len(list(tmp_path.rglob('*.json'))) == 1
    assert calls[0][2] == dict(startTime=1000, endTime=2000, page=1, limit=1000)
    assert calls[0][3] is True
    assert not list(tmp_path.rglob('*cursor*'))


@pytest.mark.asyncio
async def test_unknown_nonzero_and_transport_failure_commit_nothing(tmp_path, monkeypatch):
    m = load()
    client, _ = make_client(m, monkeypatch, [event(kind='UNKNOWN')])
    with pytest.raises(ValueError, match='classic_cashflow_type_unclassified'):
        await capture(m, tmp_path, client)
    async def fail(*args, **kwargs):
        raise RuntimeError('secret should not surface')
    monkeypatch.setattr(client, '_request', fail)
    with pytest.raises(ValueError, match='classic_income_capture_failed:RuntimeError') as caught:
        await capture(m, tmp_path, client)
    assert 'secret' not in str(caught.value)
    assert not list(tmp_path.rglob('*.json'))


@pytest.mark.asyncio
async def test_overlapping_windows_deduplicate_exact_events_and_clip_coverage(tmp_path, monkeypatch):
    m = load()
    client, _ = make_client(m, monkeypatch, [event(1500), event(2200, 'INTERNAL_TRANSFER', '-3', 2)])
    await capture(m, tmp_path, client, 1000, 2000)
    await capture(m, tmp_path, client, 1500, 3000)
    proof = m.read_contiguous_income(tmp_path, account_id='default', uid_sha256=UID, start_ms=1200, end_ms=2500)
    assert len(proof['raw_rows']) == 2
    assert proof['coverage_start_ms'] == 1200 and proof['coverage_end_ms'] == 2500
    with pytest.raises(ValueError, match='coverage_gap'):
        m.read_contiguous_income(tmp_path, account_id='default', uid_sha256=UID, start_ms=999, end_ms=2500)
    with pytest.raises(ValueError, match='coverage_gap'):
        m.read_contiguous_income(tmp_path, account_id='default', uid_sha256='b'*64, start_ms=1200, end_ms=2500)


@pytest.mark.asyncio
@pytest.mark.parametrize('later', [[], [event(amount='11')]])
async def test_overlap_missing_or_changed_event_is_a_conflict(tmp_path, monkeypatch, later):
    m = load()
    client, _ = make_client(m, monkeypatch, [event()])
    await capture(m, tmp_path, client)
    client, _ = make_client(m, monkeypatch, later)
    await capture(m, tmp_path, client, 1400, 2500)
    with pytest.raises(ValueError, match='overlap_conflict'):
        m.read_contiguous_income(tmp_path, account_id='default', uid_sha256=UID, start_ms=1000, end_ms=2500)


@pytest.mark.asyncio
async def test_cancel_during_fetch_and_wrong_identity_publish_nothing(tmp_path, monkeypatch):
    m = load()
    client, _ = make_client(m, monkeypatch, [])
    entered = asyncio.Event()
    async def hang(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(client, '_request', hang)
    task = asyncio.create_task(capture(m, tmp_path, client))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async def wrong(*args, **kwargs):
        return 'b'*64
    monkeypatch.setattr(m, 'signed_spot_uid_sha256', wrong)
    with pytest.raises(ValueError, match='identity_mismatch'):
        await capture(m, tmp_path, client)
    assert not list(tmp_path.rglob('*.json'))


@pytest.mark.asyncio
async def test_page_two_failure_cannot_commit_page_one(tmp_path, monkeypatch):
    m = load()
    client, _ = make_client(m, monkeypatch, [])
    calls = []
    async def page(method, endpoint, params=None, signed=True):
        calls.append(params['page'])
        if params['page'] == 1:
            return [event(identifier=i) for i in range(1000)]
        raise TimeoutError('signed URL and secrets must not escape')
    monkeypatch.setattr(client, '_request', page)
    with pytest.raises(ValueError, match='classic_income_capture_failed:TimeoutError'):
        await capture(m, tmp_path, client)
    assert calls == [1, 2]
    assert not list(tmp_path.rglob('*.json'))


@pytest.mark.asyncio
async def test_adjacent_windows_empty_coverage_and_cross_window_identity_conflict(tmp_path, monkeypatch):
    m = load()
    client, _ = make_client(m, monkeypatch, [])
    await capture(m, tmp_path, client, 1000, 2000)
    await capture(m, tmp_path, client, 2001, 3000)
    assert m.read_contiguous_income(tmp_path, account_id='default', uid_sha256=UID,
                                   start_ms=1000, end_ms=3000)['raw_rows'] == []
    other = tmp_path / 'other'
    client, _ = make_client(m, monkeypatch, [event(1500)])
    await capture(m, other, client, 1000, 2000)
    client, _ = make_client(m, monkeypatch, [event(2500)])
    await capture(m, other, client, 2001, 3000)
    with pytest.raises(ValueError, match='duplicate_conflict'):
        m.read_contiguous_income(other, account_id='default', uid_sha256=UID, start_ms=1000, end_ms=3000)


@pytest.mark.asyncio
async def test_integrity_corruption_and_failed_publication(tmp_path, monkeypatch):
    m = load()
    client, _ = make_client(m, monkeypatch, [event()])
    path = await capture(m, tmp_path, client)
    record = json.loads(path.read_text())
    record['raw_rows'][0]['income'] = '20'
    path.write_text(json.dumps(record))
    with pytest.raises(ValueError, match='integrity_invalid'):
        m.read_contiguous_income(tmp_path, account_id='default', uid_sha256=UID, start_ms=1000, end_ms=2000)
    other = tmp_path / 'interrupted'
    def fail(*args):
        raise OSError('disk error')
    monkeypatch.setattr(m.os, 'link', fail)
    with pytest.raises(ValueError, match='classic_income_capture_failed:OSError'):
        await capture(m, other, client)
    assert not list(other.rglob('*.json'))
    assert not list(other.rglob('.pending-*'))


@pytest.mark.asyncio
async def test_wrong_client_and_future_window_never_fetch(tmp_path, monkeypatch):
    m = load()
    client, calls = make_client(m, monkeypatch, [])
    client.use_unified_account = True
    with pytest.raises(ValueError, match='readonly_production_client_required'):
        await capture(m, tmp_path, client)
    client.use_unified_account = False
    with pytest.raises(ValueError, match='request_time_invalid'):
        await capture(m, tmp_path, client, 1000, 11000)
    assert calls == []
    assert not list(tmp_path.rglob('*.json'))


@pytest.mark.asyncio
async def test_retention_gap_cannot_publish_empty_complete_receipt(tmp_path, monkeypatch):
    m=load();client,calls=make_client(m,monkeypatch,[])
    with pytest.raises(ValueError,match='classic_income_retention_gap'):
        await m.capture_income_window(client,tmp_path,account_id='default',expected_uid_sha256=UID,
            start_ms=1000,end_ms=2000,clock=lambda:100*86400)
    assert calls==[] and not list(tmp_path.rglob('*.json'))


@pytest.mark.asyncio
async def test_retention_boundary_is_inclusive_and_old_valid_receipts_remain_readable(tmp_path,monkeypatch):
    m=load();client,_=make_client(m,monkeypatch,[])
    await m.capture_income_window(client,tmp_path,account_id='default',expected_uid_sha256=UID,
        start_ms=1000,end_ms=2000,clock=lambda:89*86400+1)
    monkeypatch.setattr(m.time,'time',lambda:1000*86400)
    proof=m.read_contiguous_income(tmp_path,account_id='default',uid_sha256=UID,start_ms=1000,end_ms=2000)
    assert proof['native_coverage_complete'] is True


@pytest.mark.asyncio
async def test_reader_rejects_integrity_valid_receipt_outside_capture_retention(tmp_path,monkeypatch):
    m=load();client,_=make_client(m,monkeypatch,[])
    path=await capture(m,tmp_path,client)
    record=json.loads(path.read_text())
    record['request_started_at_ms']=record['observed_at_ms']=100*86400000
    record.pop('window_id')
    record['window_id']=m._digest(record)
    replacement=path.with_name(record['window_id']+'.json')
    replacement.write_text(json.dumps(record));path.unlink()
    with pytest.raises(ValueError,match='classic_income_window_integrity_invalid'):
        m.read_contiguous_income(tmp_path,account_id='default',uid_sha256=UID,start_ms=1000,end_ms=2000)
