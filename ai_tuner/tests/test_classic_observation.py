"""Raw capture must remain independent from attribution and risk-state storage."""
import asyncio
import json
from pathlib import Path

import pytest

from shared.readonly_client import ReadOnlyBinanceClient

UID = 'a' * 64


class Client(ReadOnlyBinanceClient):
    def __init__(self):
        self.use_unified_account = False
        self.testnet = False
        self.base_url = 'https://fapi.binance.com'
        self._api_key = 'test-key'
        self.calls = []
        self.snapshot = dict(totalWalletBalance='100', totalMarginBalance='101',
                             totalUnrealizedProfit='1', availableBalance='95',
                             assets=[dict(asset='USDT', walletBalance='100', unrealizedProfit='1')])

    async def _request(self, method, path, *, signed):
        self.calls.append(path)
        assert method == 'GET' and signed is True
        if path == '/fapi/v1/accountConfig':
            return dict(canTrade=True, dualSidePosition=False, multiAssetsMargin=False)
        assert path == '/fapi/v3/account'
        return self.snapshot


def prepare(monkeypatch):
    from ai_tuner.monitor import classic_observation as module
    async def identity(client, *, require_classic_trading=False, require_classic_read=False):
        assert require_classic_read is True and require_classic_trading is False
        return UID
    monkeypatch.setattr(module, 'signed_spot_uid_sha256', identity)
    return module


@pytest.mark.asyncio
async def test_capture_is_pending_raw_fact_without_db_or_income(monkeypatch, tmp_path):
    module = prepare(monkeypatch)
    ticks = iter([1000.0, 1000.2])
    monkeypatch.setattr(module.time, 'time', lambda: next(ticks))
    client = Client()
    record = await module.capture_classic_observation(client, tmp_path, account_id='main', expected_uid_sha256=UID)
    assert record['status'] == 'PENDING_VERIFICATION'
    assert record['shadow_only'] is True and record['financial_evidence_verified'] is False
    assert record['observed_at_ms'] == 1000200
    assert record['request_started_at_ms'] == 1000000
    assert record['uid_sha256'] == UID
    assert record['raw_snapshot'] == client.snapshot
    assert record['margin_balance_usdt'] == '101'
    assert client.calls == ['/fapi/v1/accountConfig', '/fapi/v3/account']
    files = list(tmp_path.glob('classic-observations/*/*.json'))
    assert len(files) == 1 and json.loads(files[0].read_text()) == record
    assert 'cumulative_income_usdt' not in record
    assert not list(tmp_path.glob('**/account-risk-latest.json'))
    # Replaying the exact observation after restart is a no-op, not replacement.
    before = files[0].stat().st_ino
    assert module.append_classic_observation(tmp_path, record) == files[0]
    assert files[0].stat().st_ino == before


@pytest.mark.asyncio
async def test_identity_mismatch_prevents_snapshot(monkeypatch, tmp_path):
    module = prepare(monkeypatch)
    client = Client()
    with pytest.raises(ValueError, match='identity_mismatch'):
        await module.capture_classic_observation(client, tmp_path, account_id='main', expected_uid_sha256='b'*64)
    assert '/fapi/v3/account' not in client.calls
    assert not list(tmp_path.glob('**/*.json'))


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [('totalMarginBalance', 'NaN'), ('totalMarginBalance', '102'),
                                        ('assets', [dict(asset='BTC', walletBalance='1')])])
async def test_invalid_financial_fact_never_becomes_verified(monkeypatch, tmp_path, field, value):
    module = prepare(monkeypatch)
    client = Client()
    client.snapshot[field] = value
    record = await module.capture_classic_observation(client, tmp_path, account_id='main', expected_uid_sha256=UID)
    assert record['status'] == 'PENDING_VERIFICATION'
    assert record['snapshot_checks_passed'] is False
    assert record['reasons'] and record['financial_evidence_verified'] is False
    assert len(list(tmp_path.glob('**/*.json'))) == 1


@pytest.mark.asyncio
async def test_cancellation_releases_writer_and_no_incomplete_json(monkeypatch, tmp_path):
    module = prepare(monkeypatch)
    started = asyncio.Event()
    async def waiting_identity(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(module, 'signed_spot_uid_sha256', waiting_identity)
    task = asyncio.create_task(module.capture_classic_observation(Client(), tmp_path, account_id='main', expected_uid_sha256=UID))
    await started.wait()
    with pytest.raises(RuntimeError, match='writer_busy'):
        await module.capture_classic_observation(Client(), tmp_path, account_id='main', expected_uid_sha256=UID)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not list(tmp_path.glob('**/*.json'))
    module = prepare(monkeypatch)
    await module.capture_classic_observation(Client(), tmp_path, account_id='main', expected_uid_sha256=UID)
    assert len(list(tmp_path.glob('**/*.json'))) == 1


@pytest.mark.asyncio
async def test_tampered_record_cannot_replace_original(monkeypatch, tmp_path):
    module = prepare(monkeypatch)
    record = await module.capture_classic_observation(Client(), tmp_path, account_id='main', expected_uid_sha256=UID)
    record['margin_balance_usdt'] = '999'
    with pytest.raises(ValueError, match='digest'):
        module.append_classic_observation(tmp_path, record)
    assert json.loads(next(tmp_path.glob('**/*.json')).read_text())['margin_balance_usdt'] == '101'


@pytest.mark.asyncio
@pytest.mark.parametrize('attribute,value', [('testnet', True), ('use_unified_account', True),
                                            ('base_url', 'https://example.invalid')])
async def test_nonproduction_routes_fail_before_network(monkeypatch, tmp_path, attribute, value):
    module = prepare(monkeypatch)
    client = Client()
    setattr(client, attribute, value)
    with pytest.raises(ValueError, match='production_client_required'):
        await module.capture_classic_observation(client, tmp_path, account_id='main', expected_uid_sha256=UID)
    assert client.calls == []


@pytest.mark.asyncio
async def test_failed_atomic_publication_does_not_claim_durable_capture(monkeypatch, tmp_path):
    module = prepare(monkeypatch)
    def fail_link(*args):
        raise OSError('disk unavailable')
    monkeypatch.setattr(module.os, 'link', fail_link)
    with pytest.raises(OSError, match='disk unavailable'):
        await module.capture_classic_observation(Client(), tmp_path, account_id='main', expected_uid_sha256=UID)
    assert not list(tmp_path.glob('**/*.json'))
    assert not list(tmp_path.glob('**/.pending-*'))


@pytest.mark.asyncio
async def test_attribution_cancellation_cannot_cancel_independent_capture(monkeypatch, tmp_path):
    module = prepare(monkeypatch)
    started = asyncio.Event()
    release = asyncio.Event()
    async def slow_identity(*args, **kwargs):
        started.set()
        await release.wait()
        return UID
    monkeypatch.setattr(module, 'signed_spot_uid_sha256', slow_identity)
    capture = asyncio.create_task(module.capture_classic_observation(Client(), tmp_path, account_id='main', expected_uid_sha256=UID))
    attribution = asyncio.create_task(asyncio.Event().wait())
    await started.wait()
    attribution.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attribution
    release.set()
    record = await capture
    assert record['status'] == 'PENDING_VERIFICATION'
    assert len(list(tmp_path.glob('**/*.json'))) == 1
