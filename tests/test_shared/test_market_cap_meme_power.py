"""用真实双源回执验证 MEME/POWER 身份与缓存，保留未知资产的缺失分母。"""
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
PROOF = FIXTURES / 'identity_meme_power_20261207.json'
EXPECTED = {
    'MEMEUSDT': ('memecoin-2', 28301, 'Memecoin', '0xb131f4a55907b10d1f0a50d8ab8fa09ec342cd74'),
    'POWERUSDT': ('power-protocol', 39042, 'Power Protocol', '0x9dc44ae5be187eca9e2a67e33f27a4c91cea1223'),
}


def registry():
    return json.loads((ROOT / 'services/market_cap/assets.json').read_text())


def proof():
    return json.loads(PROOF.read_text())


def source(record):
    raw = gzip.decompress((FIXTURES / record['raw_response_file']).read_bytes())
    assert hashlib.sha256(raw).hexdigest() == record['response_sha256']
    return json.loads(raw)


def at(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def test_original_102_definitions_remain_unchanged():
    # ESPUSDT / AZTECUSDT 为本次补丁追加，不在原 108 中；排除后原 102 哈希应完整保留。
    original_scope = set(EXPECTED) | {'CKBUSDT','AVAAIUSDT','1000XECUSDT','ESPORTSUSDT','ESPUSDT','AZTECUSDT'}
    old = {key: value for key, value in registry().items() if key not in original_scope}
    assert len(old) == 102
    assert hashlib.sha256(json.dumps(old, sort_keys=True, separators=(',', ':')).encode()).hexdigest() == 'd8a39b10e09c8aa5b9fc82aecc1a20a5a971404a1d49f07cc55c4193377ca00a'


def test_raw_response_hashes_and_metadata_projections_match():
    evidence = proof()
    for cg_id, record in evidence['coingecko'].items():
        raw = source(record)
        assert raw['id'] == cg_id
        for field in ('id', 'symbol', 'name', 'platforms', 'asset_platform_id'):
            assert raw[field] == record['identity'][field]
        assert [row for row in raw['tickers'] if row['market']['identifier'] == 'binance'] == record['identity']['binance_tickers']
    assert source(evidence['quotes']) == evidence['quotes']['data']
    assert source(evidence['coinmarketcap'])['data'] == evidence['coinmarketcap']['data']


@pytest.mark.parametrize('pair', EXPECTED)
def test_verified_identity_and_fresh_dual_provider_comparison(pair):
    assets, evidence = registry(), proof()
    assert pair in assets, f'{pair} is missing from verified registry'
    asset = assets[pair]
    cg_id, cmc_id, name, contract = EXPECTED[pair]
    metadata = source(evidence['coingecko'][cg_id])
    cg = next(row for row in source(evidence['quotes']) if row['id'] == cg_id)
    cmc = next(row for row in source(evidence['coinmarketcap'])['data'] if row['id'] == cmc_id)
    quote = next(row for row in cmc['quote'] if row['symbol'] == 'USD')
    exchange = evidence['binance'][pair]
    assert asset['cg_id'] == metadata['id'] == cg['id'] == cg_id
    assert asset['cmc_id'] == cmc['id'] == cmc_id
    assert asset['symbol'] == metadata['symbol'].upper() == cg['symbol'].upper() == cmc['symbol'] == exchange['symbol'] == pair[:-4]
    assert asset['name'] == metadata['name'] == cg['name'] == cmc['name'] == exchange['name'] == name
    assert asset['contracts']['ethereum'].lower() == metadata['platforms']['ethereum'].lower() == cmc['platform']['token_address'].lower() == exchange['ethereum_contract'] == contract
    assert cmc['platform']['slug'] == metadata['asset_platform_id'] == 'ethereum'
    assert asset['verified_at'] == '2026-12-07' and asset['cmc_enabled'] is True
    assert {exchange['url'], evidence['coingecko'][cg_id]['url'], evidence['coinmarketcap']['url']} <= set(asset['evidence'])
    if pair == 'MEMEUSDT':
        assert any(row['base'] == 'MEME' and row['target'] == 'USDT' and row['coin_id'] == cg_id and row['market']['identifier'] == 'binance' for row in metadata['tickers'])
    else:
        assert '/support/announcement/detail/' in exchange['url']
    cap_difference = abs(cg['market_cap'] - quote['market_cap']) / cg['market_cap']
    supply_difference = abs(cg['circulating_supply'] - cmc['circulating_supply']) / cg['circulating_supply']
    assert cg['market_cap'] > 0 and quote['market_cap'] > 0
    assert cg['circulating_supply'] > 0 and cmc['circulating_supply'] > 0
    assert cap_difference <= .05 and supply_difference <= .05
    skew = abs(at(cg['last_updated']) - at(quote['last_updated']))
    assert skew == 10
    for observed, receipt in ((cg['last_updated'], evidence['quotes']), (quote['last_updated'], evidence['coinmarketcap'])):
        assert 0 <= at(receipt['available_at']) - at(observed) <= 300
    assert abs(at(evidence['quotes']['available_at']) - at(evidence['coinmarketcap']['available_at'])) <= 2
    comparison = asset['comparison']
    assert comparison['status'] == 'qualified'
    assert comparison['relative_difference'] == pytest.approx(cap_difference)
    assert comparison['supply_relative_difference'] == pytest.approx(supply_difference)
    assert comparison['max_relative_difference'] == .05
    assert comparison['max_provider_time_skew_seconds'] == 300
    assert comparison['provider_time_skew_seconds'] == skew
    for provider, row, receipt, supply in (
        ('coingecko', cg, evidence['quotes'], cg['circulating_supply']),
        ('coinmarketcap', quote, evidence['coinmarketcap'], cmc['circulating_supply']),
    ):
        assert comparison[provider + '_market_cap'] == row['market_cap']
        assert comparison[provider + '_circulating_supply'] == supply
        assert comparison[provider + '_observed_at'] == row['last_updated']
        assert comparison[provider + '_available_at'] == receipt['available_at']
        assert comparison[provider + '_body_sha256'] == receipt['response_sha256']
    assert comparison['at'] == evidence['coinmarketcap']['available_at']


@pytest.mark.asyncio
@pytest.mark.parametrize('provider', ['coingecko', 'coinmarketcap'])
@pytest.mark.parametrize('wrong_id', [False, True])
async def test_captured_quotes_fetch_collect_and_durable_cache(tmp_path, monkeypatch, provider, wrong_id):
    evidence = proof()
    now = at(evidence['coinmarketcap']['available_at'])
    monkeypatch.setattr('services.market_cap.hub.time.time', lambda: now)
    monkeypatch.delenv('COINGECKO_API_KEY', raising=False)
    monkeypatch.setenv('COINMARKETCAP_API_KEY', 'offline-replay-key')
    cg_body, cmc_body = source(evidence['quotes']), source(evidence['coinmarketcap'])
    if wrong_id:
        # 只改提供商 ID，保留同名同符号，确保不能依赖 ticker 误接缓存。
        cg_body, cmc_body = copy.deepcopy(cg_body), copy.deepcopy(cmc_body)
        for row in cg_body:
            row['id'] = 'similarly-named-' + row['id']
        for row in cmc_body['data']:
            row['id'] += 1000000
    calls = []

    class Response:
        def __init__(self, status, body):
            self.status, self.body = status, body
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def json(self):
            return self.body

    class Session:
        def get(self, url, **kwargs):
            calls.append(url)
            if 'api.coingecko.com/' in url:
                assert kwargs['params'] == {'vs_currency': 'usd', 'ids': 'memecoin-2,power-protocol', 'per_page': 250}
                return Response(200 if provider == 'coingecko' else 429, cg_body)
            assert url == 'https://pro-api.coinmarketcap.com/v3/cryptocurrency/quotes/latest'
            assert kwargs['params'] == {'id': '28301,39042'}
            assert kwargs['headers'] == {'X-CMC_PRO_API_KEY': 'offline-replay-key'}
            return Response(200, cmc_body)

    path = tmp_path / 'cap.sqlite'
    hub = MarketCapHub(path, registry())
    hub.session = Session()
    try:
        result = await hub.collect([*EXPECTED, 'UNKNOWNUSDT'])
        assert set(result) == {*EXPECTED, 'UNKNOWNUSDT'}
        assert result['UNKNOWNUSDT']['missing_reason'] == 'asset_identity_unverified'
        assert result['UNKNOWNUSDT']['value'] == 0 and result['UNKNOWNUSDT']['is_proxy'] is False
        for pair, (cg_id, cmc_id, _, _) in EXPECTED.items():
            row = result[pair]
            if wrong_id:
                assert row['source'] == 'missing'
                assert row['missing_reason'] == 'providers_unavailable_or_invalid'
                assert hub.cached(pair) is None
            else:
                assert row['source'] == 'cache_hit' and row['provider'] == provider
                assert row['asset_id'] == (cg_id if provider == 'coingecko' else str(cmc_id))
                expected_value = next(r['market_cap'] for r in cg_body if r['id'] == cg_id) if provider == 'coingecko' else next(r['quote'][0]['market_cap'] for r in cmc_body['data'] if r['id'] == cmc_id)
                assert row['value'] == expected_value > 0 and row['is_proxy'] is False
                assert not hub.valid(pair, dict(row, asset_id='wrong-same-name'))
        assert len(calls) == (1 if provider == 'coingecko' and not wrong_id else 2)
        count = len(calls)
        assert await hub.collect([*EXPECTED, 'UNKNOWNUSDT']) == result
        assert len(calls) == count
    finally:
        hub.close()
    reopened = MarketCapHub(path, registry())
    try:
        for pair in EXPECTED:
            assert reopened.read([pair])[pair]['source'] == ('missing' if wrong_id else 'cache_hit')
            if not wrong_id:
                assert reopened.cached(pair)['value'] == result[pair]['value']
    finally:
        reopened.close()
