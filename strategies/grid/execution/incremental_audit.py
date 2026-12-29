"""Read-only supplement to handoff. Never grants writer authority."""
import hashlib
from collections import Counter, defaultdict
from decimal import Decimal as D

from .history_window import ITEMS, TABLES, digest, _ANCHOR_HASH, _ANCHOR_TIME
from .risk import beijing_day, beijing_day_start_ms
from .audit import _scan


def require(value, reason):
    if not value:
        raise ValueError(reason)


def index(rows, key):
    out = {}
    for r in rows:
        k = str(r[key])
        require(k and k != 'None' and k not in out, 'duplicate_or_missing_' + key)
        out[k] = r
    return out


def frozen(c, flags):
    identity, = c.execute("select value from schema_meta where key='account_identity'").fetchone()
    require(len(ITEMS)==52, 'manifest')
    original = set()
    for i, expected in ITEMS.items():
        row = c.execute('select rowid as seq,* from order_intent where rowid=?',(i,)).fetchone()
        key = row['client_order_id']
        links = [tuple(p) for p in c.execute('select * from pair where source_client_order_id=? or reverse_client_order_id=? order by rowid',(key,key))]
        fills = [tuple(p) for p in c.execute('select * from fill where client_order_id=? order by rowid',(key,))]
        require(digest([identity,dict(row),flags.get(key),links,fills])==expected, 'frozen_item')
        original.add(key)
    return identity, original


def reconcile_epoch(orders, links, fills, closed):
    by_id = index(orders,'client_order_id')
    require(len({o['epoch_id'] for o in orders})==1, 'epoch')
    source = {}
    for link in links:
        a,b = link['source_client_order_id'],link['reverse_client_order_id']
        require(a in by_id and b in by_id and a!=b and b not in source, 'link')
        u,v = by_id[a],by_id[b]
        require(u['epoch_id']==link['epoch_id']==v['epoch_id'] and u['role'] in ('ENTRY','REVERSE')
                and v['role']=='REVERSE' and u['side']!=v['side']
                and v['level_index']-u['level_index']==(1 if u['side']=='BUY' else -1)
                and D(link['quantity'])==D(v['quantity']), 'cross_epoch_or_wrong_level')
        source[b]=a
    for k,o in by_id.items():
        require((k in source)==(o['role']=='REVERSE'), 'missing_pair')
        seen=set()
        while k in source:
            require(k not in seen, 'cycle')
            seen.add(k)
            k=source[k]
    lots=defaultdict(D)
    used=defaultdict(D)
    position=D(0)
    seen=set()
    stream=sorted(fills,key=lambda r:(r['time'],int(r['id'])))
    for idx,event in enumerate(stream):
        k=event['key']
        q=D(event['qty'])
        o=by_id[k]
        require(event['id'] not in seen and q>0 and o['side'] in ('BUY','SELL')
                and o['side']==event['side'], 'bad_fill')
        seen.add(event['id'])
        used[k]+=q
        if o['role']=='ENTRY':
            lots[k]+=q
        elif o['role']=='REVERSE':
            parent=source[k]
            # A pair may only consume its own unmatched source. Ambiguous chains
            # (including a reverse that opens a new leg) require further proof.
            require(lots[parent]>=q, 'unproven_reverse_allocation')
            lots[parent]-=q
        elif o['role']=='EXIT':
            require(event.get('reduceOnly') is True, 'exit_not_reduce_only')
            # Account for every execution separately. Allocate only a contiguous,
            # complete reduce-only order, never infer which fill went to which lot.
            if idx+1<len(stream) and stream[idx+1]['key']==k:
                continue
            require(not any(x['key']==k for x in stream[idx+1:]),'interleaved_exit')
            q=used[k]
            targets=[i for i,n in lots.items() if n and by_id[i]['side']!=o['side']]
            require(event.get('reduceOnly') is True and (len(targets)==1 or
                    sum(lots[i] for i in targets)==q), 'ambiguous_exit')
            left=q
            for i in targets:
                size=min(left,lots[i])
                lots[i]-=size
                left-=size
            require(not left,'exit_overflow')
        else:
            raise ValueError('unsupported_exit')
        position+=q if o['side']=='BUY' else -q
    reserved=defaultdict(D)
    for k,o in by_id.items():
        q=D(o['quantity'])
        require(0<=used[k]<=q and q>0 and used[k]==D(o['executed_qty']), 'fill_quantity')
        require(o['status'] in ('FILLED','CANCELED','EXPIRED','NEW','PARTIALLY_FILLED'), 'unknown_order')
        if o['status']=='FILLED':
            require(q==used[k],'not_filled')
        if o['status'] in ('NEW','PARTIALLY_FILLED'):
            require(not closed, 'outstanding_order')
            if k in source:
                reserved[source[k]]+=q-used[k]
    require(all(n<=lots[k] for k,n in reserved.items()),'over_reserved')
    if closed:
        require(not position and not any(lots.values()), 'unsettled_lots')
    return position, sum(reserved.values())


