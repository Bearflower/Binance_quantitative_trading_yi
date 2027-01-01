"""Validate append-only, locked, flat activity on SQLite RAM copies."""
import hashlib,json,sqlite3
from decimal import Decimal as D
from datetime import datetime,timezone,timedelta

def need(condition,reason):
    if not condition:
        raise ValueError(reason)

def day(t):
    return datetime.fromtimestamp(t/1000,timezone(timedelta(hours=8))).date().isoformat()

def canonical(obj):
    return json.dumps(obj,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False)

def fingerprint(c):
    h=hashlib.sha256()
    for line in c.iterdump():
        h.update(line.encode()+b'\0')
    return h.hexdigest()

def publication_time(ts, written, payload_ts, previous, end):
    # DecisionStore.publish timestamps the INSERT after BEGIN IMMEDIATE.
    # Bound this read-only proof by the writer's 10 second SQLite timeout.
    need(all(type(t) is int for t in (ts, written, payload_ts, previous, end))
         and previous < ts == payload_ts <= written <= end
         and written-ts <= 10000, 'decision time')
    return written

def verify(old,live,begin,end,amount):
    need(0<begin<end and not live.in_transaction,'time')
    c=sqlite3.connect(':memory:')
    try:
        live.backup(c)
        need(c.execute('pragma integrity_check').fetchall()==[('ok',)],'integrity')
        need(not c.execute("select 1 from sqlite_master where type='trigger'").fetchone(),'trigger')
        last,t,e=old.execute('select id,created_at_ms,equity from equity_checkpoint order by id desc limit 1').fetchone()
        peak=max(D(v) for v, in old.execute('select peak_equity from equity_checkpoint where baseline_verified=1'))
        need(t<begin and day(t)<day(begin) and D(amount)==D(e)>0 and peak-D(e)>=30,'equity')
        prev=begin-1
        count=0
        for count,row in enumerate(c.execute('select * from equity_checkpoint where id>? order by id',(last,)),1):
            i,d,b,ok,a,p,tr,ts,cycle=row
            need(i==last+count and ok==1 and tr=='none' and cycle is None,'sequence')
            need(type(ts)==int and prev<ts<=end and d==day(ts),'checkpoint time')
            need(D(b)==D(a)==D(e) and D(p)==peak,'baseline')
            prev=ts
        need(c.execute("select seq from sqlite_sequence where name='equity_checkpoint'").fetchall()==[(last+count,)],'counter')
        c.execute('delete from equity_checkpoint where id>?',(last,))
        c.execute("update sqlite_sequence set seq=? where name='equity_checkpoint'",(last,))
        high,config=old.execute('select rowid,config_hash from decisions order by rowid desc limit 1').fetchone()
        n=0
        prev=begin-1
        for n,(idx,key,ts,raw,cfg,written) in enumerate(c.execute('select rowid,* from decisions where rowid>? order by rowid',(high,)),1):
            j=json.loads(raw)
            need(idx==high+n and cfg==config,'decision index/config')
            prev=publication_time(ts,written,j['calculated_at_ms'],prev,end)
            need(canonical(j)==raw and key=='grid-'+hashlib.sha256((raw+cfg).encode()).hexdigest()[:32],'decision digest')
            need(j['symbol']=='ETHUSDT' and j['state'] in ('PRICE_EMERGENCY','TREND_CONFIRMED_1H','EXTREME_STRONG_TREND','NORMAL_STRONG_TREND'),'not exit')
            need(j['executable'] is True and not (j.get('feasibility') or {}).get('feasible'),'action')
            for tf,limit in [('15m',1800000),('1h',5400000),('4h',18000000)]:
                need(0<ts-j['last_closed_kline_ms'][tf]<=limit,'candles')
        c.execute('delete from decisions where rowid>?',(high,))
        sql="select value from schema_meta where key='signal_execution_receipt_v1'"
        a,=old.execute(sql).fetchone()
        b,=c.execute(sql).fetchone()
        ref=json.loads(a)
        r=json.loads(b)
        need(ref['state']=='LOCKED' and ref['risk']=='EXIT_LOCKED' and ref['processed'] is False and ref['account'] is None,'frozen state')
        if n:
            ref.update(decision_id=key,signal_state=j['state'])
        if n or b!=a:
            need(type(r['updated_at_ms'])==int and max(prev,begin)<=r['updated_at_ms']<=end and type(r['stream_ready'])==bool,'receipt')
            ref.update(updated_at_ms=r['updated_at_ms'],stream_ready=r['stream_ready'])
            need(canonical(ref)==canonical(r),'receipt drift')
            c.execute("update schema_meta set value=? where key='signal_execution_receipt_v1'",(a,))
        need(fingerprint(c)==fingerprint(old),'historical mismatch')
        return count,n
    finally:
        c.close()
