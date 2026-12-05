"""Bind observed gaps to public identity evidence, never similarly named assets."""
import json
from pathlib import Path
import pytest
from services.market_cap.hub import MarketCapHub

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT/'tests/fixtures/market_cap/identity_xlm_zro_20261205.json'

@pytest.mark.parametrize('pair,identity', [('XLMUSDT','stellar'), ('ZROUSDT','layerzero')])
def test_registry_matches_verified_provider_and_binance_ticker(pair,identity):
    registry = json.loads((ROOT/'services/market_cap/assets.json').read_text())
    asset = registry[pair]
    proof = json.loads(FIXTURE.read_text())['coingecko'][identity]['identity']
    assert asset['cg_id'] == proof['id'] == identity
    assert asset['symbol'] == proof['symbol'].upper() == pair[:-4]
    assert asset['name'] == proof['name']
    assert any(t['coin_id']==identity and t['base']==asset['symbol'] and t['target']=='USDT'
               and t['market']['identifier']=='binance' for t in proof['binance_tickers'])
    assert asset['cmc_enabled'] is False and asset['cmc_id'] is None
    if pair=='XLMUSDT':
        # CoinGecko also lists a wrapped platform address; XLM is native.
        assert asset['native_chain']=='stellar' and not asset.get('contracts')
        assert 'https://stellar.org/faq' in asset['evidence']
    else:
        assert asset['contracts']['ethereum'] == proof['platforms']['ethereum']
        assert asset['contracts']['ethereum'] == '0x6985884c4392d348587b19cb9eaaf157f13271cd'

def test_source_response_digest_and_identity_projection_match():
    import gzip
    import hashlib
    proof = json.loads(FIXTURE.read_text())
    for identity, record in proof['coingecko'].items():
        raw = gzip.decompress((FIXTURE.parent/record['raw_response_file']).read_bytes())
        assert hashlib.sha256(raw).hexdigest() == record['response_sha256']
        source = json.loads(raw)
        assert source['id'] == identity
        for field in ('id','name','symbol','platforms'):
            assert source[field] == record['identity'][field]


@pytest.mark.asyncio
async def test_captured_quotes_pass_fetch_collect_and_durable_cache(tmp_path,monkeypatch):
    from datetime import datetime
    proof = json.loads(FIXTURE.read_text())
    clock = datetime.fromisoformat(proof['quotes']['available_at']).timestamp()
    monkeypatch.setattr('services.market_cap.hub.time.time',lambda:clock)
    registry = json.loads((ROOT/'services/market_cap/assets.json').read_text())
    quotes = proof['quotes']['data']
    calls = []
    class Response:
        status = 200
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def json(self): return quotes
    class Session:
        def get(self,url,**kwargs):
            calls.append((url,kwargs))
            assert set(kwargs['params']['ids'].split(',')) == {'stellar','layerzero'}
            return Response()
    hub = MarketCapHub(tmp_path/'cap.sqlite',registry)
    hub.session = Session()
    try:
        result = await hub.collect(['XLMUSDT','ZROUSDT','UNKNOWNUSDT'])
        assert len(calls)==1
        for pair,identity in [('XLMUSDT','stellar'),('ZROUSDT','layerzero')]:
            quote = next(q for q in quotes if q['id']==identity)
            row = result[pair]
            assert row['value']==quote['market_cap'] > 0
            assert row['source']=='cache_hit' and row['provider']=='coingecko'
            assert row['asset_id']==identity and row['is_proxy'] is False
            assert not hub.valid(pair,dict(row,asset_id='similarly-named-token'))
            assert not hub.valid(pair,dict(row,provider='coinmarketcap',asset_id='999'))
        assert result['UNKNOWNUSDT']['missing_reason']=='asset_identity_unverified'
        again = await hub.collect(['XLMUSDT','ZROUSDT'])
        assert len(calls)==1 and again['XLMUSDT']['value']==result['XLMUSDT']['value']
    finally:
        hub.close()