def history(c, evidence):
    a=evidence
    start,end=a['start'],a['end']
    from .segments import check_history
    check_history(a)
    require(all(start<=r['time']<=end and r['symbol']=='ETHUSDT' for k in ('trades','orders') for r in a[k]), 'trade_range')
    trades=index(a['trades'],'id')
    incoming=Counter()
    for t in trades.values():
        require(t['commissionAsset']=='USDT' and t['positionSide']=='BOTH','trade_contract')
        for kind,amount in [('REALIZED_PNL',D(t['realizedPnl'])),('COMMISSION',-D(t['commission']))]:
            if amount:incoming[(str(t['id']),kind,amount)]+=1
    seen=set()
    cash=defaultdict(D)
    for r in a['income']:
        kind=r['incomeType']
        tag=(kind,str(r['tranId']))
        require(tag not in seen and r['asset']=='USDT' and r['symbol']=='ETHUSDT' and
                start<=r['time']<=end and kind in ('COMMISSION','REALIZED_PNL','FUNDING_FEE'),'income')
        seen.add(tag)
        amt=D(r['income'])
        require(amt.is_finite(),'invalid_cash')
        cash[kind]+=amt
        if kind!='FUNDING_FEE':incoming[(str(r['tradeId']),kind,amt)]-=1
    require(not any(incoming.values()),'income_trade_mismatch')
    points=c.execute('select * from equity_checkpoint where id>=70812 order by id').fetchall()
    first=points[0]
    require(digest(tuple(first))==_ANCHOR_HASH,'anchor')
    balance=D(first['equity'])+sum(cash.values())
    require(balance==D(a['wallet']) and balance+D(a['upnl'])==D(a['equity']), 'wallet')
    prev=first
    peak=D(prev['peak_equity'])
    gaps=[]
    dd=loss=D(0)
    for r in points[1:]:
        ts=r['created_at_ms']
        delta=ts-prev['created_at_ms']
        require(r['id']==prev['id']+1 and delta>0 and r['day_beijing']==beijing_day(ts)
                and r['baseline_verified']==1 and r['transfer_fingerprint']=='none','checkpoint')
        if delta>60000:gaps.append(delta)
        if r['day_beijing']!=prev['day_beijing']:
            require(ts-beijing_day_start_ms(ts)<=60000 and r['baseline_equity']==r['equity']
                    and r['equity']==prev['equity'] and not any(t['time']<=ts for t in trades.values())
                    and not any(t['time']<=ts for t in a['income']), 'unproven_rollover')
        else:require(r['baseline_equity']==prev['baseline_equity'],'baseline_changed')
        eq=D(r['equity'])
        peak=max(peak,eq)
        require(eq>0 and peak==D(r['peak_equity']),'peak')
        dd=max(dd,peak-eq)
        loss=max(loss,D(r['baseline_equity'])-eq)
        prev=r
    require(beijing_day(end)==prev['day_beijing'] and 0<=end-prev['created_at_ms']<=60000,'stale_risk')
    return dict(cash=dict(cash),wallet_delta=sum(cash.values()),unrealized=D(a['upnl']),
                equity_delta=D(a['equity'])-D(first['equity']),max_drawdown=dd,max_day_loss=loss,
                checkpoints=len(points),gaps_ms=gaps)


