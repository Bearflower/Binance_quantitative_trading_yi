import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from shared.binance_api import BinanceClient
from shared.public_market_ws import MarketStreams

PRICE = "/fapi/v1/ticker/price"
TICKER = "/fapi/v1/ticker/24hr"
DEPTH = "/fapi/v1/depth"
MARK = "/fapi/v1/premiumIndex"
SYMBOL = {"symbol": "ETHUSDT"}


def event(suffix="ticker", **changes):
    now = int(time.time()*1000)
    row = dict(e="24hrTicker", s="ETHUSDT", E=now, T=now, C=now, O=1, F=1, L=2, n=2,
               **{k: "10" for k in "pPwcQohlvq"})
    row.update(changes)
    return dict(stream="ethusdt@" + suffix, data=row)


@pytest.fixture
def streams(monkeypatch):
    monkeypatch.setenv("BINANCE_PUBLIC_MARKET_WS", "1")
    monkeypatch.delenv("STRATEGY_NAME", raising=False)
    async def offline(self, route):
        await asyncio.Event().wait()
    monkeypatch.setattr(MarketStreams, "_run", offline)


async def test_hit_fallback_and_close(streams):
    client = BinanceClient("fake", "fake", use_unified_account=False)
    client._request_read = AsyncMock(return_value={"price": "12"})
    ws = client._market_streams
    assert await client.get_ticker_price("ETHUSDT") == 12
    ws._accept("market", event(P="-2"))
    assert await client.get_ticker_price("ETHUSDT") == 10
    assert (await client.get_ticker("ETHUSDT"))["priceChangePercent"] == "-2"
    client._request_read.assert_awaited_once()
    await client._request("GET", PRICE, SYMBOL, signed=True)
    await client._request("GET", "/fapi/v3/account", signed=True)
    assert client._request_read.await_count == 3
    tasks = list(ws.tasks.values())
    await client.close()
    assert tasks and all(t.done() for t in tasks) and not ws.quotes


@pytest.mark.parametrize("changes", [dict(s="X"), dict(e="trade"), dict(c="NaN"),
                                      dict(c="-1"), dict(E=0), dict(C=1), dict(C=None)])
async def test_reject_invalid_and_expired(streams, changes):
    ws = MarketStreams()
    ws.read(PRICE, SYMBOL)
    ws._accept("market", event(**changes))
    assert ws.read(PRICE, SYMBOL) is None
    ws._accept("market", event(C=int(time.time()*1000)-1700))
    assert ws.read(PRICE, SYMBOL) is None
    assert ws.read(TICKER, {}) is None
    assert ws.read(PRICE, dict(SYMBOL, extra=1)) is None
    await ws.close()


async def test_valid_depth_and_mark(streams):
    ws = MarketStreams()
    params = dict(SYMBOL, limit=5)
    ws.read(DEPTH, params)
    ws.read(MARK, SYMBOL)
    ws._accept("market", event("markPrice@1s", e="markPriceUpdate", r="-0.001", i="10"))
    assert ws.read(MARK, SYMBOL)["lastFundingRate"] == "-0.001"
    row = event("depth5@100ms", e="depthUpdate", u=1, b=[[str(i),"1"] for i in range(5,0,-1)],
                a=[[str(i),"2"] for i in range(6,11)])
    ws._accept("public", row)
    ws.read(DEPTH, params)["bids"].clear()
    assert len(ws.read(DEPTH, params)["bids"]) == 5
    assert ws.read(DEPTH, dict(SYMBOL, limit=20)) is None
    row["data"]["a"][0][0] = "4"
    ws._accept("public", row)
    assert ws.read(DEPTH, params) is None
    await ws.close()


async def test_isolated_and_bounded(streams):
    for kw in (dict(testnet=True), dict(base_url="https://unrelated.invalid")):
        assert BinanceClient("fake", "fake", use_unified_account=False, **kw)._market_streams is None
    ws = MarketStreams("btc_eth")
    for i in range(100):
        ws.read(DEPTH, dict(symbol=f"S{i}USDT", limit=5))
    assert len(ws.wanted["public"]) == 8 and "ethusdt@depth5@100ms" in ws.wanted["public"]
    assert len(ws.tasks) == 2
    await ws.close()


async def test_disconnect_invalidates_live_quote(monkeypatch):
    from shared import public_market_ws as market
    ws = MarketStreams()
    seen, release = asyncio.Event(), asyncio.Event()

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def receive_json(self, **kwargs):
            if not seen.is_set():
                seen.set()
                return event()
            await release.wait()
            raise ConnectionError

        def ws_connect(self, url, **kwargs):
            assert url.startswith("wss://fstream.binance.com/market/stream?")
            return self

    monkeypatch.setattr(market.aiohttp, "ClientSession", lambda **kw: Socket())
    try:
        assert ws.read(PRICE, SYMBOL) is None
        await asyncio.wait_for(seen.wait(), 1)
        assert ws.read(PRICE, SYMBOL)["price"] == "10"
        release.set()
        await asyncio.sleep(0)
        assert ws.read(PRICE, SYMBOL) is None
    finally:
        await ws.close()
