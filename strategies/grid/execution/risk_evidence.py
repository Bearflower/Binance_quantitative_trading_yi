"""本地账本证据；不调用交易所，不据此改变实盘风控。"""
import functools
import json
import logging
import time
from decimal import Decimal as D

PREFIX = 'grid_risk_evidence:'
STATES = frozenset(('EARLY_WARNING_15M', 'TREND_ACCELERATING',
                    'EXTREME_STRONG_TREND', 'NORMAL_STRONG_TREND', 'TREND_CONFIRMED_1H', 'PRICE_EMERGENCY', 'VOLATILITY_ABNORMAL'))
LIVE = ('PREPARED', 'SENT', 'NEW', 'PARTIALLY_FILLED', 'UNKNOWN')


def snapshot(conn, observed_ms):
    def rows(sql, args=()):
        cur=conn.execute(sql,args)
        names=[c[0] for c in cur.description]
        return [dict(zip(names,row)) for row in cur]
    epochs=rows("SELECT * FROM grid_epoch WHERE status='ACTIVE' ORDER BY id")
    fills=rows('SELECT f.*,o.side,o.epoch_id FROM fill f JOIN order_intent o USING(client_order_id) ORDER BY f.created_at_ms,f.trade_id')
    position=sum((D(f['quantity'])*(1 if f['side']=='BUY' else -1) for f in fills),D(0))
    identity=conn.execute("SELECT value FROM schema_meta WHERE key='account_identity'").fetchone()
    return dict(observed_ms=observed_ms,account_identity=identity[0] if identity else None,
                epoch=epochs[-1] if len(epochs)==1 else None,active_epoch_count=len(epochs),
                engine=rows('SELECT * FROM engine_state WHERE id=1')[0],position=str(position),
                orders=rows("SELECT o.*,m.value AS pause_reduce_only,p.source_client_order_id FROM order_intent o LEFT JOIN schema_meta m ON m.key='grid_paused_pair:'||o.client_order_id LEFT JOIN pair p ON p.reverse_client_order_id=o.client_order_id WHERE o.status IN ('PREPARED','SENT','NEW','PARTIALLY_FILLED','UNKNOWN')"),
                protections=rows("SELECT * FROM protection WHERE status IN ('NEW','PREPARED','SENT','UNKNOWN')"),
                fill_count=len(fills),ordinary_order_count=conn.execute("SELECT COUNT(*) FROM order_intent WHERE role!='STOP'").fetchone()[0])


def capture(store, decision, phase, observed_ms):
    if phase not in ('before','after'):raise ValueError('invalid evidence phase')
    key=PREFIX+decision['decision_id']
    row=store.conn.execute('SELECT value FROM schema_meta WHERE key=?',(key,)).fetchone()
    event=json.loads(row[0]) if row else dict(version=1,decision={k:decision.get(k) for k in
        ('decision_id','state','calculated_at_ms','config_hash','executable')})
    if phase=='before' and phase in event:return
    event[phase]=snapshot(store.conn,observed_ms)
    store.conn.execute('INSERT OR REPLACE INTO schema_meta(key,value) VALUES(?,?)',(key,json.dumps(event,sort_keys=True)))


def record_safely(store,decision,phase):
    if decision.get('state') not in STATES:return
    try:capture(store,decision,phase,int(time.time()*1000))
    except Exception as exc:
        logging.getLogger(__name__).warning('grid research evidence unavailable: phase=%s type=%s',phase,type(exc).__name__)


def observe_decision(method):
    @functools.wraps(method)
    async def wrapper(self,decision,*args,**kwargs):
        if decision.get('state') not in STATES:return await method(self,decision,*args,**kwargs)
        record_safely(self.store,decision,'before')
        try:return await method(self,decision,*args,**kwargs)
        finally:record_safely(self.store,decision,'after')
    return wrapper