def audit(c,a):
    latest=prefix(c)
    flags=_scan(c)
    identity,original=frozen(c,flags)
    require(hashlib.sha256(identity.encode()).hexdigest()==a['identity'],'identity')
    finance=history(c,a)
    reports=[]
    blocks=[]
    if [tuple(r) for r in c.execute('select rowid,* from execution_cursor')]!=[(1,1,latest[1])]:
        blocks.append('cursor')
    if finance['gaps_ms']:blocks.append('checkpoint_spacing_review')
    epochs=list(c.execute('select * from grid_epoch where id>44 order by id'))
    require([e['id'] for e in epochs]==list(range(45,45+len(epochs))), 'epoch_gap')
    all_orders=list(c.execute('select rowid as seq,* from order_intent where epoch_id>44'))
    by_key=index(all_orders,'client_order_id')
    remote=index(a['orders'],'clientOrderId')
    require(set(by_key)==set(remote),'order_set')
    by_oid=index(all_orders,'exchange_order_id')
    require(len(by_oid)==len(index(a['orders'],'orderId')),'order_count')
    open_keys=index(a['open_orders'],'clientOrderId')
    require(set(open_keys)=={k for k,v in by_key.items() if v['status'] in ('NEW','PARTIALLY_FILLED')},'open_orders')
    for k,o in by_key.items():
        r=remote[k]
        require(r['status']==o['status'] and str(r['orderId'])==o['exchange_order_id']
            and r['side']==o['side'] and D(r['origQty'])==D(o['quantity'])
            and D(r['executedQty'])==D(o['executed_qty'])
            and (o['role']=='EXIT' or D(r['price'])==D(o['price'])), 'order_mismatch')
        if k in open_keys:
            require(all(open_keys[k][f]==r[f] for f in ('side','status','orderId','origQty','executedQty','price','reduceOnly')), 'order_race')
    trades=index(a['trades'],'id')
    fills=index(c.execute('select f.* from fill f join order_intent o using(client_order_id) where o.epoch_id>44'),'trade_id')
    require(set(fills)==set(trades),'missing_fill')
    events=defaultdict(list)
    for k,t in trades.items():
        o=by_oid[str(t['orderId'])]
        f=fills[k]
        key=o['client_order_id']
        require(f['client_order_id']==key and f['exchange_order_id']==o['exchange_order_id']
                and D(f['quantity'])==D(t['qty']) and D(f['price'])==D(t['price']), 'fill_mismatch')
        events[o['epoch_id']].append(dict(t,key=key,reduceOnly=remote[key]['reduceOnly']))
    stops=index(a['stops'],'clientAlgoId')
    local=index(c.execute('select * from protection where epoch_id>44'),'client_algo_id')
    active=index(a['open_stops'],'clientAlgoId')
    require(set(local)==set(stops) and set(active)=={k for k,r in local.items() if r['status']=='NEW'},'stop_set')
    for k,s in local.items():
        r=stops[k]
        require(str(r['algoId'])==s['exchange_algo_id'] and D(r['triggerPrice'])==D(s['trigger_price'])
                and r['symbol']=='ETHUSDT' and r['side']==s['side'] and r['closePosition'] is True
                and r['orderType']=='STOP_MARKET' and not r['actualOrderId'] and not r['triggerTime'],'stop_conflict')
        if k in active:
            require(r['algoStatus']=='NEW' and all(active[k][f]==r[f] for f in ('algoId','side','triggerPrice','closePosition','algoStatus')),'stop_race')
        else:
            require(s['status'] in ('CANCELED','EXPIRED') and r['algoStatus'] in ('CANCELED','EXPIRED')
                    and r['createTime']<=r['updateTime']<=a['end'],'stop_not_terminal')
            cleanup=c.execute('select started_at_ms,last_error from protection_cleanup where client_algo_id=?',(k,)).fetchall()
            if cleanup:
                require(len(cleanup)==1 and cleanup[0][1] is None and type(cleanup[0][0]) is int
                        and r['createTime']<=cleanup[0][0]<=a['end'],'cleanup_invalid')
            else:
                # Exchange expiry on a fully matched closing leg has no local cancel request.
                legs=events[s['epoch_id']]
                final=max(legs,key=lambda t:(t['time'],int(t['id']))) if legs else None
                require(final and r['algoStatus']=='EXPIRED' and r['createTime']<=final['time']<=r['updateTime']
                        and by_key[final['key']]['role']=='REVERSE'
                        and not any(o['role']=='EXIT' and o['epoch_id']==s['epoch_id'] for o in all_orders)
                        and sum(D(t['qty'])*(1 if t['side']=='BUY' else -1) for t in legs)==0,
                        'cleanup_missing')
    links=defaultdict(list)
    for p in c.execute('select * from pair'):
        if p['epoch_id']>44 or any(p[f] in by_key for f in ('source_client_order_id','reverse_client_order_id')):
            require(p['epoch_id']>44 and p['source_client_order_id'] in by_key and p['reverse_client_order_id'] in by_key,'cross_pair')
            links[p['epoch_id']].append(p)
    require(set(x['epoch_id'] for x in all_orders)==set(e['id'] for e in epochs),'unowned_order')
    require(set(x['epoch_id'] for x in local.values())<=set(e['id'] for e in epochs),'unowned_protection')
    for t in ['grid_move','grid_retired_obligation','grid_stream_restore']:
        if c.execute('select count(*) from '+t).fetchone()[0]!=LENGTHS[t]:
            blocks.append('additional_recovery_review')
    if c.execute("select 1 from schema_meta where key in ('grid_read_hold','grid_quota_wait')").fetchone():
        blocks.append('deferred')
    total=D(0)
    for e in epochs:
        n=e['id']
        orders=[o for o in all_orders if o['epoch_id']==n]
        closed=e['status']=='CLOSED'
        if not closed:blocks.append('active_epoch')
        if events[n]:
            require(any(r['epoch_id']==n for r in local.values()),'missing_stop_evidence')
        for o in orders:
            if o['role']!='EXIT':
                levels=c.execute('select price from grid_price_level where epoch_id=? and level_index=?',(n,o['level_index'])).fetchall()
                require(len(levels)==1 and D(levels[0][0])==D(o['price']),'level_price')
        q,res=reconcile_epoch(orders,links[n],events[n],closed)
        total+=q
        if closed:require(not any(v['epoch_id']==n and k in active for k,v in local.items()),'closed_stop')
        new=[]
        for o in orders:
            k=o['client_order_id']
            reasons=flags.get(k,{}).get('reasons',[])
            if reasons:
                terminal=closed and reasons==['residual'] and o['role']=='REVERSE' and o['status']=='FILLED'
                if closed and not q and not res:
                    if reasons==['pause_origin_unproven'] and o['role']=='REVERSE':
                        source=[x for x in links[n] if x['reverse_client_order_id']==k]
                        terminal=(len(source)==1 and remote[k]['reduceOnly'] is True
                                  and o['status'] in ('CANCELED','EXPIRED') and D(o['executed_qty'])==0
                                  and c.execute("select value from schema_meta where key=?",('grid_paused_pair:'+k,)).fetchone()[0]=='reduce_only')
                    if reasons==['downstream_unproven'] and o['role']=='ENTRY':
                        children=[x['reverse_client_order_id'] for x in links[n] if x['source_client_order_id']==k]
                        exits=[x for x in orders if x['role']=='EXIT' and x['status']=='FILLED']
                        terminal=(bool(children) and len(exits)==1 and all(
                            remote[b]['status'] in ('CANCELED','EXPIRED') and D(remote[b]['executedQty'])==0
                            and remote[b]['updateTime']<=remote[exits[0]['client_order_id']]['time'] for b in children))
                if not terminal:blocks.append('unresolved_source')
                new.append((o['seq'],reasons,({'ENTRY':'aggregate_exit','REVERSE':'matched_closing_leg' if D(o['executed_qty']) else 'cancelled_reduce_only'}[o['role']] if terminal else 'blocked')))
        reports.append(dict(epoch=n,closed=closed,orders=len(orders),fills=len(events[n]),links=len(links[n]),net=q,
                     reserved=res,flags=new,realized=sum(D(t['realizedPnl']) for t in events[n]),
                     commission=sum(D(t['commission']) for t in events[n])))
    require(not any(k not in original and k not in by_key and v['blocked'] for k,v in flags.items()),'unknown_source')
    positions=[D(r['positionAmt']) for r in a['positions']]
    require(sum(positions)==total and all(r['symbol']=='ETHUSDT' and r['positionSide']=='BOTH' for r in a['positions'] if D(r['positionAmt'])),'position')
    if any(positions) or active or open_keys:blocks.append('open_risk')
    if not any(positions):
        require(D(a['upnl'])==0,'unrealized_not_flat')
        last=c.execute('select equity,created_at_ms from equity_checkpoint order by id desc limit 1').fetchone()
        require(D(last[0])==D(a['equity']) and last[1]>=max([a['start']]+[v['time'] for v in a['income']]),'unreconciled_equity')
    return dict(frozen=len(original),rounds=reports,finance=finance,blockers=sorted(set(blocks)))


