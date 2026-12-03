import json
import sqlite3
from types import SimpleNamespace

import pytest
from strategies.grid.execution import dashboard_snapshot as mod
from strategies.grid.execution.request_budget import GridObserverDeferred
from strategies.grid.execution.store import migrate


@pytest.mark.asyncio
async def test_funding_backfill_keeps_verified_day_before_deferral(tmp_path):
    calls=[]
    class Exchange:
        async def income(self,start,end):
            calls.append((start,end))
            if len(calls)==2:raise GridObserverDeferred('defer')
            return []
    path=tmp_path/'funding.json'
    with pytest.raises(GridObserverDeferred):await mod.cached_funding(Exchange(),path,1000,2*mod.DAY_MS)
    state=json.loads(path.read_text())
    assert state['covered_until_ms']==1000+mod.DAY_MS-1
    assert state['events']==[]


@pytest.mark.asyncio
async def test_fresh_heartbeat_during_rest_wait_is_not_mistaken_for_future(tmp_path,monkeypatch):
    execution=tmp_path/'execution.sqlite';migrate(execution)
    import sqlite3
    with sqlite3.connect(execution) as c:c.execute("INSERT INTO schema_meta VALUES('account_identity','classic:test')")
    beat=tmp_path/'heartbeat.json';beat.write_text(json.dumps(dict(updated_at_ms=1000,account_identity='classic:test',state='FLAT')))
    elapsed=[0.0];monkeypatch.setattr(mod.time,'monotonic',lambda:elapsed[0])
    class Exchange:
        pm=False
        async def journal_identity(self):
            elapsed[0]=10.0
            beat.write_text(json.dumps(dict(updated_at_ms=10000,account_identity='classic:test',state='FLAT')))
            return 'classic:test'
        async def position(self):return [dict(positionAmt='0',positionSide='BOTH')]
        async def open_orders(self):return []
    result=await mod.collect(execution,tmp_path/'unused',beat,Exchange(),1000)
    assert result['engine_state']=='FLAT'
