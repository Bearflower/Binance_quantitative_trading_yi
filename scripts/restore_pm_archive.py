"""Recover PM-period native facts via read-only fapi, matched to official exports.

No order/transfer/configuration endpoint is used. Dry-run is the default. New
sources explicitly describe historical PM evidence served by fapi; existing
papi/classic cursors and facts are preserved. Complete cursor writes follow
original-file, signed-UID, exact-row-set and database readback verification.
"""
from __future__ import annotations
import argparse
import asyncio
from datetime import datetime,timedelta,timezone
from decimal import Decimal
import json
import os
from pathlib import Path

from shared.accounting.account_cutover import FILL_SOURCES,INCOME_SOURCES,classic_cutover_ms
from shared.accounting.economic_ledger import INCOME_TYPES
from shared.accounting.equity_bridge import main_account,signed_spot_uid_sha256
from shared.accounting.pm_archive_proof import load_proof
from shared.database import DatabaseManager
from shared.execution_facts_sink import PostgresExecutionFactsSink
from shared.readonly_client import ReadOnlyBinanceClient
from scripts.export_execution_facts import CursorRecord,_parse_fill_row,_parse_income_row,compute_sha256

RAW_INSERT='''INSERT INTO trading.execution_fact_raw
(source,entity_key,entity_id,raw_payload,payload_sha256) VALUES ($1,$2,$3,$4::jsonb,$5)
ON CONFLICT (source,entity_key,entity_id) DO NOTHING'''


