"""Evidence only. Never clear a latch, authorize trading or replace an observation."""
from decimal import Decimal as D, localcontext
from datetime import datetime, timezone, timedelta
import re
from ai_tuner.monitor.observation_clock import clock_fields,valid_clock
from shared.evidence_tap import digest

LIMIT={'main':300000,'grid':60000}
WARN={'main':90000,'grid':45000}
ZONE=timezone(timedelta(hours=8))


class Missing(ValueError):
    pass


def need(ok,reason):
    if not ok:
        raise Missing(reason)


def number(value):
    need(isinstance(value,str) and re.fullmatch(r'-?[0-9]{1,20}(?:\.[0-9]{1,20})?',value),'amount')
    return D(value)


def integer(n):
    return type(n) is int and 0<n<253402300800000


def inspect_account(b,clocks):
    s=b['snapshot']
    wallet=number(s['totalWalletBalance'])
    upnl=number(s['totalUnrealizedProfit'])
    equity=number(s['totalMarginBalance'])
    need(wallet+upnl==equity and equity>0,'equity')
    assets={r['asset']:r for r in s['assets']}
    need(len(assets)==len(s['assets']) and 'USDT' in assets,'assets')
    for name,row in assets.items():
        need((number(row['walletBalance']),number(row['unrealizedProfit']))==
             ((wallet,upnl) if name=='USDT' else (0,0)),'asset_mismatch')
    inventory={}
    total=D(0)
    for r in s['positions']:
        sym=r['symbol']
        need(re.fullmatch('[A-Z0-9]{2,22}USDT',sym) and sym not in inventory and r['positionSide']=='BOTH','position')
        q=number(r['positionAmt'])
        need(q!=0,'quantity')
        if r.get('markPrice') is not None:need(number(r['markPrice'])>0,'mark_price')
        if r.get('entryPrice') is not None:need(number(r['entryPrice'])>0,'entry_price')
        inventory[sym]=(q,r.get('entryPrice'))
        total+=number(r['unrealizedProfit'])
    need(total==upnl,'unrealized')
    t,m=b['start']; u,n=b['finish']
    need(integer(t) and integer(u) and 0<=u-t<=2000,'capture_duration')
    for probe in ([b['probe']] if b.get('probe') else [])+list(reversed(clocks)):
        fields=clock_fields(tuple(probe),t,u,m,n)
        if not fields:continue
        bound=fields['clock_bounds']
        row=dict(fields,request_started_at_ms=t,observed_at_ms=u)
        if not valid_clock(row):continue
        lo=t+bound['offset_lower_ms'];hi=u+bound['offset_upper_ms']
        if 0<=hi-lo<=4000 and abs(lo-t)<=3000 and abs(hi-u)<=3000:
            return lo,hi,wallet,inventory,equity,bound['source_sha256']
    raise Missing('trusted_clock_missing')


def cover(records,left,right,kind,sym=None):
    spans=[]
    for row in records:
        if row['channel']!=kind or row['symbol']!=sym:continue
        a,b=row['left'],row['right']
        need(integer(a) and integer(b) and a<=b,'coverage_range')
        if b<left or a>right:continue
        count=row['count']
        need(row['complete'] is True and type(count) is int and count>=0,'partial')
        ts=row['times']
        need(len(ts)==count and all(integer(t) and a<=t<=b for t in ts),'unproven_events')
        need(not any(left<=t<=right for t in ts),'activity')
        spans.append((a,b))
    cursor=left
    for a,b in sorted(spans):
        if a<=cursor:cursor=max(cursor,b+1)
    need(cursor>right,kind+'_coverage')


