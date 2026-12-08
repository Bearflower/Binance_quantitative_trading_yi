"""用同期公共原始响应绑定自然候选身份，禁止同名资产与供给失配回退。"""
import copy
import gzip
import hashlib
import json
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import pytest

from services.market_cap.hub import MarketCapHub

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / 'tests/fixtures/market_cap'
PROOF = FIXTURES / 'identity_natural_four_20261207.json'
EXPECTED = {
    'CKBUSDT': ('nervos-network', 4948, 'CKB', None),
    'AVAAIUSDT': ('ava-ai', 34116, 'AVA', 'DKu9kykSfbN5LBfFXtNNDPaX35o4Fv6vJ9FKk7pZpump'),
    '1000XECUSDT': ('ecash', 10791, 'XEC', None),
    'ESPORTSUSDT': ('yooldo-games', 37414, 'ESPORTS', '0xf39e4b21c84e737df08e2c3b32541d856f508e48'),
}


def registry():
    return json.loads((ROOT / 'services/market_cap/assets.json').read_text())


def proof():
    return json.loads(PROOF.read_text())


def source(record):
    raw = gzip.decompress((FIXTURES / record['raw_response_file']).read_bytes())
    assert hashlib.sha256(raw).hexdigest() == record['response_sha256']
    assert record['status'] == 200
    return json.loads(raw)


