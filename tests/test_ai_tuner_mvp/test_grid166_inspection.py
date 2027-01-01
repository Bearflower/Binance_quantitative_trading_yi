"""Inspection invariants after cutover. Never start a strategy or contact an exchange."""
import datetime as dt
import pytest
from ai_tuner.ops import morning_split as m, container_inventory as inv


def check(**kw):
    now=dt.datetime(2027,1,1,9,30,tzinfo=m.TZ)
    item=dict(mode='capped',expires=(now+dt.timedelta(days=12)).isoformat(),
              effective=(now-dt.timedelta(days=3)).isoformat(),cap=5,add=False,frozen=True)
    plan=dict(month='2027-01',state='active',entries={k:'30' for k in m.NAMES},
              receipt_count=1,copies=1,entry_count=3,retired=['0','52.36000000','0'])
    now=kw.pop('at',now)
    return m.policy(dict(plan,**kw),{k:item for k in m.NAMES},now)


def test_handoff_at_first_slot():
    prev=dict(month='2026-12',entries=dict({k:'30' for k in m.NAMES}, hrs='52.36'))
    before=dt.datetime(2027,1,1,9,29,tzinfo=m.TZ)
    text,warn=check(at=before,**prev)
    assert warn and '09:30' in text and '不作为本月授权' in text
    assert '待复核计划' in check(**prev)[0]
    assert '计入资金池一次' in check()[0] and not check()[1]


@pytest.mark.parametrize("bad", [dict(receipt_count=0),dict(copies=2),dict(entry_count=4),
    dict(retired=['0','52.36','52.36']), dict(retired=['0','52.35','0']),dict(retired=None)])
def test_bad_month(bad):
    assert check(**bad)[1]


def test_history_is_exact():
    item=dict(Name='/grid-observe156-signal',Id='a'*64,Image='b'*64,Config={},
              State=dict(Status='exited',Error='',Running=False,OOMKilled=False,ExitCode=137,FinishedAt='t'),
              HostConfig=dict(RestartPolicy={'Name':'no'}))
    first=inv.grid_retirement(item)
    assert first
    for key,value in [('Id','x'),('Name','/new'),('Image','c'),('Config',{'Cmd':['other']})]:
        assert inv.grid_retirement(dict(item,**{key:value}))!=first
    for key,value in [('Running',True),('ExitCode',1),('OOMKilled',True),('FinishedAt','t2')]:
        assert inv.grid_retirement(dict(item,State=dict(item['State'],**{key:value})))!=first


@pytest.mark.asyncio
@pytest.mark.parametrize('minute,prior,wait', [(29,None,True),(29,{'id':1},False),(30,None,False)])
async def test_missing_remains_unavailable(monkeypatch,minute,prior,wait):
    import shared.capital_manager as cm
    from unittest.mock import AsyncMock
    from types import SimpleNamespace
    class Clock(dt.datetime):
        @classmethod
        def now(cls,tz=None):
            return cls(2027,1,1,9,minute,tzinfo=tz)
    monkeypatch.setattr(cm,'datetime',Clock)
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    obj=SimpleNamespace(db=SimpleNamespace(fetch_one=AsyncMock(side_effect=[None,prior])),
                        _current_month=lambda:'2027-01',strategy_id='btc_eth_aggressive')
    trace={}
    assert await cm.CapitalManager._fetch_existing_position_limit(obj,trace)==(None,cm.SOURCE_NONE)
    assert (trace.get('stage')=='awaiting_monthly_settlement') is wait
