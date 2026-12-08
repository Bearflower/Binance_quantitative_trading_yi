"""Replay actual public quotes and prevent loss of the deployed identity registry."""
import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest
from services.market_cap.hub import MarketCapHub

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / 'tests/fixtures/market_cap'
EXPECTED = {'BERAUSDT':'berachain-bera','HANAUSDT':'hana-network',
            'WLFIUSDT':'world-liberty-financial','USELESSUSDT':'useless-3',
            'FIGHTUSDT':'fight-2','RIVERUSDT':'river'}


def registry():
    return json.loads((ROOT/'services/market_cap/assets.json').read_text())


def test_original_94_deployed_entries_survive_source_reconciliation():
    # ESPUSDT / AZTECUSDT 为本次补丁追加，不在原 108 中；排除后原 94 哈希应完整保留。
    original_scope = set(EXPECTED) | {'XLMUSDT','ZROUSDT','MEMEUSDT','POWERUSDT','CKBUSDT','AVAAIUSDT','1000XECUSDT','ESPORTSUSDT','ESPUSDT','AZTECUSDT'}
    old = {k:v for k,v in registry().items() if k not in original_scope}
    assert len(old) == 94
    assert hashlib.sha256(json.dumps(old,sort_keys=True,separators=(',',':')).encode()).hexdigest() == '214247d11e1452d367664c86c14f501f57435a26146903f0b92cd083e7ea214d'


@pytest.mark.parametrize('pair,cg_id', EXPECTED.items())
def test_identity_uses_native_chain_or_exact_contract_and_keeps_unverified_fallback_disabled(pair,cg_id):
    evidence = json.loads((FIXTURES/'identity_daily_six_20261202.json').read_text())
    asset = registry()[pair]
    provider = evidence['coingecko'][cg_id]
    assert asset['cg_id'] == provider['id'] == cg_id
    assert asset['symbol'] == provider['symbol'].upper() == pair[:-4]
    assert asset['cmc_enabled'] is False and asset['cmc_id'] is None
    assert 'not been verified' in asset['fallback_disabled_reason']
    if pair == 'BERAUSDT':
        native = next(x for x in evidence['binance_coin_metadata']['data'] if x['coin']=='BERA')
        assert native['networks'][0]['network'] == 'BERA'
        assert provider['platforms'] == {'':''}
        assert any(x['base']=='BERA' and x['target']=='USDT' and x['market']['identifier']=='binance' for x in provider['binance_tickers'])
    elif pair == 'WLFIUSDT':
        native = next(x for x in evidence['binance_coin_metadata']['data'] if x['coin']=='WLFI')
        chains = {'BSC':'binance-smart-chain','ETH':'ethereum','SOL':'solana'}
        for row in native['networks']:
            assert row['contractAddress'] == provider['platforms'][chains[row['network']]]
    else:
        native = next(x for x in evidence['binance_alpha']['data'] if x['symbol']==asset['symbol'])
        assert native['chainName'] == 'BSC'
        assert native['contractAddress'].lower() == asset['contracts']['binance-smart-chain'].lower() == provider['platforms']['binance-smart-chain'].lower()


@pytest.mark.asyncio
async def test_real_batch_quote_resolves_all_six_without_admitting_unknown_or_secondary(tmp_path,monkeypatch):
    receipt = json.loads((FIXTURES/'cg_daily_six_20261202.json').read_text())
    assert receipt['http_status']==200
    assert hashlib.sha256(receipt['body_utf8'].encode()).hexdigest()==receipt['body_sha256']
    body=json.loads(receipt['body_utf8'])
    now=datetime.fromisoformat(receipt['available_at']).timestamp()
    monkeypatch.setattr('services.market_cap.hub.time.time',lambda:now)
    monkeypatch.delenv('COINGECKO_API_KEY',raising=False)
    monkeypatch.delenv('COINMARKETCAP_API_KEY',raising=False)
    class Session:
        calls=0
        def get(self,url,**kwargs):
            self.calls+=1
            assert url==receipt['url'] and kwargs['params']==receipt['request_params']
            class Response:
                status=200
                async def __aenter__(self): return self
                async def __aexit__(self,*args): pass
                async def json(self): return body
            return Response()
    hub=MarketCapHub(tmp_path/'cache.sqlite',registry())
    hub.session=Session()
    try:
        quotes=await hub.collect([*EXPECTED,'UNKNOWNUSDT'])
        assert hub.session.calls==1
        for pair,cg in EXPECTED.items():
            row=quotes[pair]
            assert row['provider']=='coingecko' and row['asset_id']==cg
            assert row['value']>0 and row['is_proxy'] is False
        assert quotes['UNKNOWNUSDT']['missing_reason']=='asset_identity_unverified'
        # A primary outage cannot silently enable an unverified secondary mapping.
        assert all(not hub.valid(pair,dict(quotes[pair],provider='coinmarketcap')) for pair in EXPECTED)
    finally:
        hub.close()