# Lengths describe the existing frozen prefix only. No entries for later rounds.
LENGTHS=dict(decisions=621,fill=131,grid_epoch=44,grid_move=0,grid_price_level=431,
             grid_retired_obligation=0,grid_stream_restore=499,grid_trailing=42,
             order_intent=1104,pair=187,protection=37,protection_cleanup=21)


def prefix(c):
    import json
    from .store import _validate
    for table,n in LENGTHS.items():
        rows=[tuple(r) for r in c.execute('SELECT rowid,* FROM '+table+' ORDER BY rowid LIMIT ?',(n,))]
        require(digest(rows)==TABLES[table],'changed_prefix_'+table)
    require(digest([tuple(r) for r in c.execute(
        'SELECT type,name,sql FROM sqlite_master ORDER BY type,name')])==TABLES['schema'],'schema')
    prev=c.execute('select rowid,* from decisions where rowid=621').fetchone()
    for row in c.execute('select rowid,* from decisions where rowid>621 order by rowid'):
        seq,key,t,raw,cfg,created=row
        p=json.loads(raw)
        _validate(p)
        require(seq==prev[0]+1 and cfg==prev[4] and prev[2]<t<=created and p['calculated_at_ms']==t
                and raw==json.dumps(p,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False)
                and 'grid-'+hashlib.sha256((raw+cfg).encode()).hexdigest()[:32]==key,'decision')
        prev=row
    require(c.execute('select count(*) from execution_cursor join decisions using(decision_id) where id=1').fetchone()[0]==1,'cursor')
    return prev