def at(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


def test_original_104_definitions_and_bytes_prefix_remain_unchanged():
    # ESPUSDT / AZTECUSDT 为本次补丁追加，不在原 108 中；排除后原 104 哈希应完整保留。
    original_scope = set(EXPECTED) | {'ESPUSDT', 'AZTECUSDT'}
    old = {key: value for key, value in registry().items() if key not in original_scope}
    assert len(old) == 104
    assert hashlib.sha256(json.dumps(old, sort_keys=True, separators=(',', ':')).encode()).hexdigest() == '3964e816d4c694994c7a64bf78d51bb8e9c4a6367381488a48a8777504ea5c47'
    raw = (ROOT / 'services/market_cap/assets.json').read_bytes()
    assert hashlib.sha256(raw[:83812]).hexdigest() == 'e1f135d9c87dd22fa126aee159f212a85d070e21eab65f80ac895f5bd5193935'


def test_all_raw_hashes_and_identity_projections_are_original():
    for key, record in proof().items():
        if key == 'binance_announcements':
            continue
        raw = source(record)
        if 'identity' in record:
            assert record['identity'] == {field: raw.get(field) for field in record['identity']}
        elif key == 'cg_list':
            assert record['data'] == [r for r in raw if r['id'] in {e[0] for e in EXPECTED.values()}]
        elif key == 'binance_futures':
            assert record['data'] == [r for r in raw['symbols'] if r['symbol'] in EXPECTED]
        elif key == 'binance_alpha':
            assert record['data'] == [r for r in raw['data'] if r['symbol'] in ('AVAAI', 'ESPORTS')]
        elif key == 'binance_coins':
            assert record['data'] == [r for r in raw['data'] if r['coin'] in ('CKB', 'XEC')]
        else:
            assert record['data'] == (raw if key == 'cg_quotes' else raw['data'])


@pytest.mark.parametrize('pair', EXPECTED)
def test_identity_binds_binance_chain_or_exact_contract_and_provider_native_symbols(pair):
    assets, evidence = registry(), proof()
    assert pair in assets, f'{pair} is missing from verified registry'
    asset = assets[pair]
    cg_id, cmc_id, symbol, contract = EXPECTED[pair]
    metadata = source(evidence['cg_' + cg_id])
    cg = next(r for r in source(evidence['cg_quotes']) if r['id'] == cg_id)
    cmc = next(r for r in source(evidence['cmc_quotes'])['data'] if r['id'] == cmc_id)
    future = next(r for r in source(evidence['binance_futures'])['symbols'] if r['symbol'] == pair)
    assert asset['cg_id'] == cg['id'] == metadata['id'] == cg_id
    assert asset['cmc_id'] == cmc['id'] == cmc_id
    assert asset['symbol'] == metadata['symbol'].upper() == cg['symbol'].upper() == cmc['symbol'] == symbol
    assert asset['name'] == metadata['name'] == cg['name']
    assert asset['verified_at'] == '2026-12-07'
    assert (future['contractType'], future['quoteAsset'], future['underlyingType']) == ('PERPETUAL', 'USDT', 'COIN')
    assert asset['binance_symbol'] == future['baseAsset']
    assert evidence['binance_futures']['url'] in asset['evidence']
    if contract:
        chain = 'solana' if pair == 'AVAAIUSDT' else 'binance-smart-chain'
        alpha = next(r for r in source(evidence['binance_alpha'])['data'] if r['symbol'] == future['baseAsset'])
        normalize = (lambda x: x) if chain == 'solana' else str.lower
        assert normalize(asset['contracts'][chain]) == normalize(metadata['platforms'][chain]) == normalize(cmc['platform']['token_address']) == normalize(alpha['contractAddress']) == contract
        assert alpha['chainName'] == ('Solana' if chain == 'solana' else 'BSC')
        assert evidence['binance_announcements'][pair] in asset['evidence']
        if pair == 'AVAAIUSDT':
            assert future['baseAsset'] == 'AVAAI' and asset['symbol'] == 'AVA'
            assert asset['cmc_id'] != 35156 and '35156' in asset['identity_notes']
    else:
        coin = next(r for r in source(evidence['binance_coins'])['data'] if r['coin'] == symbol)
        native = next(r for r in coin['networkList'] if r['network'] == symbol)
        assert not native['contractAddress'] and native['isDefault'] is True
        assert cmc['platform'] is None and metadata['platforms'] == {'': ''}
        assert not asset['contracts'] and asset['native_chain'] == cg_id
        assert urlparse(native['txUrl']).netloc in {urlparse(url).netloc for url in metadata['links']['blockchain_site']}
        if pair == '1000XECUSDT':
            assert asset['contract_multiplier'] == 1000 and future['baseAsset'] == '1000XEC'
            assert 'without multiplying' in asset['identity_notes']
    cg_value, cmc_value = cg['market_cap'], cmc['quote'][0]['market_cap']
    q = next(r for r in cmc['quote'] if r['symbol'] == 'USD')
    assert cg_value > 0 and cmc_value > 0 and cg['circulating_supply'] > 0 and cmc['circulating_supply'] > 0
    cap_diff = abs(cg_value - cmc_value) / cg_value
    supply_diff = abs(cg['circulating_supply'] - cmc['circulating_supply']) / cg['circulating_supply']
    comparison = asset['comparison']
    assert comparison['relative_difference'] == pytest.approx(cap_diff)
    assert comparison['supply_relative_difference'] == pytest.approx(supply_diff)
    assert comparison['max_relative_difference'] == .05
    skew = abs(at(cg['last_updated']) - at(q['last_updated']))
    assert comparison['provider_time_skew_seconds'] == skew <= comparison['max_provider_time_skew_seconds'] == 300
    assert abs(at(evidence['cg_quotes']['available_at']) - at(evidence['cmc_quotes']['available_at'])) < 1
    for provider, row, receipt, amount in (
        ('coingecko', cg, evidence['cg_quotes'], cg['circulating_supply']),
        ('coinmarketcap', q, evidence['cmc_quotes'], cmc['circulating_supply']),
    ):
        assert 0 <= at(receipt['available_at']) - at(row['last_updated']) <= 300
        assert comparison[provider + '_market_cap'] == row['market_cap']
        assert comparison[provider + '_circulating_supply'] == amount
        assert comparison[provider + '_observed_at'] == row['last_updated']
        assert comparison[provider + '_available_at'] == receipt['available_at']
        assert comparison[provider + '_body_sha256'] == receipt['response_sha256']
    qualified = max(cap_diff, supply_diff) <= .05
    assert asset['cmc_enabled'] is qualified
    assert comparison['status'] == ('qualified' if qualified else 'not_qualified')
    if not qualified:
        assert pair == 'ESPORTSUSDT' and 'circulating supply' in asset['fallback_disabled_reason']


@pytest.mark.asyncio
@pytest.mark.parametrize('primary_failure', [False, True])
@pytest.mark.parametrize('wrong_ids', [False, True])
async def test_actual_responses_follow_fetch_collect_cache_and_fail_closed(tmp_path, monkeypatch, primary_failure, wrong_ids):
    evidence = proof()
    monkeypatch.setattr('services.market_cap.hub.time.time', lambda: at(evidence['cmc_quotes']['available_at']))
    monkeypatch.delenv('COINGECKO_API_KEY', raising=False)
    monkeypatch.setenv('COINMARKETCAP_API_KEY', 'offline')
    cg, cmc = source(evidence['cg_quotes']), source(evidence['cmc_quotes'])
    if wrong_ids:
        cg, cmc = copy.deepcopy(cg), copy.deepcopy(cmc)
        for row in cg:
            row['id'] = 'wrong-name-' + row['id']
        for row in cmc['data']:
            # 名称和symbol保留真实值，Ava专门注入另一个同名资产ID。
            row['id'] = 35156 if row['id'] == 34116 else row['id'] + 1000000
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
            calls.append((url, kwargs['params']))
            if 'api.coingecko.com/' in url:
                assert set(kwargs['params']['ids'].split(',')) == {e[0] for e in EXPECTED.values()}
                return Response(429 if primary_failure else 200, cg)
            assert set(kwargs['params']['id'].split(',')) == {'4948', '34116', '10791'}
            return Response(200, cmc)

    path = tmp_path / 'cap.sqlite'
    hub = MarketCapHub(path, registry())
    hub.session = Session()
    try:
        result = await hub.collect([*EXPECTED, 'UNKNOWNUSDT'])
        assert len(result) == 5 and result['UNKNOWNUSDT']['missing_reason'] == 'asset_identity_unverified'
        for pair, (cg_id, cmc_id, _, _) in EXPECTED.items():
            row = result[pair]
            assert row['is_proxy'] is False
            missing = wrong_ids or primary_failure and pair == 'ESPORTSUSDT'
            if missing:
                assert row['source'] == 'missing' and row['value'] == 0
                assert hub.cached(pair) is None
            else:
                provider = 'coinmarketcap' if primary_failure else 'coingecko'
                assert row['source'] == 'cache_hit' and row['provider'] == provider
                assert row['asset_id'] == (str(cmc_id) if primary_failure else cg_id)
                expected = next(r['quote'][0]['market_cap'] for r in cmc['data'] if r['id'] == cmc_id) if primary_failure else next(r['market_cap'] for r in cg if r['id'] == cg_id)
                assert row['value'] == expected > 0
                assert not hub.valid(pair, dict(row, asset_id='same-name-wrong-id'))
                if pair == 'AVAAIUSDT':
                    assert not hub.valid(pair, dict(row, provider='coinmarketcap', asset_id='35156'))
                if pair == 'ESPORTSUSDT':
                    assert not hub.valid(pair, dict(row, provider='coinmarketcap', asset_id='37414'))
        assert len(calls) == (2 if primary_failure or wrong_ids else 1)
        count = len(calls)
        assert await hub.collect([*EXPECTED, 'UNKNOWNUSDT']) == result
        assert len(calls) == count
    finally:
        hub.close()
    reopened = MarketCapHub(path, registry())
    try:
        for pair in EXPECTED:
            assert reopened.read([pair])[pair]['source'] == result[pair]['source']
    finally:
        reopened.close()
