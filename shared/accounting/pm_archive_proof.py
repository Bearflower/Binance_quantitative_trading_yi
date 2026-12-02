"""Validate signed historical fapi pages against pinned complete Binance exports.

This is historical PM-ledger evidence served by the classic read endpoint. It is
never represented as a papi request, and it cannot cover a classic or partial
second window. Original API milliseconds are retained in the facts.
"""
from datetime import datetime,timedelta,timezone
from decimal import Decimal,InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import unicodedata

from .economic_ledger import INCOME_TYPES

BEIJING=timezone(timedelta(hours=8))


class ArchiveProofError(ValueError):
    pass


def require(condition,message):
    if not condition:
        raise ArchiveProofError(message)


def number(value):
    try:
        require(not isinstance(value,bool),'boolean amount')
        result=Decimal(str(value))
        require(result.is_finite(),'nonfinite amount')
        return result
    except (InvalidOperation,TypeError) as exc:
        raise ArchiveProofError('invalid amount') from exc


def identifier(value):
    text=str(value)
    require(bool(re.fullmatch(r'[0-9]{1,30}',text)),'invalid native identifier')
    return str(int(text))


def symbol(value):
    require(isinstance(value,str) and 0<len(value)<=40,'invalid symbol')
    return unicodedata.normalize('NFKC',value)


def stamp(value):
    try:
        return int(datetime.strptime(value,'%Y-%m-%d %H:%M:%S').replace(tzinfo=BEIJING).timestamp()*1000)
    except (TypeError,ValueError) as exc:
        raise ArchiveProofError('invalid export timestamp') from exc


def file_hash(path):
    digest=hashlib.sha256()
    with path.open('rb') as stream:
        while block:=stream.read(1024*1024):digest.update(block)
    return digest.hexdigest()


