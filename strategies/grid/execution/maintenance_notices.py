"""Informational planned maintenance; never changes trading or lock state."""
import json
import logging
import time
from decimal import Decimal
from .risk import RiskStatus
from shared.notification_time import beijing_time

LOG=logging.getLogger(__name__)


def _get(store,key):
    row=store.conn.execute('SELECT value FROM schema_meta WHERE key=?',(key,)).fetchone()
    try:
        value=json.loads(row[0]) if row else None
        return value if isinstance(value,dict) else None
    except (ValueError,TypeError):
        return None


def _flat_journal(store):
    return (store.active_epoch_id() is None and not store.active_orders()
            and not store.active_protections()
            and sum((Decimal(f['quantity'])*(1 if f['side']=='BUY' else -1)
                     for f in store.all_fills()),Decimal(0))==0)


async def maintenance_notice(service):
    store=service.store;state=store.engine_state();now=int(time.time()*1000)
    if state['state']=='LOCKED':
        marker=_get(store,'grid_operator_pause')
        reason=state.get('lock_reason') or ''
        if not (isinstance(marker,dict) and reason.startswith('operator:')
                and marker.get('reason')==reason and marker.get('lock_at_ms')==state['updated_at_ms']
                and marker.get('verified_flat') is True and marker.get('automatic_resume') is False
                and _flat_journal(store)):
            return False
        token=str(state['updated_at_ms'])+':pause'
        message=('ℹ️ 【ETHUSDT 实盘网格】部署维护暂停\n'
                 '维护时间（北京时间） '+beijing_time(state['updated_at_ms'])+'\n'
                 '人工维护锁生效，禁止新开仓；恢复须通过账户、订单及风控核验。\n'
                 '推送时间（北京时间） '+beijing_time(now))
    else:
        row=store.conn.execute("SELECT key FROM schema_meta WHERE key LIKE 'grid_operator_recovery:%' ORDER BY rowid DESC LIMIT 1").fetchone()
        audit=(_get(store,row[0]) if row else None) or {}
        recovered=audit.get('recovered_ms')
        risk=getattr(service,'_risk_result',None)
        if not (state['state']=='FLAT' and type(recovered) is int and 0<=now-recovered<=900000
                and state['updated_at_ms']==recovered and audit.get('signed_checks')==2
                and audit.get('risk')=='ALLOW' and audit.get('signal_cutoff_ms')==recovered
                and str(audit.get('prior_state',{}).get('lock_reason','')).startswith('operator:')
                and audit.get('journal_digest')==store.recovery_journal_digest()
                and getattr(getattr(service,'stream',None),'ready',False) is True
                and getattr(risk,'status',None)==RiskStatus.ALLOW and _flat_journal(store)
                and not _get(store,'grid_quota_wait') and not _get(store,'grid_read_hold')
                and not _get(store,'grid_read_events')):
            return False
        token=str(recovered)+':resume'
        message=('✅ 【ETHUSDT 实盘网格】维护结束\n'
                 '核验时间（北京时间） '+beijing_time(recovered)+'\n'
                 '账户、订单和风控核验通过，维护锁已解除；当前空仓，等待新信号。\n'
                 '推送时间（北京时间） '+beijing_time(now))
    key='grid_maintenance_notice:'+token
    if _get(store,key) is not None:return True
    clock=time.monotonic()
    if getattr(service,'_maintenance_attempt',None)==token and clock<getattr(service,'_maintenance_after',0):return True
    service._maintenance_attempt=token;service._maintenance_after=clock+30
    LOG.info('grid maintenance notice: event=%s',token)
    try:
        if await service.alert_sender(message) is True:
            store.conn.execute('INSERT OR REPLACE INTO schema_meta VALUES(?,?)',(key,json.dumps(dict(sent_at_ms=int(time.time()*1000)))))
    except Exception as exc:
        LOG.warning('grid maintenance notice deferred: type=%s',type(exc).__name__)
    return True
