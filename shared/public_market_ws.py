"""Bounded, credential-free USD-M streams. Only public snapshot reads use them."""
import asyncio
import copy
import logging
import math
import re
import time
from collections import Counter

import aiohttp

log = logging.getLogger(__name__)
# Endpoint -> stream suffix, event, maximum age in milliseconds.
ROUTES = {
    "/fapi/v1/ticker/price": ("ticker", "24hrTicker", 1000),
    "/fapi/v2/ticker/price": ("ticker", "24hrTicker", 1000),
    "/fapi/v1/ticker/24hr": ("ticker", "24hrTicker", 1500),
    "/fapi/v1/depth": ("depth5@100ms", "depthUpdate", 400),
    "/fapi/v1/premiumIndex": ("markPrice@1s", "markPriceUpdate", 2000),
}
_TICKER = dict(priceChange="p", priceChangePercent="P", weightedAvgPrice="w",
               lastPrice="c", lastQty="Q", openPrice="o", highPrice="h",
               lowPrice="l", volume="v", quoteVolume="q", openTime="O",
               closeTime="C", firstId="F", lastId="L", count="n")


def _number(value, positive=False):
    if not isinstance(value, str) or not math.isfinite(float(value)):
        raise ValueError("invalid quote")
    if positive and float(value) <= 0:
        raise ValueError("nonpositive quote")
    return value


def _decode(data):
    if data["e"] == "depthUpdate":
        bids, asks = data["b"], data["a"]
        if not all(isinstance(side, list) and len(side) == 5 for side in (bids, asks)):
            raise ValueError("partial depth")
        for side in (bids, asks):
            for price, qty in side:
                _number(price, True)
                _number(qty, True)
        levels = [float(row[0]) for row in bids[::-1] + asks]
        if any(a >= b for a, b in zip(levels, levels[1:])):
            raise ValueError("crossed depth")
        return dict(lastUpdateId=data["u"], E=data["E"], T=data["T"], bids=bids, asks=asks)
    if data["e"] == "markPriceUpdate":
        return dict(symbol=data["s"], markPrice=_number(data["p"], True),
                    lastFundingRate=_number(data["r"]), indexPrice=_number(data["i"], True),
                    nextFundingTime=data["T"], time=data["E"])
    result = {name: data[key] for name, key in _TICKER.items()}
    for key in "pPwcQohlvq":
        _number(data[key], key in "cohl")
    return dict(result, symbol=data["s"])


class MarketStreams:
    def __init__(self, strategy=""):
        self.tasks = {}
        self.strategy = strategy
        self.pinned = set()
        self.started = False
        self.wanted = {"market": {}, "public": {}}
        self.quotes = {}
        self.counts = Counter()
        self.next_report = time.monotonic() + 60

    def _subscribe(self, route, name, now):
        wanted = self.wanted[route]
        if name not in wanted and len(wanted) >= (8 if route == "public" else 48):
            oldest = min((key for key in wanted if key not in self.pinned), key=wanted.get)
            wanted.pop(oldest)
            self.quotes.pop(oldest, None)
        wanted[name] = now
        if route not in self.tasks or self.tasks[route].done():
            self.tasks[route] = asyncio.create_task(self._run(route))

    def read(self, endpoint, params):
        if not self.started:
            self.started = True
            # Start the stable watchlist during public metadata reads. New
            # listings are added on demand and never delay an order for warmup.
            if self.strategy in ("btc_eth", "btc_eth_aggressive"):
                for sym in ("btcusdt", "ethusdt"):
                    for suffix in ("ticker", "markPrice@1s", "depth5@100ms"):
                        stream = sym + "@" + suffix
                        self.pinned.add(stream)
                        self._subscribe("public" if suffix.startswith("depth") else "market",
                                        stream, time.monotonic())
        if endpoint not in ROUTES or not isinstance(params, dict):
            return None
        symbol = params.get("symbol")
        if not isinstance(symbol, str) or not re.fullmatch("[A-Z0-9_]{3,32}", symbol):
            return None
        suffix, event, ttl = ROUTES[endpoint]
        depth = event == "depthUpdate"
        if params != (dict(symbol=symbol, limit=5) if depth else dict(symbol=symbol)):
            return None
        route = "public" if depth else "market"
        name = symbol.lower() + "@" + suffix
        now = time.monotonic()
        self._subscribe(route, name, now)
        item = self.quotes.get(name)
        result = None
        if item:
            stamp, received, record = item
            if -250 <= time.time()*1000 - stamp <= ttl and 0 <= now-received <= ttl/1000:
                result = copy.deepcopy(record)
                if endpoint.endswith("/ticker/price"):
                    result = dict(symbol=symbol, price=record["lastPrice"], time=stamp)
        self.counts[(endpoint, "ws" if result else "fallback")] += 1
        if now >= self.next_report:
            log.info("public market read counts %s", dict(self.counts))
            self.counts.clear()
            self.next_report = now + 60
        return result

    def _accept(self, route, message):
        if not isinstance(message, dict) or "stream" not in message:
            return
        name = message["stream"]
        if name not in self.wanted[route]:
            return
        try:
            data = message["data"]
            symbol, suffix = name.split("@", 1)
            event = next(e for s, e, _ in ROUTES.values() if s == suffix)
            if data["s"] != symbol.upper() or data["e"] != event:
                raise ValueError("stream mismatch")
            timestamp_key = {"24hrTicker": "C", "depthUpdate": "T"}.get(event, "E")
            stamp = data[timestamp_key]
            if type(data["E"]) is not int or abs(data["E"]-stamp) > 2000:
                raise ValueError("invalid timestamp")
            if type(stamp) is not int or not -250 <= time.time()*1000 - stamp <= 2000:
                raise ValueError("stale")
            if name in self.quotes and self.quotes[name][0] > stamp:
                return
            self.quotes[name] = (stamp, time.monotonic(), _decode(data))
        except (KeyError, TypeError, ValueError, OverflowError):
            self.quotes.pop(name, None)

    async def _run(self, route):
        wanted = self.wanted[route]
        delay = 1
        while wanted:
            subscribed = set(wanted)
            url = "wss://fstream.binance.com/" + route + "/stream?streams=" + "/".join(sorted(subscribed))
            try:
                # Never use the signed REST session (it carries X-MBX-APIKEY).
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
                    async with session.ws_connect(url, heartbeat=30) as ws:
                        refresh = time.monotonic() + 0.5
                        sequence = 0
                        while True:
                            message = await ws.receive_json(timeout=12)
                            if not isinstance(message, dict) or "code" in message:
                                raise ValueError("subscription rejected")
                            self._accept(route, message)
                            if "stream" in message:
                                delay = 1
                            now = time.monotonic()
                            if now < refresh:
                                continue
                            refresh = now + 0.5
                            for key, used in list(wanted.items()):
                                if key not in self.pinned and now-used > 1800:
                                    wanted.pop(key)
                                    self.quotes.pop(key, None)
                            if not wanted:
                                return
                            current = set(wanted)
                            for method, names in (("UNSUBSCRIBE", subscribed-current),
                                                  ("SUBSCRIBE", current-subscribed)):
                                if names:
                                    sequence += 1
                                    await ws.send_json(dict(method=method, params=sorted(names), id=sequence))
                            subscribed = current
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("public WS %s reconnect %s", route, type(exc).__name__)
            finally:
                for key in set(wanted) | subscribed:
                    self.quotes.pop(key, None)
            await asyncio.sleep(delay)
            delay = min(delay*2, 60)

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        self.started = False
        self.tasks.clear()
        self.quotes.clear()
        for wanted in self.wanted.values():
            wanted.clear()