def pressure(c):
    import json
    waits=[]
    for key,value in c.execute("select key,value from schema_meta where key like 'grid_quota_recovered:%'"):
        w=json.loads(value)
        if w['started_ms']<_ANCHOR_TIME:continue
        require(key=='grid_quota_recovered:'+str(w['started_ms']) and
                w['started_ms']<=w['last_deferred_ms']<=w['recovered_ms'],'quota_record')
        waits.append(w['recovered_ms']-w['started_ms'])
    return len(waits),max(waits,default=0)


def verify_pair(path,versions,observe,read_version,clock_ms,max_age_ms):
    """An extra read-only guard. Preserve every refusal from the handoff verifier."""
    from .handoff import verify_isolated, _snapshot
    import sqlite3
    from contextlib import closing
    if tuple(versions) not in (('deployed','F9'),('F9','deployed')):
        return ['versions']
    def checked():
        obs,payload=observe()
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as c:
            c.execute('pragma query_only=on')
            c.execute('begin')
            require(obs.checked_ledger==_snapshot(path.resolve())[-1],'ledger_changed')
            require(payload['done']==obs.observed_ms and obs.account==c.execute(
                "select value from schema_meta where key='account_identity'").fetchone()[0],'binding')
            report=audit(c,payload)
            require(not report['blockers'],'increment_blocked')
        from dataclasses import replace
        return replace(obs,increment=payload)
    try:
        return verify_isolated(path,versions,checked,read_version,clock_ms,max_age_ms)
    except (sqlite3.Error,ValueError,TypeError,ArithmeticError,IndexError,KeyError,OSError):
        return ['increment_unverified']


