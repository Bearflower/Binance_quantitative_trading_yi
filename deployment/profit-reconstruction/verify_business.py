"""One actual GET-only profit calculation; no notification dispatch or trading."""
import asyncio,json,os
from decimal import Decimal
from ai_tuner.main import StratTuneAI
from shared.database import DatabaseManager
from shared.readonly_client import ReadOnlyBinanceClient
from ai_tuner.allocation.profit_extraction_job import ProfitExtractionJob
from ai_tuner.ops import digest_outbox

async def main():
    cfg=StratTuneAI().load_config();params=cfg['database'];connection={k:params[k] for k in ('host','port','database','user','password')};connection['port']=int(connection['port']);db=DatabaseManager(**connection)
    await db.connect()
    client=ReadOnlyBinanceClient(os.environ['BINANCE_API_KEY'],os.environ['BINANCE_API_SECRET'],
        use_unified_account=False,base_url='https://fapi.binance.com',instance_id='profit-reconstruction-release-verification')
    async def proof():
        return dict(peak=(await db.fetch_one("SELECT value FROM btc_eth.system_state WHERE key='ath_balance'"))['value'],
            anchors=(await db.fetch_one("SELECT count(*) AS n FROM trading.account_mode_equity WHERE account_id='default' AND snapshot_date IS NULL"))['n'])
    try:
        before=await proof()
        job=ProfitExtractionJob(db,None,client,cfg)
        for attempt in range(3):
            result=await job.run_daily_check()
            if result.get('reason')!='reconstruction_evidence_blocked':break
            if result.get('detail') not in ('current_evidence_stale','current_conservation_or_snapshot_race','profit_check_in_progress'):break
            if attempt<2:await asyncio.sleep(5)
        after=await proof()
        print('PROFIT_PROOF='+json.dumps(dict(result=result,original_peak_before=before['peak'],original_peak_after=after['peak'],
            native_anchor_count_before=before['anchors'],native_anchor_count_after=after['anchors']),default=str))
    finally:
        await client.close();await db.disconnect()

asyncio.run(main())
