"""Loopback server only. Simulate a slow TCP handshake before sending a signed GET."""
import hashlib
import hmac
import time
from aiohttp import web, TraceConfig
import pytest
from strategies.grid.execution.request_budget import GridBinanceClient, GridObserverClient


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', [GridBinanceClient, GridObserverClient])
async def test_grid_connect_delay_does_not_consume_signature_lifetime(monkeypatch, kind):
    now = [1700000000.]
    seen = []
    async def handler(request):
        raw, signature = request.raw_path.split('?', 1)[1].rsplit('&signature=', 1)
        seen.append((raw, signature, dict(request.query)))
        return web.json_response({'ok': True})

    app = web.Application()
    app.router.add_get('/fapi/v1/order', handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    url = 'http://127.0.0.1:' + str(site._server.sockets[0].getsockname()[1])
    client = kind('fixture', 'test-secret', base_url=url, use_unified_account=False)
    offset = 150 if kind is GridObserverClient else 0
    if offset:
        client._clock_offset_ms = offset
    monkeypatch.setattr(time, 'time', lambda: now[0])
    try:
        await client._init_session()
        trace = TraceConfig()
        async def delay(*args):
            now[0] += 7
        trace.on_connection_create_end.append(delay)
        trace.freeze()
        client.session._trace_configs.append(trace)
        await client._request_once('GET', '/fapi/v1/order', {'origClientOrderId':'test:/1'})
        assert len(seen) == 1
        raw, signature, params = seen[0]
        assert int(params['timestamp']) == int(now[0]*1000) + offset
        assert hmac.compare_digest(signature, hmac.new(b'test-secret',raw.encode(),hashlib.sha256).hexdigest())
        assert params['origClientOrderId']=='test:/1' and 'recvWindow' not in params
    finally:
        await client.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_signed_get_does_not_sign_redirect_target():
    seen = []
    async def redirect(request):
        raise web.HTTPFound('/changed?timestamp=1&signature=bogus')
    async def changed(request):
        seen.append(request.path)
        return web.json_response({})
    app = web.Application()
    app.router.add_get('/probe', redirect)
    app.router.add_get('/changed', changed)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    url = 'http://127.0.0.1:' + str(site._server.sockets[0].getsockname()[1])
    client = GridBinanceClient('fixture', 'test-secret', base_url=url, use_unified_account=False)
    try:
        with pytest.raises(ValueError, match='redirect'):
            await client._request_once('GET', '/probe')
        assert not seen
    finally:
        await client.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_rejection_keeps_error_and_sanitized_timing(caplog):
    from shared.binance_api import BinanceAPIError
    async def reject(request):
        return web.json_response({'code': -1021, 'msg': 'outside window'}, status=400)
    app = web.Application()
    app.router.add_get('/probe', reject)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner,'127.0.0.1',0)
    await site.start()
    url = 'http://127.0.0.1:' + str(site._server.sockets[0].getsockname()[1])
    client = GridBinanceClient('fixture', 'test-secret', base_url=url, use_unified_account=False)
    try:
        with pytest.raises(BinanceAPIError) as caught:
            await client._request_once('GET','/probe',{'clientOrderId':'redaction-sample'})
        assert caught.value.code == -1021
        assert 'before_send_ms=' in caplog.text and 'after_send_ms=' in caplog.text
        assert 'redaction-sample' not in caplog.text and 'signature=' not in caplog.text
    finally:
        await client.close()
        await runner.cleanup()