def incremental_window(c,a,observed_ms):
    """No implicit allowance for new metadata or for a changing flat window."""
    import json
    from .risk_evidence import STATES
    report=audit(c,a)
    require(not report['blockers'] and a['done']==observed_ms,'increment_blocked')
    require(report['rounds'] and not a['open_orders'] and not a['open_stops'],'flat')
    require(digest([tuple(r) for r in c.execute(
            'select rowid,* from equity_checkpoint where id<=70794 order by id')])==
            '98170c5b0d6ac19fe07ab52f8aa6f443b6c77f84ce3fe0928443b7e998ff5ad3','checkpoint_prefix')
    stable={}
    added={}
    for i,k,v in c.execute('select rowid,key,value from schema_meta'):
        if k in ('grid_read_verified','grid_native_confirmed','signal_execution_receipt_v1'):
            continue
        (stable if i<=50190 or k=='grid_read_events' else added)[k]=v
    require(digest(stable)=='43ea8385cb2cda2c481a7a95f09c3dd6d68480b9b7b459228f9eff2fea136d0f','metadata_prefix')
    meta=dict(c.execute('select key,value from schema_meta'))
    proof=json.loads(meta['grid_read_verified'])
    stamp=proof['observed_ms']
    require(proof['identity']==meta['account_identity'] and proof['epoch'] is None and proof['stop'] is None
            and D(proof['position'])==0 and 0<=a['end']-stamp<=60000,'flat_read')
    receipt=json.loads(meta['signal_execution_receipt_v1'])
    account=receipt['account']
    require(D(account['position'])==0 and account['open_orders']==account['open_stops']==0
            and receipt['active_sizing'] is None,'receipt_position')
    decisions=list(c.execute('select * from decisions where rowid>621 order by rowid'))
    latest=decisions[-1]
    require(receipt['decision_id']==latest['decision_id'] and receipt['state']=='FLAT'
            and receipt['signal_state']==json.loads(latest['payload_json'])['state']
            and receipt['risk']=='ALLOW' and receipt['stream_ready'] is True
            and receipt['processed'] is True and receipt['reason'] is None
            and latest['created_at_ms']<=receipt['updated_at_ms']<=stamp,'receipt')
    for row in decisions:
        p=json.loads(row['payload_json'])
        if p['state'] not in STATES:continue
        rec=json.loads(added.pop('grid_risk_evidence:'+row['decision_id']))
        validate_phase(c,a,rec['before'],meta['account_identity'])
        validate_phase(c,a,rec['after'],meta['account_identity'])
        require(rec['decision']['config_hash']==row['config_hash'],'phase_config')
        require(rec['version']==1 and rec['decision']['decision_id']==row['decision_id']
                and all(rec['decision'][k]==p[k] for k in ('state','calculated_at_ms','executable'))
                and row['created_at_ms']<=rec['before']['observed_ms']<=rec['after']['observed_ms']<=stamp,
                'risk_evidence')
    native=json.loads(meta['grid_native_confirmed'])
    require(native['identity']==meta['account_identity'] and native['observed_ms']<=stamp and
            c.execute('select 1 from protection where epoch_id=? and client_algo_id=? and exchange_algo_id=?',
                (native['epoch'],native['stop']['clientAlgoId'],str(native['stop']['algoId']))).fetchone(),'native')
    for key,raw in added.items():
        kind,tag=key.split(':',1)
        if kind=='grid_paused_pair':
            require(raw=='reduce_only' and any(r['clientOrderId']==tag and r['reduceOnly'] is True for r in a['orders']),'paused')
        elif kind in ('grid_epoch_sizing','grid_pause_pairs'):
            require(int(tag)>44 and c.execute("select 1 from grid_epoch where id=? and status='CLOSED'",(tag,)).fetchone(),'epoch_meta')
            if kind=='grid_epoch_sizing':require(isinstance(json.loads(raw),dict),'sizing')
            else:require(raw=='all' or raw in {'signal_pause:'+s for s in STATES},'pause')
        elif kind in ('grid_read_pause','grid_read_recovery','grid_read_notice','grid_quota_recovered'):
            v=json.loads(raw)
            start=tag.split(':')[0]
            require(a['start']<=int(start)<=a['end'],'recovery_time')
            if kind=='grid_read_notice':
                require(int(start)<=v['sent_at_ms']<=a['end'],'notice')
            elif kind=='grid_read_pause':
                done=json.loads(added['grid_read_recovery:'+tag])
                require(v['started_ms']==int(tag)==done['started_ms'] and done['epoch']==v['epoch'],'read_pair')
            else:
                require(v['started_ms']==int(tag)<=v['recovered_ms']<=a['end'],'recovery')
        else:raise ValueError('unknown_metadata')
    for epoch in c.execute('select * from grid_epoch where id>44'):
        columns=list(c.execute('select level_index,price from grid_price_level where epoch_id=? order by level_index',(epoch['id'],)))
        require([r[0] for r in columns]==list(range(len(columns))) and
                [D(r[1]) for r in columns]==list(map(D,json.loads(epoch['levels_json']))),'level_set')
        require(c.execute('select 1 from decisions where rowid>621 and decision_id=? and created_at_ms<=?',
                          (epoch['decision_id'],epoch['created_at_ms'])).fetchone(),'epoch_origin')
    pressure(c)
    for table in ('grid_price_level','grid_trailing','protection_cleanup'):
        join=('left join protection p using(client_algo_id) left join grid_epoch e on e.id=p.epoch_id'
              if table=='protection_cleanup' else 'left join grid_epoch e on e.id=t.epoch_id')
        require(not c.execute('select 1 from '+table+' t '+join+' where t.rowid>(select rowid from '+table+
                ' order by rowid limit 1 offset ?) and (e.id is null or e.id<=44)',(LENGTHS[table]-1,)).fetchone(),'orphan')
    return True


