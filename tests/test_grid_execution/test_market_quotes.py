import json
from decimal import Decimal as D
import pytest


def test_live_quotes_have_distinct_types_freshness_and_generation(tmp_path):
    from strategies.grid.execution.market_quotes import QuotePublisher,QuoteReader
    now=[10000];path=tmp_path/'quote.json'
    p=QuotePublisher(path,clock=lambda:now[0]);r=QuoteReader(path,clock=lambda:now[0])
    gen=p.begin()
    p.update(gen,'ETHUSDT','last','1600',10000)
    p.update(gen,'ETHUSDT','mark','1601',10000,force=True)
    assert r.get('last')==D(1600) and r.get('mark')==D(1601)
    old=gen;gen=p.begin();p.update(gen,'ETHUSDT','mark','1602',10000,force=True)
    p.update(old,'ETHUSDT','mark','9999',10000,force=True)
    assert r.get('mark')==D(1602) and r.get('last') is None
    p.invalidate(gen);assert r.get('mark') is None
    p.update(old,'ETHUSDT','mark','9999',10000,force=True)
    assert r.get('mark') is None
    gen=p.begin();p.update(gen,'ETHUSDT','mark','1603',10000,force=True)
    now[0]+=3001;assert r.get('mark') is None
    p.close()


@pytest.mark.parametrize('change',[{'symbol':'BTCUSDT'},{'kind':'last'},{'price':'NaN'},{'event_ms':15000},{'received_ms':15000}])
def test_invalid_or_wrong_kind_cache_cannot_substitute_a_mark(tmp_path,change):
    from strategies.grid.execution.market_quotes import QuotePublisher,QuoteReader
    path=tmp_path/'quote.json';p=QuotePublisher(path,clock=lambda:10000)
    gen=p.begin();p.update(gen,'ETHUSDT','mark','1600',10000,force=True)
    data=json.loads(path.read_text());data['quotes']['mark'].update(change);path.write_text(json.dumps(data))
    assert QuoteReader(path,clock=lambda:10000).get('mark') is None
    p.close()

@pytest.mark.asyncio
async def test_adapter_reuses_only_fresh_trade_and_never_substitutes_mark(tmp_path,monkeypatch):
    from unittest.mock import AsyncMock
    from strategies.grid.execution.exchange import ClassicGridExchange
    from strategies.grid.execution.market_quotes import QuotePublisher
    path=tmp_path/'quote.json';monkeypatch.setenv('GRID_PUBLIC_QUOTE_PATH',str(path))
    client=AsyncMock();client.use_unified_account=False
    client._request.side_effect=[dict(symbol='ETHUSDT',markPrice='1601'),dict(symbol='ETHUSDT',price='1602')]
    p=QuotePublisher(path);g=p.begin();p.update(g,'ETHUSDT','last','1600',p.clock(),force=True)
    ex=ClassicGridExchange(client)
    assert await ex.ticker_price()==D(1600);client._request.assert_not_awaited()
    assert await ex.mark_price()==D(1601)
    p.invalidate(g)
    assert await ex.ticker_price()==D(1602)
    assert client._request.await_count==2
    p.close()
