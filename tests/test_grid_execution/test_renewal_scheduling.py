import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock,MagicMock
import pytest
from strategies.grid.execution import stream
from strategies.grid.execution.read_recovery import QuotaDeferred


def harness(monkeypatch, renew, *, deliver_during_wait=False):
 socket=MagicMock(close_code=None)
 async def waiting():await asyncio.Future()
 socket.receive=AsyncMock(side_effect=waiting)
 session=MagicMock();session.ws_connect.return_value.__aenter__.return_value=socket
 factory=MagicMock();factory.return_value.__aenter__.return_value=session
 monkeypatch.setattr(stream.aiohttp,'ClientSession',factory)
 real_wait_for=asyncio.wait_for
 clock=[0.0];monkeypatch.setattr(stream,'time',SimpleNamespace(monotonic=lambda:clock[0]))
 ex=MagicMock();ex.start_user_stream=AsyncMock(return_value='abc');ex.keepalive_user_stream=AsyncMock(side_effect=renew)
 disconnect=AsyncMock(side_effect=asyncio.CancelledError);events=[];client=None
 async def deliver(event):events.append((event,client.ready))
 delivered=[False]
 async def frame(awaitable,timeout):
  if getattr(getattr(awaitable,'cr_code',None),'co_name',None)!='next_frame':
   return await real_wait_for(awaitable,timeout)
  awaitable.close()
  if deliver_during_wait and ex.keepalive_user_stream.await_count==1 and not delivered[0]:
   delivered[0]=True;clock[0]+=1
   return stream.aiohttp.WSMessage(stream.aiohttp.WSMsgType.TEXT,'{"e":"ACCOUNT_UPDATE"}',None)
  if ex.keepalive_user_stream.await_count>=2 and deliver_during_wait:raise asyncio.CancelledError
  clock[0]+=timeout;raise asyncio.TimeoutError
 monkeypatch.setattr(stream.asyncio,'wait_for',frame)
 client=stream.UserStream(ex,'live',deliver,AsyncMock(),disconnect,AsyncMock())
 return client,ex,disconnect,events,clock,session

@pytest.mark.asyncio
async def test_unsent_renewal_quota_keeps_socket_and_delivers_events(monkeypatch,caplog):
 client,ex,disconnect,events,clock,session=harness(monkeypatch,[QuotaDeferred('request_headroom',method='PUT'),'abc'],deliver_during_wait=True)
 with pytest.raises(asyncio.CancelledError):await client.run_forever()
 assert ex.keepalive_user_stream.await_count==2
 assert events==[({'e':'ACCOUNT_UPDATE'},True)]
 assert client.disconnect_stage=='shutdown'
 assert 'stream interrupted: stage=renew' not in caplog.text
 session.ws_connect.assert_called_once()

@pytest.mark.asyncio
async def test_renewal_deferral_has_fixed_lease_deadline(monkeypatch):
 client,ex,disconnect,events,clock,session=harness(monkeypatch,QuotaDeferred('request_headroom',method='PUT'))
 with pytest.raises(asyncio.CancelledError):await client.run_forever()
 assert client.disconnect_stage=='renewal_deadline'
 assert 3300<=clock[0]<=3360

@pytest.mark.asyncio
async def test_uncertain_renewal_still_disconnects(monkeypatch):
 error=QuotaDeferred('after_attempt',method='PUT',before_transport=False);error.uncertain_write=True
 client,ex,disconnect,events,clock,session=harness(monkeypatch,error)
 with pytest.raises(asyncio.CancelledError):await client.run_forever()
 assert client.disconnect_stage=='renew' and disconnect.await_count==1

@pytest.mark.asyncio
async def test_renewal_uses_safety_reserve_without_expanding_local_cap(monkeypatch):
 from shared.binance_api import BinanceClient
 from strategies.grid.execution.request_budget import GridBinanceClient
 from strategies.grid.execution.exchange import ClassicGridExchange
 transport=AsyncMock(return_value={'listenKey':'abc'});monkeypatch.setattr(BinanceClient,'_request_once',transport)
 client=GridBinanceClient('test','test',use_unified_account=False);client.request_budget.used.append((client.request_budget.clock(),1050))
 ex=ClassicGridExchange(client);ex._listen_key='abc'
 try:assert await ex.keepalive_user_stream()=='abc'
 finally:await client.close()
 assert client.request_budget.limit==1200


@pytest.mark.asyncio
async def test_successful_renewal_cannot_overwrite_expired_old_deadline(monkeypatch,caplog):
 client,ex,disconnect,events,clock,session=harness(monkeypatch,[],deliver_during_wait=True)
 async def late_success():clock[0]=3301;return 'abc'
 ex.keepalive_user_stream.side_effect=late_success
 old_wait=stream.asyncio.wait_for
 async def stop_after_late_return(awaitable,timeout):
  if getattr(getattr(awaitable,'cr_code',None),'co_name',None)=='next_frame' and clock[0]>=3300:
   awaitable.close();raise asyncio.CancelledError
  return await old_wait(awaitable,timeout)
 monkeypatch.setattr(stream.asyncio,'wait_for',stop_after_late_return)
 with pytest.raises(asyncio.CancelledError):await client.run_forever()
 assert client.disconnect_stage=='renewal_deadline'
 assert 'grid user stream renewed' not in caplog.text


@pytest.mark.asyncio
async def test_socket_loss_during_renewal_wait_still_disconnects(monkeypatch):
 client,ex,disconnect,events,clock,session=harness(monkeypatch,QuotaDeferred('request_headroom',method='PUT'))
 old_wait=stream.asyncio.wait_for
 async def closed(awaitable,timeout):
  if getattr(getattr(awaitable,'cr_code',None),'co_name',None)=='next_frame' and ex.keepalive_user_stream.await_count:
   awaitable.close();return stream.aiohttp.WSMessage(stream.aiohttp.WSMsgType.CLOSED,None,None)
  return await old_wait(awaitable,timeout)
 monkeypatch.setattr(stream.asyncio,'wait_for',closed)
 with pytest.raises(asyncio.CancelledError):await client.run_forever()
 assert client.disconnect_stage=='websocket_closed' and disconnect.await_count==1

@pytest.mark.asyncio
@pytest.mark.parametrize('code',[-1125,-1003])
async def test_real_renewal_failure_retains_strict_handling(monkeypatch,code,caplog):
 from shared.binance_api import BinanceAPIError
 client,ex,disconnect,events,clock,session=harness(monkeypatch,BinanceAPIError(code,'private-test-value'))
 with pytest.raises(asyncio.CancelledError):await client.run_forever()
 assert client.disconnect_stage=='renew' and disconnect.await_count==1
 assert 'private-test-value' not in caplog.text
