"""Durable internal scheduling; never interprets a quota wait as venue failure."""
import json
import time
from decimal import Decimal

KEY='grid_quota_wait'
NATIVE_KEY='grid_native_confirmed'
EXPIRED='internal quota wait exceeded recovery window'
UNPROTECTED='quota wait cannot confirm position protection'

class QuotaWait:
    def __init__(self,engine):
        self.engine,self.store=engine,engine.store
        self._first=None

    @property
    def recovery(self):return self.engine.read_recovery

    def active(self):return self.recovery.get(KEY)

    def _journal_owned(self):
        totals={}
        for fill in self.store.all_fills():
            key=fill['client_order_id'];totals[key]=totals.get(key,Decimal(0))+Decimal(fill['quantity'])
        if any(Decimal(o['executed_qty'])!=totals.get(o['client_order_id'],Decimal(0)) for o in self.store.all_orders()):
            return False
        for o in self.store.active_orders():
            if o['status'] in ('NEW','PARTIALLY_FILLED') and o['exchange_order_id']:continue
            if o['status']=='PREPARED' and not o['exchange_order_id'] and self.store.unsubmitted_move_draft(o['client_order_id']):continue
            return False
        for event in self.recovery.events():
            raw=event.get('o') or {};o=self.store.get_order(str(raw.get('c')))
            if not o or o['exchange_order_id'] not in (None,str(raw.get('i'))):return False
        return True

    def covered(self,now_ms):
        if not self._journal_owned():return False
        current=self.active()
        if current and current['epoch']!=self.store.active_epoch_id():return False
        if any(p['status']!='NEW' for p in self.store.active_protections()):return False
        identity=self.store.conn.execute("SELECT value FROM schema_meta WHERE key='account_identity'").fetchone()
        if not identity:return False
        if self.recovery.position():
            for key in (NATIVE_KEY,'grid_read_verified'):
                proof=self.recovery.get(key)
                if proof and (self.active() or 0<=now_ms-proof['observed_ms']<=90000) and self.recovery._covered(proof):
                    return True
            return False
        if self.store.active_epoch_id() is None:
            return not self.store.active_orders() and not self.store.active_protections()
        proof=self.recovery.get('grid_read_verified')
        return bool(proof and proof.get('identity')==identity[0] and Decimal(proof['position'])==0
                    and proof['epoch']==self.store.active_epoch_id()
                    and (self.active() or 0<=now_ms-proof['observed_ms']<=90000))

    def defer(self,error,*,now_ms=None,visible=False):
        now_ms=now_ms if now_ms is not None else int(time.time()*1000)
        state=self.store.engine_state()
        if state['state'] in ('LOCKED','EXITING'):return False
        current=self.active()
        if current and self.expire(now_ms):return False
        if (self.store.active_epoch_id() is not None and not visible) or not self.covered(now_ms):
            self.engine._lock(UNPROTECTED)
            return False
        if not current:
            current=dict(epoch=self.store.active_epoch_id(),started_ms=now_ms,deadline_ms=now_ms+180000)
        current.update(reason=error.kind,last_deferred_ms=now_ms)
        if isinstance(getattr(error,'budget_details',None),dict):
            current['budget_details']=error.budget_details
        self.recovery.put(KEY,current);self._first=None
        return True

    def retire(self,reason):
        current=self.active()
        if not current:return
        self.recovery.put('grid_quota_retired:'+str(current['started_ms']),dict(current,reason=reason,retired_ms=int(time.time()*1000)))
        self.store.conn.execute('DELETE FROM schema_meta WHERE key=?',(KEY,))
        self._first=None

    def expire(self,now_ms):
        current=self.active()
        if current and (now_ms<current['started_ms'] or now_ms>=current['deadline_ms']):
            self.engine._lock(EXPIRED)
            return True
        return False

    def recent_confirmation(self, now_ms):
        current = self.active()
        return bool(current and self._first and 0 <= now_ms-self._first[1] < 5000
                    and now_ms < current['deadline_ms'] and not self.recovery.events()
                    and self._first[0] == (current['started_ms'], self.store.recovery_journal_digest())
                    and self.covered(now_ms))

    def confirm(self,*,now_ms):
        current=self.active();state=self.store.engine_state()
        if not current or state['state'] in ('LOCKED','EXITING') or self.expire(now_ms) or not self.covered(now_ms):return False
        proof=self.recovery.get('grid_read_verified')
        if (not proof or not current['started_ms']<=proof['observed_ms']<=now_ms
                or now_ms-proof['observed_ms']>90000 or self.recovery.events()):return False
        fingerprint=(current['started_ms'],self.store.recovery_journal_digest())
        if self._first is None or self._first[0]!=fingerprint:
            self._first=(fingerprint,now_ms);return False
        if now_ms-self._first[1]<5000:return False
        self.recovery.put('grid_quota_recovered:'+str(current['started_ms']),dict(current,recovered_ms=now_ms))
        self.store.conn.execute('DELETE FROM schema_meta WHERE key=?',(KEY,))
        self._first=None
        return True


def record_native_confirmation(store,epoch,position,response):
    """A confirmed close-all stop is proof of protection, not an account audit."""
    if not position or not isinstance(response,dict):return
    context=store.epoch(epoch);side='SELL' if position>0 else 'BUY'
    identity=store.conn.execute("SELECT value FROM schema_meta WHERE key='account_identity'").fetchone()
    local=store.conn.execute('SELECT * FROM protection WHERE client_algo_id=?',(response.get('clientAlgoId'),)).fetchone()
    try:
        valid=(identity and local and local['status']=='NEW' and local['exchange_algo_id']==str(response['algoId'])
               and local['epoch_id']==epoch and response['symbol']=='ETHUSDT' and response['side']==side
               and response['algoStatus']=='NEW' and response['closePosition'] is True
               and response['workingType']=='MARK_PRICE' and response['positionSide']=='BOTH'
               and response.get('orderType',response.get('type'))=='STOP_MARKET'
               and Decimal(str(response['triggerPrice']))==Decimal(local['trigger_price'])
               ==Decimal(context['stop_loss_low'] if position>0 else context['stop_loss_high']))
    except (KeyError,TypeError,ValueError,ArithmeticError):return
    if valid:
        payload=dict(epoch=epoch,identity=identity[0],position=str(position),stop=response,observed_ms=int(time.time()*1000))
        store.conn.execute('INSERT OR REPLACE INTO schema_meta(key,value) VALUES(?,?)',(NATIVE_KEY,json.dumps(payload,sort_keys=True)))