def inspect_execution(conn, now_ms, heartbeat, projector):
    s=snapshot(conn,now_ms);failures=[];qty=D(s['position'])
    fresh=lambda t,limit: isinstance(t,int) and 0<=now_ms-t<=limit
    if not fresh(heartbeat.get('updated_at_ms'),30000):failures.append('executor heartbeat stale')
    if not s['account_identity'] or heartbeat.get('account_identity')!=s['account_identity']:failures.append('account identity mismatch')
    if heartbeat.get('state')!=s['engine']['state']:failures.append('executor state changed; resample required')
    if s['engine']['state']=='LOCKED':failures.append('executor locked: '+str(s['engine']['lock_reason']))
    if heartbeat.get('risk_status')!='ALLOW':failures.append('risk not ALLOW')
    if not heartbeat.get('stream_ready') or heartbeat.get('read_deferred') or heartbeat.get('quota_deferred'):failures.append('execution inputs deferred')
    if s['active_epoch_count']>1:failures.append('multiple active epochs')
    if projector.get('status')!='ok' or not fresh(projector.get('updated_at_ms'),120000):failures.append('PG projector unavailable')
    evidence=conn.execute("SELECT value FROM schema_meta WHERE key='grid_read_verified'").fetchone()
    e=json.loads(evidence[0]) if evidence else {};stop=e.get('stop') or {};epoch=s['epoch']
    protection='NOT_REQUIRED' if not qty else 'UNVERIFIED'
    if qty:
        bound=epoch.get('stop_loss_low' if qty>0 else 'stop_loss_high') if epoch else None
        owned=[p for p in s['protections'] if p['client_algo_id']==stop.get('clientAlgoId') and epoch and p['epoch_id']==epoch['id']]
        valid=(fresh(e.get('observed_ms'),90000) and e.get('identity')==s['account_identity'] and epoch
            and e.get('epoch')==epoch['id'] and D(e.get('position','NaN'))==qty
            and len(owned)==1 and owned[0]['status']=='NEW' and str(stop.get('algoId'))==owned[0]['exchange_algo_id']
            and stop.get('algoStatus')=='NEW' and stop.get('closePosition') is True
            and stop.get('positionSide')=='BOTH' and stop.get('workingType')=='MARK_PRICE'
            and stop.get('orderType',stop.get('type'))=='STOP_MARKET'
            and stop.get('side')==owned[0]['side']==('SELL' if qty>0 else 'BUY')
            and bound is not None and D(str(stop.get('triggerPrice','NaN')))==D(bound)==D(owned[0]['trigger_price']))
        if valid:protection='VERIFIED_RECENT'
        else:failures.append('native stop protection unverified')
    reverse_side='SELL' if qty>0 else 'BUY'
    pairs=[o for o in s['orders'] if o['role']=='REVERSE' and o['side']==reverse_side and o['status'] in ('NEW','PARTIALLY_FILLED') and epoch and o['epoch_id']==epoch['id']]
    cover=sum((D(o['quantity'])-D(o['executed_qty']) for o in pairs),D(0))
    pause_mode=conn.execute('SELECT value FROM schema_meta WHERE key=?',('grid_pause_pairs:'+str(epoch['id'] if epoch else ''),)).fetchone()
    exposure_pause=s['engine']['state']=='PAUSED' and pause_mode and pause_mode[0] in ('signal_pause:EARLY_WARNING_15M','signal_pause:TREND_ACCELERATING')
    coverage='NOT_REQUIRED' if not qty else 'JOURNAL_FULL' if cover==abs(qty) else 'JOURNAL_PARTIAL' if cover<abs(qty) else 'JOURNAL_EXCESS'
    if exposure_pause and cover>abs(qty):failures.append('paused paired quantity exceeds net position')
    if exposure_pause and any(o.get('pause_reduce_only')!='reduce_only' or o not in pairs for o in s['orders']):failures.append('paused order is not confirmed reducing in journal')
    events=[json.loads(r[0]) for r in conn.execute('SELECT value FROM schema_meta WHERE key LIKE ?',(PREFIX+'%',))]
    events=[e for e in events if e.get('before',{}).get('observed_ms',0)>=now_ms-7*86400000]
    expected=[r[0] for r in conn.execute('SELECT decision_id,payload_json FROM decisions WHERE calculated_at_ms>=?',(now_ms-7*86400000,)) if json.loads(r[1]).get('state') in STATES]
    captured={e['decision']['decision_id'] for e in events if 'before' in e and 'after' in e}
    missing=[key for key in expected if key not in captured]
    return dict(**s,protection_status=protection,protection_observed_ms=e.get('observed_ms'),
                paired_quantity=str(cover),pair_coverage=coverage,pair_exchange_status='NOT_INDEPENDENTLY_VERIFIED',pairs=pairs,projector=projector,events=events,missing_event_ids=missing,failures=failures,
                evidence_scope='journal and executor verified cache; no new exchange query')