class PMArchiveProof:
    def __init__(self,payload,pin):
        self.payload=payload
        self.uid_hash=hashlib.sha256(f"binance:uid:{payload['uid']}".encode()).hexdigest()
        self.sha256=pin
        self.start=payload['start_ms'];self.end=payload['end_ms'];self.cutover=payload['cutover_ms']
        self.core_start=payload.get('core_start_ms',self.start)
        require(type(self.core_start) is int and self.start<=self.core_start<=self.end and self.core_start%1000==0,'invalid core archive interval')
        self.trades=payload['trades'];self.income=payload['income']
        for rows,keys in ((self.trades,('symbol','trade_id')),(self.income,('income_type','tran_id'))):
            require(isinstance(rows,list) and len(rows)<=100000,'export row limit')
            seen=set()
            for row in rows:
                require(isinstance(row,dict),'invalid export row')
                at=stamp(row.get('time_cst_seconds'))
                require(self.export_start<=at<self.export_end+86400000,'row outside declared export dates')
                key=tuple(row.get(k) for k in keys)
                require(key not in seen,'duplicate export identity');seen.add(key)
        for row in self.trades:
            require(identifier(row.get('uid'))==str(payload['uid']),'trade belongs to another UID')
            symbol(row.get('symbol'));identifier(row.get('trade_id'));identifier(row.get('order_id'))
        for row in self.income:
            require(row.get('income_type') in (*INCOME_TYPES,'TRANSFER'),'unsupported or unresolved export type')
            identifier(row.get('tran_id'));number(row.get('income'))
        self.symbols={symbol(r['symbol']) for r in self.trades if self.core_start<=stamp(r['time_cst_seconds'])<=self.end}
        self.symbols.update(symbol(r['symbol']) for r in self.income
                            if r.get('symbol') and r['income_type'] in INCOME_TYPES
                            and self.core_start<=stamp(r['time_cst_seconds'])<=self.end)

    @property
    def export_start(self):
        return int(datetime.strptime(self.payload['export_start_date'],'%Y-%m-%d').replace(tzinfo=BEIJING).timestamp()*1000)

    @property
    def export_end(self):
        # The current export day may be partial. Certify completed days only.
        return int(datetime.strptime(self.payload['export_end_date'],'%Y-%m-%d').replace(tzinfo=BEIJING).timestamp()*1000)

    def window(self,left,right):
        require(type(left) is int and type(right) is int,'integer window required')
        require(self.start<=left<=right<=self.end<self.cutover,'window outside PM archive scope')
        require(left%1000==0 and (right+1)%1000==0,'export cannot certify a partial second')

    def verify_fills(self,pair,left,right,rows):
        self.window(left,right);pair=symbol(pair)
        require(isinstance(rows,list) and len(rows)<1000,'truncated or invalid fill page')
        expected={identifier(r['trade_id']):r for r in self.trades
                  if symbol(r['symbol'])==pair and left<=stamp(r['time_cst_seconds'])<=right}
        seen=set()
        for row in rows:
            key=identifier(row.get('id'));require(key not in seen and key in expected,'extra or duplicate fill')
            seen.add(key);export=expected[key]
            require(symbol(row.get('symbol'))==pair,'wrong fill symbol')
            require(type(row.get('time')) is int and left<=row['time']<=right,'fill outside window')
            require(row['time']//1000==stamp(export['time_cst_seconds'])//1000,'fill timestamp differs')
            require(identifier(row.get('orderId'))==identifier(export['order_id']) and row.get('side')==export['side'],'fill owner identity differs')
            for field,native in (('price','price'),('qty','qty'),('quote_qty','quoteQty'),('realized_pnl','realizedPnl')):
                require(number(export[field])==number(row.get(native)),'fill amount differs: '+field)
            fee=re.fullmatch(r'([+-]?[0-9.]+)\s*([A-Z]+)',export.get('commission_raw',''))
            require(fee is not None and number(fee[1])==number(row.get('commission')) and fee[2]==row.get('commissionAsset'),'fill commission differs')
            require(type(row.get('buyer')) is bool and str(row['buyer']).lower()==export['buyer'],'buyer flag differs')
            require(type(row.get('maker')) is bool and str(row['maker']).lower()==export['maker'],'maker flag differs')
        require(seen==set(expected),'official export fills missing from API page')

    def verify_income(self,kind,left,right,rows):
        self.window(left,right)
        require(kind in INCOME_TYPES and isinstance(rows,list) and len(rows)<1000,'invalid or truncated income page')
        expected={identifier(r['tran_id']):r for r in self.income
                  if r['income_type']==kind and left<=stamp(r['time_cst_seconds'])<=right}
        seen=set()
        for row in rows:
            key=identifier(row.get('tranId'));require(key not in seen and key in expected,'extra or duplicate income')
            seen.add(key);export=expected[key]
            require(row.get('incomeType')==kind and (row.get('symbol') or '')==unicodedata.normalize('NFKC',export['symbol']),'income identity differs')
            require(type(row.get('time')) is int and left<=row['time']<=right,'income outside window')
            require(row['time']//1000==stamp(export['time_cst_seconds'])//1000,'income timestamp differs')
            require(number(row.get('income'))==number(export['income']) and row.get('asset')==export['asset'],'income amount or asset differs')
        require(seen==set(expected),'official export income missing from API page')


def load_proof(folder,pin,account_id,uid_hash,cutover):
    root=Path(folder).resolve();path=root/'manifest.json'
    require(path.is_file() and not path.is_symlink() and path.stat().st_size<=16*1024*1024,'missing or oversized manifest')
    raw=path.read_bytes();require(hashlib.sha256(raw).hexdigest()==pin,'archive manifest hash differs')
    try:payload=json.loads(raw)
    except (ValueError,TypeError) as exc:raise ArchiveProofError('invalid manifest JSON') from exc
    require(isinstance(payload,dict) and payload.get('schema')==1,'unsupported manifest')
    require(type(payload.get('uid')) is int and payload['uid']>0,'missing export UID')
    require(hashlib.sha256(f"binance:uid:{payload['uid']}".encode()).hexdigest()==uid_hash,'export UID differs from signed identity')
    require(payload.get('original_uids')=={'trades.pdf':payload['uid'],'income.pdf':payload['uid']},'both official export UIDs must match')
    require(payload.get('account_id')==account_id and payload.get('cutover_ms')==cutover,'archive account or cutover differs')
    require(type(payload.get('start_ms')) is int and type(payload.get('end_ms')) is int and payload['start_ms']<=payload['end_ms']<cutover,'invalid archive PM interval')
    require(payload.get('export_timezone')=='Asia/Shanghai' and payload.get('time_precision')=='second','unknown export time convention')
    files=payload.get('official_files')
    require(isinstance(files,dict) and set(files)=={'trades.pdf','income.pdf'},'two original PDFs required')
    for name,digest in files.items():
        original=root/name
        require(original.is_file() and not original.is_symlink() and file_hash(original)==digest,'original PDF hash differs')
    proof=PMArchiveProof(payload,pin)
    require(proof.export_start<=proof.start<=proof.end<proof.export_end,'archive includes incomplete export day')
    proof.window(proof.start,proof.end)
    return proof
