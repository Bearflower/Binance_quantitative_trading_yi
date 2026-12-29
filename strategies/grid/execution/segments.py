"""UTC millisecond ranges. Do not infer completeness from the row count."""
from copy import deepcopy
import json
import hashlib
from .history_window import _ANCHOR_TIME as ANCHOR

SPAN = 7 * 86400000
CHANNELS={'orders':('/fapi/v1/allOrders','orderId'),'trades':('/fapi/v1/userTrades','id'),'income':('/fapi/v1/income','tranId')}
def need(ok,reason):
    if not ok:raise ValueError(reason)
def digest(x):
    return hashlib.sha256(json.dumps(x,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()

def bounds(start,end,split):
    need(type(start) is int and start==ANCHOR and type(end) is int and start<end
         and end<=253402300799999 and type(split) is bool,'window')
    # Each endpoint receives inclusive start/end timestamps. Keep at most
    # seven days per request. The second capture splits each interval again.
    ranges=[]
    for lo in range(start,end+1,SPAN):
        hi=min(end,lo+SPAN-1)
        if split and lo<hi:
            mid=(lo+hi)//2
            ranges.extend(((lo,mid),(mid+1,hi)))
        else:
            ranges.append((lo,hi))
    return ranges

def request(kind,l,h):
    return dict(method='GET',path=CHANNELS[kind][0],params=dict(startTime=l,endTime=h,limit=1000,
                **({} if kind=='income' else {'symbol':'ETHUSDT'})))
def collect(get,identity,end,split):
    """get must provide trusted transport receipts, not flags inferred from row counts.
    Second independent snapshot is time-partitioned, never page by last trade time."""
    rows={};receipts={}
    for kind in CHANNELS:
        rows[kind]=[];receipts[kind]=[]
        for l,h in bounds(ANCHOR,end,split):
            q=request(kind,l,h)
            raw=deepcopy(get(deepcopy(q)))
            body=raw.pop('rows')
            need(type(body) is list and len(body)<1000,'saturated')
            need(all(isinstance(row,dict) and type(row.get('time')) is int
                     and l<=row['time']<=h for row in body),'response_range')
            need(raw['request']==q and raw['account_hash']==identity,'request')
            need(raw['response_digest']==digest(body),'response_digest')
            check_receipt(raw,end,raw['received_ms'])
            receipts[kind].append(raw)
            rows[kind].extend(body)
    return rows,receipts
def no_continuation(r):
    # An explicit null indicates the end. Zero, False and empty strings are ambiguous.
    need(r.get('next_cursor') is None and r.get('has_more',False) is False and
         r.get('page_complete',True) is True and r.get('terminal',True) is True and
         r.get('body_complete',True) is True and r.get('deferred',False) is False and
         r.get('truncated',False) is False,'incomplete')

def check_receipt(r,end,done):
    no_continuation(r)
    need(type(r['sent_ms']) is int and type(r['received_ms']) is int and
         end<=r['sent_ms']<=r['received_ms']<=done<end+10000,'deferred')
    need(r['http_status']==200 and r['body_complete'] is True and r['terminal'] is True
         and r['deferred'] is False and r['truncated'] is False,'incomplete')
def validate(a,split):
    no_continuation(a)
    need(type(a['done']) is int and type(a['end']) is int and
         0<=a['done']-a['end']<10000,'deadline')
    intervals=bounds(a['start'],a['end'],split)
    need(type(a['done']) is int and set(a['receipts'])==set(CHANNELS),'receipt_set')
    for kind,(_,key) in CHANNELS.items():
        rows=a[kind]; receipts=a['receipts'][kind]
        need(type(rows) is list and type(receipts) is list and len(receipts)==len(intervals),'count')
        ids=set()
        pages={}
        for i,(lo,hi) in enumerate(intervals):
            pages.setdefault((lo-ANCHOR)//SPAN,[]).append((lo,hi,i))
        parts=[[] for _ in intervals]
        for row in rows:
            need(type(row['time']) is int and a['start']<=row['time']<=a['end'],'time')
            uid=(row['incomeType'] if kind=='income' else '',str(row[key]))
            need(uid not in ids and uid[1] not in ('None',''),'duplicate')
            ids.add(uid)
            for lo,hi,i in pages[(row['time']-ANCHOR)//SPAN]:
                if lo<=row['time']<=hi:
                    parts[i].append(row)
                    break
            else:
                raise ValueError('uncovered_row')
        for r,(l,h),part in zip(receipts,intervals,parts):
            need(len(part)<1000,'saturated')
            need(r['request']==request(kind,l,h) and r['account_hash']==a['identity'],'binding')
            check_receipt(r,a['end'],a['done'])
            need(r['response_digest']==digest(part),'missing_rows')

def check_history(a):
    start,end=a['start'],a['end']
    need(type(start) is int and start==ANCHOR and type(end) is int and end>start
         and type(a['done']) is int and 0<=a['done']-end<10000,'window')
    if 'receipts' not in a:
        # Compatibility with frozen short local ledger fixtures only. The
        # mandatory host guard always requires transport receipts, even here.
        need(end-start<SPAN and all(type(a[k]) is list and len(a[k])<1000
             for k in CHANNELS),'page')
        return
    count=len(a['receipts']['orders'])
    validate(a,count!=len(bounds(start,end,False)))
