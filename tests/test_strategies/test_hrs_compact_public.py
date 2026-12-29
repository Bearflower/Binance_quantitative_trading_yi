import base64
from datetime import datetime, timezone
import hashlib
import json
import random
import bz2

import pytest

from strategies.hrs import decision_capture as capture


PUBLIC = 'public_market_response'
FLAG = 'HRS_COMPACT_PUBLIC_EVIDENCE'
AT = datetime(2026, 12, 12, tzinfo=timezone.utc)
PAYLOAD = dict(path='/fapi/v1/klines', params={}, response=['行情'] * 900)


class DB:
    def __init__(self):
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append(args)

    async def fetch_all(self, sql, key):
        fields = ('evidence_id', 'run_id', 'kind', 'symbol', 'event_time', 'available_at', 'payload_sha256')
        return [dict(zip(fields, next(row for row in self.calls if row[0] == key)))]


async def test_switch_keeps_original_identity_and_other_kinds(monkeypatch):
    db = DB()
    recorder = capture.DecisionRecorder(db)
    encoded, digest = capture.canonical_payload(PAYLOAD)
    async def write(kind):
        return await recorder.record('run', kind, PAYLOAD, as_of=AT, available_at=AT)
    monkeypatch.delenv(FLAG, raising=False)
    identity = await write(PUBLIC)
    assert db.calls[-1][-1] == encoded
    monkeypatch.setenv(FLAG, 'true')
    assert await write(PUBLIC) == identity and db.calls[-1][-1] == encoded
    monkeypatch.setenv(FLAG, '1')
    await write('market_input')
    assert db.calls[-1][-1] == encoded
    assert await write(PUBLIC) == identity
    assert db.calls[0][:-1] == db.calls[-1][:-1]
    stored = db.calls[-1][-1]
    assert len(stored) < len(encoded) and db.calls[-1][-2] == digest
    assert base64.b64decode(json.loads(stored)['__hrs_public_bz2__']['data']).startswith(b'BZh1')
    monkeypatch.delenv(FLAG)
    assert capture.restore_public_payload(stored, digest) == encoded
    assert capture.restore_public_payload(json.loads(stored), digest) == PAYLOAD
    assert capture.restore_public_payload(encoded, digest) == encoded