def _review(lane,left,right,events):
    a,b=left['t'],right['t']
    need(integer(a) and integer(b) and b-a>LIMIT[lane],'not_gap')
    need(b-a<=86400000,'manual_long_window')
    need(left['policy']==right['policy'] and re.fullmatch('[a-f0-9]{64}',left['policy']),'policy_change')
    need(left['safe'] is True and right['safe'] is True,'risk_hold')
    if lane=='grid':
        need(datetime.fromtimestamp(a/1000,ZONE).date()==datetime.fromtimestamp(b/1000,ZONE).date(),'cross_day')
    peak=number(left['peak']);base=number(left['base'])
    need(peak>=number(left['equity'])>0 and base>0 and base==number(right['base']),'baseline')
    adjust=number(left['adjust'])
    need(adjust==number(right['adjust']) and (lane=='main' or adjust==0),'transfer')
    clocks=[x['body']['probe'] for x in events if x['kind']=='clock']
    coverage=[x['body'] for x in events if x['kind']=='coverage']
    observations=[]
    for event in events:
        body=event['body']
        if event['kind']=='account':
            if a-5000<=body['finish'][0]<=b+5000:
                lo,hi,wallet,inv,eq,clock=inspect_account(body,clocks)
                observations.append((lo,hi,wallet,inv,eq,clock))
        elif event['kind']=='mark':
            need(body['symbol']=='ETHUSDT' and number(body['price'])>0 and integer(body['time']),'mark_price')
        elif event['kind'] in ('invalid','activity') and (a-5000<=event['arrival'][0]<=b+5000
                or (integer(body.get('time')) and a<=body['time']<=b)):
            raise Missing('activity_or_invalid')
    observations.sort(key=lambda x:x[0])
    need(len(observations)>=3,'backup_missing')
    wallet,inventory=observations[0][2:4]
    need(all(z[2:4]==(wallet,inventory) for z in observations),'exposure_changed')
    need(lane!='grid' or set(inventory)<={'ETHUSDT'},'grid_symbol')
    for t,point in ((a,left),(b,right)):
        need(any(abs(z[0]-t)<=5000 and abs(z[1]-t)<=5000 and z[4]-adjust==number(point['equity'])
                 for z in observations),'endpoint_mismatch')
    cover(coverage,a+1,b,'income')
    symbols=set(inventory)|({'ETHUSDT'} if lane=='grid' else set())
    symbols.update(r['symbol'] for r in coverage if r.get('channel')=='trades'
                   and r['left']<=b and r['right']>a)
    if lane=='main':
        for r in coverage:
            if r['channel']=='trades' and r['left']<=b and r['right']>a:
                scope=r.get('scope')
                need(isinstance(scope,list) and r['symbol'] in scope and len(scope)==len(set(scope))
                     and set(inventory)<=set(scope),'scope_missing')
                symbols.update(scope)
    need(symbols and all(isinstance(s,str) and re.fullmatch('[A-Z0-9]{2,22}USDT',s) for s in symbols),
         'trade_scope_unproven')
    for sym in symbols:
        cover(coverage,a+1,b,'trades',sym)
    if lane=='grid':cover(coverage,a+1,b,'orders','ETHUSDT')
    prev=a;worst=0;count=0;last_hi=a
    for lo,hi,_,_,eq,_ in observations:
        if not (a<lo<=hi<b):continue
        need(lo>last_hi,'ambiguous_time')
        last_hi=hi
        worst=max(worst,hi-prev)
        prev=lo;count+=1
        # Earliest possible previous instant bounds the next interval.
    worst=max(worst,b-prev)
    need(count and worst<=LIMIT[lane],'spacing')
    # Include all observed valuations. An unseen higher peak must never be written back.
    peak=max([peak]+[z[4]-adjust for z in observations])
    trough=min([number(left['equity']),number(right['equity'])]+[z[4]-adjust for z in observations])
    if lane=='main':need(peak-trough<base*D('.05'),'drawdown')
    else:need(peak-trough<D('30') and base-trough<D('15'),'drawdown')
    need(peak==number(right['peak']),'high_water_change')
    return dict(status='EVIDENCE_MATCHED_REVIEW_ONLY',count=count,max_gap_ms=worst,
                clock_digest=digest([z[-1] for z in observations]))


def review(lane,identity,left,right,events):
    result=dict(lane=lane,from_ms=left.get('t'),to_ms=right.get('t'),
                status='BLOCKED',trading_allowed=False,writeback=False,approval=False)
    try:
        with localcontext() as ctx:
            ctx.prec=60
            need(all(x['identity']==identity and x['lane']==lane and x['dropped']==0
                     for x in events),'binding_or_loss')
            result.update(_review(lane,left,right,events))
            result['proof']=digest([left,right,events])
    except Missing as exc:
        result['reason']=str(exc)
    except Exception:
        result['reason']='malformed'
    return result
