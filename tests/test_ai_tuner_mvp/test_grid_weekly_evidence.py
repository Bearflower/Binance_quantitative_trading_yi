from datetime import datetime
from unittest.mock import AsyncMock
import pytest
from ai_tuner.research.grid_weekly_evidence import collect_weekly

@pytest.mark.asyncio
async def test_weekly_is_account_scoped_and_never_promotes():
 db=AsyncMock();db.fetch_all.return_value=[dict(observed_ms=1,report={'execution':{'account_id':'other','events':[{}]}}),dict(observed_ms=2,report={'execution':{'account_id':'grid:classic','available':True,'events':[{}]}})]
 r=await collect_weekly(db,datetime(2026,12,1),datetime(2026,12,8),['grid:classic'])
 assert len(r['audits'])==1 and r['audits'][0]['events']==1 and r['auto_promote'] is False

@pytest.mark.asyncio
async def test_missing_evidence_not_zero_risk():
 db=AsyncMock();db.fetch_all.side_effect=RuntimeError('database unavailable')
 r=await collect_weekly(db,datetime(2026,12,1),datetime(2026,12,8),['grid:classic'])
 assert r['status']=='UNAVAILABLE' and not r['auto_promote']

@pytest.mark.asyncio
async def test_string_payload_and_no_linked_evidence():
 db=AsyncMock();db.fetch_all.return_value=[dict(observed_ms=1,report='{"execution":{"account_id":"grid"}}')]
 r=await collect_weekly(db,datetime(2026,12,1),datetime(2026,12,8),['grid'])
 assert r['status']=='OBSERVATION_ONLY' and r['audits'][0]['available'] is False
 db.fetch_all.return_value=[]
 r=await collect_weekly(db,datetime(2026,12,1),datetime(2026,12,8),['grid'])
 assert r['status']=='NO_LINKED_EVIDENCE' and r['audits']==[]