async def test_reserved_marker_is_never_accepted_as_raw(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    db = DB()
    with pytest.raises(ValueError):
        await capture.DecisionRecorder(db).record('run', PUBLIC, {'__hrs_public_bz2__': {}, 'path': '/'},
                                                   as_of=AT, available_at=AT)
    assert not db.calls


@pytest.mark.parametrize('size,compact', [(4095, False), (4096, True), (262144, True), (262145, False)])
def test_size_in_utf8_bytes(size, compact):
    encoded = capture.canonical_payload({'x': '中' + 'a' * (size - 11)})[0]
    assert len(encoded.encode()) == size
    assert (capture.compact_public_payload(encoded) != encoded) is compact


def test_expensive_encoding_falls_back():
    data = base64.b64encode(random.Random(3).randbytes(9000)).decode()
    encoded = capture.canonical_payload(dict(response=data))[0]
    assert capture.compact_public_payload(encoded) == encoded


@pytest.mark.parametrize('fault', ['version', 'bool', 'extra', 'outer', 'size', 'large', 'base64',
                                   'type', 'level', 'truncated', 'trailing', 'bomb', 'sha', 'canonical', 'marker'])
def test_invalid_envelope_is_blocked(fault):
    encoded, digest = capture.canonical_payload(PAYLOAD)
    wrapper = json.loads(capture.compact_public_payload(encoded))
    body = wrapper[capture.PUBLIC_MARKER]
    data = base64.b64decode(body['data'])
    if fault == 'version': body['version'] = 2
    if fault == 'bool': body['version'] = True
    if fault == 'extra': body['other'] = 1
    if fault == 'outer': wrapper['other'] = 1
    if fault == 'size': body['size'] = True
    if fault == 'large': body['size'] = 262145
    if fault == 'type': body['data'] = []
    if fault == 'base64': body['data'] = '!bad'
    if fault == 'level': body['data'] = base64.b64encode(bz2.compress(encoded.encode(), compresslevel=9)).decode()
    if fault == 'truncated': body['data'] = base64.b64encode(data[:-1]).decode()
    if fault == 'trailing': body['data'] = base64.b64encode(data + data).decode()
    if fault == 'bomb': body['data'] = base64.b64encode(bz2.compress(b'a' * 1000000, compresslevel=1)).decode()
    if fault == 'sha': digest = '0' * 64
    if fault in ('canonical', 'marker'):
        raw = (' ' + encoded if fault == 'canonical' else capture.canonical_payload(
            {capture.PUBLIC_MARKER: PAYLOAD})[0]).encode()
        digest = hashlib.sha256(raw).hexdigest()
        body.update(size=len(raw), data=base64.b64encode(bz2.compress(raw, compresslevel=1)).decode())
    with pytest.raises(ValueError):
        capture.restore_public_payload(wrapper, digest)


def test_oversized_base64_rejected_before_decode(monkeypatch):
    encoded, digest = capture.canonical_payload(PAYLOAD)
    wrapper = json.loads(capture.compact_public_payload(encoded))
    wrapper[capture.PUBLIC_MARKER]['data'] = 'A' * len(encoded.encode())
    monkeypatch.setattr(base64, 'b64decode', lambda *a, **kw: pytest.fail('超长输入不得解码'))
    with pytest.raises(ValueError):
        capture.restore_public_payload(wrapper, digest)


async def test_only_candidates_use_thread(monkeypatch):
    import asyncio
    import threading

    calls = []
    main = threading.get_ident()
    original = asyncio.to_thread

    async def dispatch(fn, *args, **kwargs):
        def run():
            assert threading.get_ident() != main
            calls.append(fn)
            return fn(*args, **kwargs)
        return await original(run)

    monkeypatch.setattr(asyncio, 'to_thread', dispatch)
    monkeypatch.setenv(FLAG, '1')
    recorder = capture.DecisionRecorder(DB())
    for size in (4095, 4096, 262144, 262145):
        await recorder.record('run', PUBLIC, {'x': '中' + 'a' * (size - 11)}, as_of=AT, available_at=AT)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_complete_inventory_keeps_sql_account_and_original_digest(monkeypatch):
    from ai_tuner.hrs_evidence_export import _bounded_decisions, _restore_public_row, DataBlocked
    db = DB()
    recorder = capture.DecisionRecorder(db)
    kind = 'funding_schedule_inventory'
    flag = 'HRS_COMPACT_FUNDING_INVENTORY'
    raw = dict(account_id='default', version='hrs_funding_inventory_v1', status='complete',
               observations=['abc123']*40000)
    async def write(payload, tag=kind):
        await recorder.record('inventory', tag, payload, as_of=AT, available_at=AT)
        return db.calls[-1]
    monkeypatch.delenv(flag, raising=False)
    old = await write(raw)
    monkeypatch.setenv(flag, '1')
    new = await write(raw)
    assert old[:-1] == new[:-1] and len(new[-1]) < len(old[-1])
    envelope = json.loads(new[-1])
    assert envelope['account_id'] == 'default'
    row = dict(kind=kind, payload=envelope, payload_sha256=new[-2])
    assert _bounded_decisions([row.copy()], 500000)[0][0]['payload'] == raw
    with pytest.raises(DataBlocked):
        _bounded_decisions([row.copy()], 4096)
    for invalid in (dict(envelope, account_id='other'), dict(envelope, extra=True)):
        with pytest.raises(DataBlocked):
            _restore_public_row(dict(row, payload=invalid))
    with pytest.raises(DataBlocked):
        _restore_public_row(dict(row, payload_sha256='a'*64))
    monkeypatch.setenv(flag, '0')
    streamed = dict(row, payload=new[-1])
    _restore_public_row(streamed)
    assert streamed['payload'] == old[-1]
    monkeypatch.setenv(flag, '1')
    assert (await write(raw, 'scan_start'))[-1] == old[-1]
    for item in (dict(raw,status='failed'), dict(raw,observations=['a'*1050000])):
        assert (await write(item))[-1] == capture.canonical_payload(item)[0]
    with pytest.raises(ValueError):
        await write(envelope)