def native_time(ms):
    return datetime.fromtimestamp(ms//1000,timezone.utc)+timedelta(milliseconds=ms%1000)


def missing_facts(facts,existing,kind):
    keys=('account_id','symbol','trade_id') if kind=='fill' else ('account_id','income_type','tran_id')
    index={tuple(str(r[k]) for k in keys):r for r in existing}
    amount_fields=('qty','price','quote_qty','commission','realized_pnl') if kind=='fill' else ('income',)
    identity_fields=('order_id','side','commission_asset') if kind=='fill' else ('symbol','asset','trade_id')
    time_field='trade_time_utc' if kind=='fill' else 'event_time_utc'
    native_field='trade_time_ms' if kind=='fill' else 'event_time_ms'
    missing=[]
    for fact in facts:
        key=tuple(str(getattr(fact,k)) for k in keys);old=index.get(key)
        if old is None:missing.append(fact);continue
        for field in amount_fields:
            if old.get(field) is None or Decimal(str(old[field]))!=Decimal(str(getattr(fact,field))):
                raise ValueError('existing native amount conflict: '+kind+':'+field)
        for field in identity_fields:
            a,b=old.get(field),getattr(fact,field)
            if (a is None)!=(b is None) or a is not None and str(a)!=str(b):
                raise ValueError('existing native identity conflict: '+kind+':'+field)
        if old.get(time_field)!=native_time(getattr(fact,native_field)):
            raise ValueError('existing native millisecond conflict: '+kind)
    return missing


async def persist_plan(sink,db,plan):
    # Existing facts are never rewritten. Income uses the existing durable
    # pending/conflict gate, including if another writer races this import.
    if plan['missing_income']:await sink.upsert_income(plan['missing_income'])
    if plan['missing_fills']:await sink.upsert_fills(plan['missing_fills'])
    if plan['raw_queries']:await db.execute_transaction(plan['raw_queries'])
    if plan.get('verify_readback'):await plan['verify_readback']()
    for cursor in plan['cursors']:await sink.save_cursor(cursor)


async def collect_pages(client,proof,account):
    fills=[];incomes=[];cursors=[];raws=[]
    left=proof.start
    while left<=proof.end:
        right=min(left+7*86400000-1,proof.end)
        requests=[('income',kind,None) for kind in INCOME_TYPES]+[('fill',None,s) for s in sorted(proof.symbols)]
        for kind,income_type,pair in requests:
            fetch_left=left if income_type=='SPECIAL_FUNDING_FEE' else max(left,proof.core_start)
            if fetch_left>right:continue
            if kind=='income':
                endpoint='/fapi/v1/income';source=INCOME_SOURCES[2]
                params=dict(startTime=fetch_left,endTime=right,limit=1000,incomeType=income_type)
                rows=await client._request('GET',endpoint,params,signed=True)
                proof.verify_income(income_type,fetch_left,right,rows)
                parsed=[_parse_income_row(account,{**r,'_pm_archive_proof_sha256':proof.sha256},source) for r in rows]
                incomes.extend(parsed)
            else:
                endpoint='/fapi/v1/userTrades';source=FILL_SOURCES[2]
                params=dict(symbol=pair,startTime=fetch_left,endTime=right,limit=1000)
                rows=await client._request('GET',endpoint,params,signed=True)
                proof.verify_fills(pair,fetch_left,right,rows)
                parsed=[_parse_fill_row(account,{**r,'_pm_archive_proof_sha256':proof.sha256},source) for r in rows]
                fills.extend(parsed)
            if any(r is None for r in parsed):raise ValueError('native parser rejected a verified archive row')
            page=dict(method='GET',endpoint=endpoint,params=params,rows=rows,
                      archive_manifest_sha256=proof.sha256,exchange_uid_sha256=proof.uid_hash)
            raw_id=f'{account}:{income_type or pair}:{fetch_left}:{right}:{proof.sha256}'
            raws.append((RAW_INSERT,(source,'pm_archive_page',raw_id,json.dumps(page,sort_keys=True),compute_sha256(page))))
            for fact in parsed:
                entity_id=f'{account}:{fact.symbol}:{fact.trade_id}' if kind=='fill' else f'{account}:{fact.income_type}:{fact.tran_id}'
                raws.append((RAW_INSERT,(source,kind,entity_id,json.dumps(fact.raw_payload,sort_keys=True),fact.payload_sha256)))
            cursors.append(CursorRecord(source=source,account_id=account,income_type=income_type,symbol=pair,
                window_start_ms=fetch_left,window_end_ms=right,covered_until_ms=right,returned_count=len(rows),
                last_event_id=max((r.trade_id if kind=='fill' else r.tran_id for r in parsed),default=None),
                page_complete=True,request_status='ok'))
        left=right+1
    return fills,incomes,cursors,raws


async def verify_database(db,account,proof,fills,incomes):
    begin,end=native_time(proof.start),native_time(proof.end+1)
    core_begin=native_time(proof.core_start)
    existing_fills=await db.fetch_all('SELECT account_id,symbol,trade_id,order_id,side,qty,price,quote_qty,commission,commission_asset,realized_pnl,trade_time_utc FROM trading.execution_fact_fill WHERE account_id=$1 AND trade_time_utc >= $2 AND trade_time_utc < $3',account,core_begin,end)
    existing_income=await db.fetch_all('SELECT account_id,tran_id,symbol,income_type,income,asset,trade_id,event_time_utc FROM trading.execution_fact_income WHERE account_id=$1 AND event_time_utc >= $2 AND event_time_utc < $3 AND (income_type=$4 OR event_time_utc >= $5)',account,begin,end,'SPECIAL_FUNDING_FEE',core_begin)
    missing_fill=missing_facts(fills,existing_fills,'fill');missing_income=missing_facts(incomes,existing_income,'income')
    fill_keys={(r.symbol,str(r.trade_id)) for r in fills}
    income_keys={(r.income_type,str(r.tran_id)) for r in incomes}
    if any((r['symbol'],str(r['trade_id'])) not in fill_keys for r in existing_fills):
        raise ValueError('database has fills absent from both complete exports and native API')
    if any(r['income_type'] in INCOME_TYPES and (r['income_type'],str(r['tran_id'])) not in income_keys for r in existing_income):
        raise ValueError('database has economic income absent from complete exports and native API')
    return missing_fill,missing_income


async def run(args):
    account=main_account();cutover=classic_cutover_ms()
    if cutover is None:raise ValueError('archive recovery requires a configured cutover')
    client=ReadOnlyBinanceClient(os.environ['BINANCE_API_KEY'],os.environ['BINANCE_API_SECRET'],
                               use_unified_account=False,base_url='https://fapi.binance.com',instance_id='verified-pm-archive')
    db=DatabaseManager(host=os.getenv('DATABASE_HOST','postgres'),port=int(os.getenv('DATABASE_PORT','5432')),
        database=os.getenv('DATABASE_NAME','trading_platform'),user=os.getenv('DATABASE_USER','trading_user'),password=os.environ['DATABASE_PASSWORD'])
    try:
        uid=await signed_spot_uid_sha256(client)
        proof=load_proof(args.folder,args.manifest_sha256,account,uid,cutover)
        fills,incomes,cursors,raws=await collect_pages(client,proof,account)
        if await signed_spot_uid_sha256(client)!=uid:raise ValueError('signed identity changed during archive read')
        await db.connect()
        missing_fill,missing_income=await verify_database(db,account,proof,fills,incomes)
        summary=dict(dry_run=not args.apply,manifest_sha256=proof.sha256,source='verified_historical_fapi',
            archive_start_ms=proof.start,core_start_ms=proof.core_start,fills=len(fills),income=len(incomes),new_fills=len(missing_fill),new_income=len(missing_income),verified_pages=len(cursors))
        if args.apply:
            async def readback():
                f,i=await verify_database(db,account,proof,fills,incomes)
                if f or i:raise RuntimeError('native archive facts not durably readable; no coverage published')
            await persist_plan(PostgresExecutionFactsSink(db),db,dict(missing_fills=missing_fill,missing_income=missing_income,
                               raw_queries=raws,cursors=cursors,verify_readback=readback))
            summary['written']=True
        print(json.dumps(summary))
    finally:
        await client.close();await db.disconnect()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder');parser.add_argument('--manifest-sha256',required=True);parser.add_argument('--apply',action='store_true')
    asyncio.run(run(parser.parse_args()))
