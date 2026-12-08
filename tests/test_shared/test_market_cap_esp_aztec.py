"""同期回执验证ESP/AZTEC：精确合约、原108不变、失配CMC保持关闭。"""
import copy
import gzip
import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

from services.market_cap.hub import MarketCapHub

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / 'tests/fixtures/market_cap'
PROOF = FIXTURES / 'identity_esp_aztec_20261207.json'
EXPECTED = {'ESPUSDT': ('espresso', 39548, 'ESP'), 'AZTECUSDT': ('aztec', 39521, 'AZTEC')}


def registry():
    return json.loads((ROOT / 'services/market_cap/assets.json').read_text())


def proof():
    return json.loads(PROOF.read_text())


def original_bytes(record):
    raw = gzip.decompress((FIXTURES / record['raw_response_file']).read_bytes())
    assert hashlib.sha256(raw).hexdigest() == record['response_sha256']
    assert record['status'] == 200
    return raw


def source(record):
    return json.loads(original_bytes(record))


def at(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def test_original_108_objects_and_original_byte_prefix_are_unchanged():
    old = {key: value for key, value in registry().items() if key not in EXPECTED}
    assert len(old) == 108
    assert hashlib.sha256(json.dumps(old, sort_keys=True, separators=(',', ':')).encode()).hexdigest() == 'ffa68b5ea9eabb67517742aa0110ef655853ffdc33ecc37899d610b790b4e346'
    raw = (ROOT / 'services/market_cap/assets.json').read_bytes()
    assert hashlib.sha256(raw[:93743]).hexdigest() == '082f494da8a0fe92751cf96a2a33881014cd521626a0d2c4a3e56e340bc227d8'


def test_captured_raw_response_hashes_and_projections_are_original():
    for key, record in proof().items():
        if key == 'official_urls':
            continue
        if key == 'aztec_issuer':
            assert b'0xA27EC0006e59f245217Ff08CD52A7E8b169E62D2' in original_bytes(record)
            continue
        raw = source(record)
        if 'identity' in record:
            assert record['identity'] == {field: raw.get(field) for field in record['identity']}
        elif key == 'binance_coins':
            assert record['data'] == [row for row in raw['data'] if row['coin'] in ('ESP', 'AZTEC')]
        elif key == 'binance_futures':
            assert record['data'] == [row for row in raw['symbols'] if row['symbol'] in EXPECTED]
        else:
            assert record['data'] == (raw if key == 'cg_quotes' else raw['data'])


@pytest.mark.parametrize('pair', EXPECTED)
def test_precise_provider_identity_and_discrepant_secondary_are_bound_to_public_evidence(pair):
    assets, evidence = registry(), proof()
    assert pair in assets, f'{pair} is missing from verified registry'
    asset = assets[pair]
    cg_id, cmc_id, symbol = EXPECTED[pair]
    metadata = source(evidence['cg_' + cg_id])
    cg = next(row for row in source(evidence['cg_quotes']) if row['id'] == cg_id)
    cmc = next(row for row in source(evidence['cmc_quotes'])['data'] if row['id'] == cmc_id)
    quote = next(row for row in cmc['quote'] if row['symbol'] == 'USD')
    future = next(row for row in source(evidence['binance_futures'])['symbols'] if row['symbol'] == pair)
    assert asset['cg_id'] == metadata['id'] == cg['id'] == cg_id
    assert asset['cmc_id'] == cmc['id'] == cmc_id
    assert asset['symbol'] == metadata['symbol'].upper() == cg['symbol'].upper() == cmc['symbol'] == future['baseAsset'] == symbol
    assert asset['name'] == metadata['name'] == cg['name'] == cmc['name']
    assert asset['verified_at'] == '2026-12-07'
    assert future['contractType'] == 'PERPETUAL' and future['underlyingType'] == 'COIN'
    assert future['quoteAsset'] == 'USDT'
    assert evidence['official_urls'][pair] in asset['evidence']
    assert evidence['cg_' + cg_id]['url'] in asset['evidence']
    if pair == 'ESPUSDT':
        native = next(row for row in source(evidence['binance_coins'])['data'] if row['coin'] == 'ESP')
        assert native['name'] == asset['name']
        chains = {'ETH': 'ethereum', 'ARBITRUM': 'arbitrum-one'}
        for network in native['networkList']:
            chain = chains[network['network']]
            assert asset['contracts'][chain] == metadata['platforms'][chain] == network['contractAddress'].lower()
        assert asset['contracts']['arbitrum-one'] == cmc['platform']['token_address'].lower()
        assert asset['contracts']['ethereum'] == '0x031de51f3e8016514bd0963d0b2ab825a591db9a'
        assert cmc['platform']['slug'] == 'arbitrum'
        assert 'spain-coin' in asset['identity_notes']
    else:
        assert asset['contracts'] == {'ethereum': '0xa27ec0006e59f245217ff08cd52a7e8b169e62d2'}
        assert asset['contracts']['ethereum'] == metadata['platforms']['ethereum'] == cmc['platform']['token_address'].lower()
        assert cmc['platform']['slug'] == metadata['asset_platform_id'] == 'ethereum'
        assert evidence['aztec_issuer']['url'] in asset['evidence']
    assert cg['market_cap'] > 0 and quote['market_cap'] > 0
    assert cg['circulating_supply'] > 0 and cmc['circulating_supply'] > 0
    cap_difference = abs(cg['market_cap'] - quote['market_cap']) / cg['market_cap']
    supply_difference = abs(cg['circulating_supply'] - cmc['circulating_supply']) / cg['circulating_supply']
    comparison = asset['comparison']
    assert comparison['relative_difference'] == pytest.approx(cap_difference)
    assert comparison['supply_relative_difference'] == pytest.approx(supply_difference)
    assert comparison['max_relative_difference'] == .05
    assert min(cap_difference, supply_difference) > .05
    assert comparison['status'] == 'not_qualified' and asset['cmc_enabled'] is False
    assert 'circulating supply' in asset['fallback_disabled_reason']
    skew = abs(at(cg['last_updated']) - at(quote['last_updated']))
    assert comparison['provider_time_skew_seconds'] == skew <= comparison['max_provider_time_skew_seconds'] == 300
    assert abs(at(evidence['cg_quotes']['available_at']) - at(evidence['cmc_quotes']['available_at'])) < 1
    for provider, row, receipt, supply in (
        ('coingecko', cg, evidence['cg_quotes'], cg['circulating_supply']),
        ('coinmarketcap', quote, evidence['cmc_quotes'], cmc['circulating_supply']),
    ):
        assert at(receipt['started_at']) <= at(receipt['available_at'])
        assert 0 <= at(receipt['available_at']) - at(row['last_updated']) <= 300
        for field, expected in [('market_cap', row['market_cap']), ('circulating_supply', supply), ('observed_at', row['last_updated']), ('available_at', receipt['available_at']), ('body_sha256', receipt['response_sha256'])]:
            assert comparison[provider + '_' + field] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize('primary_failure', [False, True])
@pytest.mark.parametrize('wrong_id', [False, True])
async def test_original_responses_pass_real_fetch_collect_cache_and_fail_closed(tmp_path, monkeypatch, primary_failure, wrong_id):
    evidence = proof()
    now = at(evidence['cmc_quotes']['available_at'])
    monkeypatch.setattr('services.market_cap.hub.time.time', lambda: now)
    monkeypatch.delenv('COINGECKO_API_KEY', raising=False)
    monkeypatch.setenv('COINMARKETCAP_API_KEY', 'offline-replay')
    body = source(evidence['cg_quotes'])
    if wrong_id:
        body = copy.deepcopy(body)
        for row in body:
            # 保留同名同symbol，仅替换精确ID；不能用ticker匹配替代身份。
            row['id'] = 'spain-coin' if row['id'] == 'espresso' else 'same-name-wrong-aztec'
    calls = []

    class Response:
        status = 429 if primary_failure else 200
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def json(self):
            return body

    class Session:
        def get(self, url, **kwargs):
            calls.append(url)
            assert url == 'https://api.coingecko.com/api/v3/coins/markets'
            assert kwargs['params'] == {'vs_currency': 'usd', 'ids': 'espresso,aztec', 'per_page': 250}
            # 未通过5%契约的CMC必须在HTTP请求之前被过滤。
            return Response()

    path = tmp_path / 'cap.sqlite'
    hub = MarketCapHub(path, registry())
    hub.session = Session()
    try:
        result = await hub.collect([*EXPECTED, 'UNKNOWNUSDT'])
        assert set(result) == {*EXPECTED, 'UNKNOWNUSDT'}
        assert result['UNKNOWNUSDT']['missing_reason'] == 'asset_identity_unverified'
        for pair, (cg_id, cmc_id, _) in EXPECTED.items():
            row = result[pair]
            assert row['is_proxy'] is False
            if primary_failure or wrong_id:
                assert row['source'] == 'missing' and row['value'] == 0
                assert row['missing_reason'] == 'providers_unavailable_or_invalid'
                assert hub.cached(pair) is None
            else:
                assert row['source'] == 'cache_hit' and row['provider'] == 'coingecko'
                assert row['asset_id'] == cg_id
                assert row['value'] == next(q['market_cap'] for q in body if q['id'] == cg_id) > 0
                assert not hub.valid(pair, dict(row, asset_id='spain-coin'))
            assert not hub.valid(pair, dict(value=1, observed_at=now, provider='coinmarketcap', asset_id=str(cmc_id)))
        assert await hub.fetch('coinmarketcap', list(EXPECTED)) == {}
        assert len(calls) == 1
        assert await hub.collect([*EXPECTED, 'UNKNOWNUSDT']) == result
        assert len(calls) == 1
    finally:
        hub.close()
    reopened = MarketCapHub(path, registry())
    try:
        for pair in EXPECTED:
            assert reopened.read([pair])[pair]['source'] == result[pair]['source']
    finally:
        reopened.close()