def validate_phase(c,a,x,identity):
    """Reconstruct state at the recorded instant from orders, fills and protection history."""
    t=x['observed_ms']
    require(type(t) is int and 0<t<=a['end'] and x['account_identity']==identity,'phase_identity')
    engine=x['engine']
    require(engine['id']==1 and engine['lock_reason'] is None and
            type(engine['updated_at_ms']) is int and 0<engine['updated_at_ms']<=t,'phase_engine')
    trades=[f for f in a['trades'] if f['time']<=t]
    net=sum((D(f['qty'])*(1 if f['side']=='BUY' else -1) for f in trades),D(0))
    require(D(x['position'])==net and x['fill_count']==LENGTHS['fill']+len(trades),'phase_position')
    count=c.execute("select count(*) from order_intent where role!='STOP' and created_at_ms<=?",(t,)).fetchone()[0]
    require(count==x['ordinary_order_count'],'phase_order_count')
    active=index([o for o in a['orders'] if o['time']<=t and
        (o['status'] in ('NEW','PARTIALLY_FILLED') or t<o['updateTime'])],'clientOrderId')
    stops=index([r for r in a['stops'] if r['createTime']<=t and
        (r['algoStatus']=='NEW' or t<r['updateTime'])],'clientAlgoId')
    orders=index(x['orders'],'client_order_id')
    protections=index(x['protections'],'client_algo_id')
    require(set(active)==set(orders) and set(stops)==set(protections),'phase_live_set')
    if x['epoch'] is None:
        require(x['active_epoch_count']==0 and engine['state']=='FLAT' and
                not net and not orders and not protections,'phase_flat')
        return
    epoch=x['epoch']
    n=epoch['id']
    current=c.execute('select * from grid_epoch where created_at_ms<=? order by id desc limit 1',(t,)).fetchone()
    require(n>44 and current and dict(dict(current),status='ACTIVE')==epoch and
            x['active_epoch_count']==1 and engine['state'] in ('ACTIVE','PAUSED')
            and engine['updated_at_ms']>=epoch['created_at_ms'],'phase_epoch')
    require(bool(net)==bool(protections) and len(protections)<=1,'phase_coverage')
    for k,s in protections.items():
        p=c.execute('select * from protection where epoch_id=? and client_algo_id=?',(n,k)).fetchone()
        require(p and dict(dict(p),status='NEW')==s and s['side']==('SELL' if net>0 else 'BUY')
                and str(stops[k]['algoId'])==s['exchange_algo_id'],'phase_stop')
    for k,o in orders.items():
        p=c.execute("""select o.*,m.value as pause_reduce_only,p.source_client_order_id
           from order_intent o left join schema_meta m on m.key='grid_paused_pair:'||o.client_order_id
           left join pair p on p.reverse_client_order_id=o.client_order_id
           where o.epoch_id=? and o.client_order_id=?""",(n,k)).fetchall()
        require(len(p)==1 and o['created_at_ms']<=t,'phase_source')
        expected=dict(p[0])
        filled=sum((D(f['qty']) for f in trades if str(f['orderId'])==expected['exchange_order_id']),D(0))
        require(0<=filled<D(expected['quantity']) and D(o['executed_qty'])==filled,'phase_quantity')
        expected.update(status='PARTIALLY_FILLED' if filled else 'NEW',executed_qty=o['executed_qty'])
        require(expected==o and str(active[k]['orderId'])==o['exchange_order_id'],'phase_order')
        if engine['state']=='PAUSED':
            require(active[k]['reduceOnly'] is True and o['pause_reduce_only']=='reduce_only'
                    and o['role']=='REVERSE' and o['side']==('SELL' if net>0 else 'BUY'),'phase_pause')
