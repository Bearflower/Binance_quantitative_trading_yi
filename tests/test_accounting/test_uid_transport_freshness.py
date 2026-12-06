"""UID 身份读取：冷连接耗时不能消耗签名接收窗口。全程本机 HTTP。"""
import hashlib
from types import SimpleNamespace
import pytest
from aiohttp import web, TraceConfig
from shared.readonly_client import ReadOnlyBinanceClient
from shared.accounting.equity_bridge import signed_spot_uid_sha256


@pytest.mark.asyncio
async def test_cold_connection_is_ready_before_uid_timestamp_is_signed(monkeypatch):
    import shared.binance_api as api
    import aiohttp
    clock = [1700000000.0]
    calls = []
    trace = TraceConfig()
    async def cold_connection(*args):
        clock[0] += 6  # 复现 DNS/TLS/连接排队总计超过默认5秒。
    trace.on_connection_create_end.append(cold_connection)
    async def handle(request):
        calls.append((request.path,dict(request.query)))
        if request.path == '/api/v3/time':
            return web.json_response({'serverTime':int(clock[0]*1000)})
        if int(clock[0]*1000)-int(request.query['timestamp'])>5000:
            return web.json_response({'code':-1021,'msg':'Timestamp outside recvWindow'},status=400)
        return web.json_response({'uid':41})
    app=web.Application();app.router.add_get('/api/v3/time',handle);app.router.add_get('/api/v3/account',handle)
    runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
    url=f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'
    client=ReadOnlyBinanceClient('dummy-key','dummy-secret',base_url=url,use_unified_account=False)
    client.session=aiohttp.ClientSession(trace_configs=[trace])
    # Disable generic retries: a cold first signed request must succeed directly.
    async def once(method,endpoint,params=None,signed=True,**kwargs):
        return await client._request_once(method,endpoint,params,signed)
    monkeypatch.setattr(client,'_request',once)
    monkeypatch.setattr(api.time,'time',lambda:clock[0])
    monkeypatch.setattr('shared.readonly_client.ReadOnlyBinanceClient',lambda *a,**k:client)
    parent=SimpleNamespace(_api_key='dummy-key',_api_secret='dummy-secret',testnet=False)
    try:
        result=await signed_spot_uid_sha256(parent)
        assert result==hashlib.sha256(b'binance:uid:41').hexdigest()
        assert calls[0][0]=='/api/v3/time'
        assert 'timestamp' not in calls[0][1] and 'signature' not in calls[0][1]
        assert calls[1][0]=='/api/v3/account'
        assert int(calls[1][1].get('recvWindow',5000))<=5000
    finally:
        await client.close();await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize('probe',[None,{}, {'serverTime':True}, {'serverTime':0}, {'serverTime':'1700000000000'}])
async def test_invalid_public_probe_never_dispatches_signed_uid(monkeypatch,probe):
    from unittest.mock import AsyncMock,MagicMock
    request=AsyncMock(return_value=probe);factory=MagicMock()
    factory.return_value.__aenter__.return_value._request=request
    monkeypatch.setattr('shared.readonly_client.ReadOnlyBinanceClient',factory)
    with pytest.raises(ValueError,match='预检'):
        await signed_spot_uid_sha256(SimpleNamespace(_api_key='dummy',_api_secret='dummy',testnet=False))
    request.assert_awaited_once_with('GET','/api/v3/time',signed=False)


@pytest.mark.asyncio
@pytest.mark.parametrize('classic',[False,True])
async def test_reconnection_after_prewarm_cannot_age_uid_or_permission_signature(monkeypatch,classic):
    import aiohttp,hmac
    from urllib.parse import urlencode
    import shared.binance_api as api
    clock=[1700000000.0];calls=[];trace=TraceConfig()
    async def reconnect(*args):clock[0]+=6
    trace.on_connection_create_end.append(reconnect)
    async def handle(request):
        query=dict(request.query);calls.append((request.path,query))
        if request.path=='/api/v3/time':return web.json_response({'serverTime':int(clock[0]*1000)})
        signature=query.pop('signature')
        assert signature==hmac.new(b'dummy-secret',urlencode(query).encode(),hashlib.sha256).hexdigest()
        if int(clock[0]*1000)-int(query['timestamp'])>5000:
            return web.json_response({'code':-1021,'msg':'Timestamp outside recvWindow'},status=400)
        payload={'/api/v3/account':{'uid':41},'/sapi/v1/account/info':{'isPortfolioMarginRetailEnabled':False},
                 '/sapi/v1/account/apiRestrictions':{'enableFutures':True,'enableReading':True}}
        return web.json_response(payload[request.path])
    app=web.Application()
    for path in ['/api/v3/time','/api/v3/account','/sapi/v1/account/info','/sapi/v1/account/apiRestrictions']:app.router.add_get(path,handle)
    runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
    url=f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'
    client=ReadOnlyBinanceClient('dummy-key','dummy-secret',base_url=url,use_unified_account=False)
    # A real new TCP connection is required on EVERY call, including after the probe.
    client.session=aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True),trace_configs=[trace])
    async def once(method,endpoint,params=None,signed=True,**kwargs):return await client._request_once(method,endpoint,params,signed)
    monkeypatch.setattr(client,'_request',once)
    monkeypatch.setattr(api.time,'time',lambda:clock[0])
    monkeypatch.setattr('shared.readonly_client.ReadOnlyBinanceClient',lambda *a,**k:client)
    try:
        actual=await signed_spot_uid_sha256(SimpleNamespace(_api_key='dummy-key',_api_secret='dummy-secret',testnet=False),require_classic_trading=classic)
        assert actual==hashlib.sha256(b'binance:uid:41').hexdigest()
        assert len(calls)==(4 if classic else 2)
        assert all(int(q.get('recvWindow',5000))<=5000 for _,q in calls)
        assert len({q['timestamp'] for _,q in calls if 'timestamp' in q})==(3 if classic else 1)
    finally:await client.close();await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize('method,url',[
 ('POST','https://api.binance.com/api/v3/account?timestamp=1&signature=old'),
 ('GET','https://other.invalid/api/v3/account?timestamp=1&signature=old'),
 ('GET','https://api.binance.com/api/v3/order?timestamp=1&signature=old'),
 ('GET','https://api.binance.com/api/v3/account?timestamp=1'),
 ('GET','https://api.binance.com/api/v3/account?timestamp=1&timestamp=2&signature=old'),
 ('GET','https://api.binance.com/api/v3/time?signature=old'),
])
async def test_identity_transport_rejects_unsupported_requests_before_send(method,url):
    import asyncio
    from yarl import URL
    from shared.accounting.equity_bridge import _sign_identity_at_transport
    client=SimpleNamespace(base_url='https://api.binance.com',session=SimpleNamespace(),
                           _generate_signature=lambda params:'unused')
    _sign_identity_at_transport(client)
    request=client.session._request_class(method,URL(url),loop=asyncio.get_running_loop())
    with pytest.raises(ValueError):await request.send(None)  # no connection/HTTP available
