import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from shared.binance_api import BinanceClient, BinanceAPIError


def test_rate_limit_not_retried():
    async def run():
        client = BinanceClient('key', 'secret', testnet=True)
        client._request_once = AsyncMock(side_effect=BinanceAPIError(-1003, 'limited'))
        client._request_once.__name__ = '_request_once'
        with patch('shared.utils.asyncio.sleep', new_callable=AsyncMock):
            with pytest.raises(BinanceAPIError):
                await client._request_read('GET', '/fapi/v2/account', None, True)
        assert client._request_once.await_count == 1
    asyncio.run(run())


def test_http_limit_shared_across_clients_and_expires():
    async def run():
        from shared.binance_cooldown import COOLDOWNS
        COOLDOWNS.clear()
        response = MagicMock(status=429, reason='limited')
        response.headers = {'Retry-After': '120', 'X-MBX-USED-WEIGHT-1M': '2400'}
        response.json = AsyncMock(return_value={'code': -1003, 'msg': 'limited'})
        response.__aenter__ = AsyncMock(return_value=response)
        response.__aexit__ = AsyncMock(return_value=False)
        clients = [BinanceClient('key','secret',testnet=True) for _ in range(2)]
        for c in clients:
            c._init_session = AsyncMock()
            c.rate_limiter.acquire = AsyncMock()
            c.session = MagicMock()
            c.session.request.return_value = response
        with patch('shared.binance_cooldown.time.monotonic', return_value=100):
            with pytest.raises(BinanceAPIError):
                await clients[0]._request_once('GET','/fapi/v2/account',signed=False)
            with pytest.raises(BinanceAPIError):
                await clients[1]._request_once('GET','/fapi/v2/account',signed=False)
        clients[1].session.request.assert_not_called()
        with patch('shared.binance_cooldown.time.monotonic', return_value=221):
            response.status = 200
            response.json.return_value = {'ok': True}
            assert await clients[1]._request_once('GET','/fapi/v2/account',signed=False) == {'ok': True}
        COOLDOWNS.clear()
    asyncio.run(run())


@pytest.mark.parametrize('status,header,message,expected', [
    (429,'bad','',60), (418,'','',120),
    (429,'NaN','',60), (429,'300','',300),
    (418,'1','IP banned until 1000000500000',500),
])
def test_cooldown_conservative_bounds(status, header, message, expected):
    from shared import binance_cooldown as c
    c.COOLDOWNS.clear()
    with patch.object(c.time, 'monotonic', return_value=100), patch.object(c.time, 'time', return_value=1000000000):
        c.record('https://fapi.binance.com/a', status, {'Retry-After':header}, message)
        assert c.remaining('https://fapi.binance.com/b') == expected
        assert c.remaining('https://testnet.binancefuture.com/b') == 0
        c.record('https://fapi.binance.com/a', 429, {}, '')
        assert c.remaining('https://fapi.binance.com/b') == max(expected,60)
    c.COOLDOWNS.clear()


def test_non_json_429_still_arms_cooldown():
    async def run():
        from shared import binance_cooldown as c
        c.COOLDOWNS.clear()
        client = BinanceClient('key','secret',testnet=True)
        client._init_session = AsyncMock()
        client.rate_limiter.acquire = AsyncMock()
        response = MagicMock(status=429, reason='limited', headers={'Retry-After':'180'})
        response.json = AsyncMock(side_effect=ValueError('not json'))
        response.__aenter__ = AsyncMock(return_value=response)
        response.__aexit__ = AsyncMock(return_value=False)
        client.session = MagicMock()
        client.session.request.return_value = response
        with pytest.raises(BinanceAPIError) as error:
            await client._request_once('GET','/fapi/v2/account',signed=False)
        assert error.value.code == -1003
        assert max(c.COOLDOWNS.values()) > 0
        c.COOLDOWNS.clear()
    asyncio.run(run())
