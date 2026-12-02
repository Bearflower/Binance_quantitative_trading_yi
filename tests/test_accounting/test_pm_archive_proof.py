"""Historical fapi evidence must agree with same-account complete official exports."""
import hashlib
import json
from datetime import datetime,timezone,timedelta
from pathlib import Path
import pytest
from shared.accounting.pm_archive_proof import load_proof,ArchiveProofError

CUTOVER=1795582464000
TIME=1795482001024
UID=123456
UID_HASH=hashlib.sha256(f'binance:uid:{UID}'.encode()).hexdigest()


def bundle(tmp_path):
    official={}
    for name in ('trades.pdf','income.pdf'):
        data=b'%PDF-synthetic-export-'+name.encode();(tmp_path/name).write_bytes(data)
        official[name]=hashlib.sha256(data).hexdigest()
    at=datetime.fromtimestamp(TIME/1000,timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')
    trade=dict(uid=str(UID),time_cst_seconds=at,symbol='TRADFIUSDT',side='SELL',price='10',qty='2',quote_qty='20',commission_raw='0.01 USDT',realized_pnl='1',buyer='false',maker='true',trade_id='101',order_id='202')
    income=dict(time_cst_seconds=at,symbol='TRADFIUSDT',income_type='SPECIAL_FUNDING_FEE',income='-0.12345678',asset='USDT',tran_id='303')
    payload=dict(schema=1,account_id='main',uid=UID,cutover_ms=CUTOVER,start_ms=1793462400000,end_ms=CUTOVER-1,export_start_date='2026-09-02',export_end_date='2026-12-02',export_timezone='Asia/Shanghai',time_precision='second',official_files=official,original_uids={name:UID for name in official},trades=[trade],income=[income])
    raw=json.dumps(payload).encode();(tmp_path/'manifest.json').write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def native_fill():
    return dict(symbol='TRADFIUSDT',id=101,orderId=202,time=TIME,side='SELL',price='10.000',qty='2.000',quoteQty='20.000',commission='0.01000000',commissionAsset='USDT',realizedPnl='1.0000',buyer=False,maker=True)


def native_income():
    return dict(symbol='TRADFIUSDT',tranId=303,time=TIME,incomeType='SPECIAL_FUNDING_FEE',income='-0.12345678',asset='USDT',tradeId='')


def test_same_identity_complete_rows_and_original_millisecond_timestamp(tmp_path):
    pin=bundle(tmp_path);proof=load_proof(tmp_path,pin,'main',UID_HASH,CUTOVER)
    proof.verify_fills('TRADFIUSDT',1795392000000,1795478399999,[])
    proof.verify_fills('TRADFIUSDT',1795478400000,CUTOVER-1,[native_fill()])
    proof.verify_income('SPECIAL_FUNDING_FEE',1795478400000,CUTOVER-1,[native_income()])
    assert proof.symbols=={'TRADFIUSDT'}


@pytest.mark.parametrize('change',['uid','pin','pdf'])
def test_identity_or_original_file_tamper_blocks(tmp_path,change):
    pin=bundle(tmp_path);uid=UID_HASH
    if change=='uid':uid='b'*64
    if change=='pin':pin='a'*64
    if change=='pdf':(tmp_path/'trades.pdf').write_bytes(b'%PDF-changed')
    with pytest.raises(ArchiveProofError):load_proof(tmp_path,pin,'main',uid,CUTOVER)


@pytest.mark.parametrize('change',['missing','extra','quantity','time','order','duplicate'])
def test_missing_extra_ambiguous_or_changed_fill_cannot_certify_coverage(tmp_path,change):
    proof=load_proof(tmp_path,bundle(tmp_path),'main',UID_HASH,CUTOVER);rows=[native_fill()]
    if change=='missing':rows=[]
    if change=='extra':rows.append({**rows[0],'id':999})
    if change=='quantity':rows[0]['qty']='3'
    if change=='time':rows[0]['time']+=1000
    if change=='order':rows[0]['orderId']=999
    if change=='duplicate':rows.append(dict(rows[0]))
    with pytest.raises(ArchiveProofError):proof.verify_fills('TRADFIUSDT',1795478400000,CUTOVER-1,rows)


@pytest.mark.parametrize('change',['amount','type','identity','missing','time'])
def test_income_mismatch_blocks_before_fact_or_cursor_write(tmp_path,change):
    proof=load_proof(tmp_path,bundle(tmp_path),'main',UID_HASH,CUTOVER);rows=[native_income()]
    if change=='amount':rows[0]['income']='0.12345678'
    if change=='type':rows[0]['incomeType']='FUNDING_FEE'
    if change=='identity':rows[0]['tranId']=999
    if change=='missing':rows=[]
    if change=='time':rows[0]['time']+=1000
    with pytest.raises(ArchiveProofError):proof.verify_income('SPECIAL_FUNDING_FEE',1795478400000,CUTOVER-1,rows)


@pytest.mark.parametrize('left,right',[(1793462399000,CUTOVER-1),(1795478400000,CUTOVER),(1795478400001,CUTOVER-1)])
def test_out_of_scope_or_partial_second_window_is_not_covered(tmp_path,left,right):
    proof=load_proof(tmp_path,bundle(tmp_path),'main',UID_HASH,CUTOVER)
    with pytest.raises(ArchiveProofError):proof.verify_fills('TRADFIUSDT',left,right,[])


def test_partial_final_export_day_can_be_present_without_certifying_that_day(tmp_path):
    bundle(tmp_path);path=tmp_path/'manifest.json';payload=json.loads(path.read_text())
    extra={**payload['trades'][0],'time_cst_seconds':'2026-12-02 12:00:00','trade_id':'999'}
    payload['trades'].append(extra);raw=json.dumps(payload).encode();path.write_bytes(raw)
    proof=load_proof(tmp_path,hashlib.sha256(raw).hexdigest(),'main',UID_HASH,CUTOVER)
    assert proof.end<CUTOVER and len(proof.trades)==2
