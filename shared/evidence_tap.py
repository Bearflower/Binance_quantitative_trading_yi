"""Opt-in, non-blocking local evidence channel. No network reads or ledger writes."""
from decimal import Decimal
import hashlib
import hmac
import json
import logging
import os
import socket
import time
from functools import lru_cache
from pathlib import Path

MAX=24576
LOG=logging.getLogger(__name__)
_last_error=-100
_drops=0


def encode(v):
    return json.dumps(v,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def digest(v):
    return hashlib.sha256(encode(v)).hexdigest()


def stamp():
    return time.time_ns()//1000000,time.monotonic_ns()//1000000


@lru_cache(maxsize=2)
def secret(path):
    p=Path(path)
    if not p.is_absolute() or p.is_symlink() or not p.is_file() or p.stat().st_mode&0o077:
        raise ValueError('evidence key mode')
    key=p.read_bytes()
    if len(key)!=32:
        raise ValueError('evidence key length')
    return key


def send(lane,identity,kind,body):
    """Drop on pressure, never wait, retry, or change the trading outcome."""
    global _last_error,_drops
    dest=os.getenv('EVIDENCE_SOCKET')
    if not dest or not identity:
        return False
    try:
        key=secret(os.environ['EVIDENCE_'+lane.upper()+'_KEY'])
        row=dict(v=1,lane=lane,identity=identity,kind=kind,body=body,arrival=stamp(),dropped=_drops)
        raw=encode(row)
        if len(raw)+32>MAX or not dest.startswith('/'):
            raise ValueError('invalid packet')
        msg=hmac.digest(key,raw,'sha256')+raw
        with socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as s:
            s.setblocking(False)
            if len(msg)>2048 and s.getsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF)<len(msg):
                s.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,MAX*2)
            s.sendto(msg,dest)
        _drops=0
        return True
    except Exception:
        _drops+=1
        if time.monotonic()-_last_error>60:
            _last_error=time.monotonic()
            LOG.warning('backup evidence unavailable lane=%s dropped=%d',lane,_drops)
        return False


def account(lane,identity,raw,start,origin,probe=None,finish=None):
    if not os.getenv('EVIDENCE_SOCKET') or not identity:
        return
    try:
        finish=finish or stamp()
        if not isinstance(raw,dict) or not isinstance(raw['positions'],list) or len(raw['positions'])>1024:
            raise ValueError()
        if not isinstance(raw['assets'],list) or len(raw['assets'])>256:
            raise ValueError()
        # Preserve only risk fields. Never serialize account aliases, keys or raw response headers.
        snap={k:(format(raw[k],'f') if isinstance(raw[k],Decimal) and raw[k].is_finite() and abs(raw[k].as_tuple().exponent)<60 else raw[k]) for k in ('totalWalletBalance','totalUnrealizedProfit','totalMarginBalance')}
        snap['assets']=[{k:r[k] for k in ('asset','walletBalance','unrealizedProfit')} for r in raw['assets']]
        snap['positions']=[{k:r.get(k) for k in ('symbol','positionAmt','positionSide','unrealizedProfit','entryPrice','markPrice')}
                           for r in raw['positions'] if str(r['positionAmt']).strip('0.')]
        send(lane,identity,'account',dict(start=start,finish=finish,origin=origin,snapshot=snap,probe=probe))
    except Exception:
        send(lane,identity,'invalid',{})


def grid_id(value):
    if isinstance(value,str) and value.startswith('classic:') and value[8:]:
        return hashlib.sha256(value.encode()).hexdigest()


def interval(lane,identity,channel,left,right,rows,symbol=None):
    if not os.getenv('EVIDENCE_SOCKET') or not identity:
        return
    try:
        if len(rows)>256:raise ValueError()
        times=[r['time'] for r in rows]
        facts=[{k:r[k] for k in ('time','incomeType','asset','income','qty','price','commission',
                    'commissionAsset','realizedPnl','status','side','executedQty') if k in r}
               for r in rows]
        if any(type(t)!=int or not left<=t<=right for t in times):
            raise ValueError()
        send(lane,identity,'coverage',dict(channel=channel,left=left,right=right,
             complete=True,count=len(rows),times=times,facts=facts,symbol=symbol))
    except Exception:
        send(lane,identity,'invalid',{})


def trades(report):
    if not os.getenv('EVIDENCE_SOCKET'):
        return
    try:
        if report['account_mode']!='classic' or report['account_id']!='default':
            return
        scope=report['required_symbols']
        if not isinstance(scope,(list,tuple)) or not 0<len(scope)<=256:
            raise ValueError()
        for a in report['attempts']:
            if a['symbol'] and a.get('complete') is True and a.get('error_count')==0:
                send('main',report['uid_sha256'],'coverage',dict(channel='trades',
                     left=a['start_ms'],right=a['end_ms'],complete=True,
                     count=a['row_count'],times=[],symbol=a['symbol'],scope=sorted(scope)))
    except Exception:
        if isinstance(report,dict):send('main',report.get('uid_sha256'),'invalid',{})
        LOG.warning('backup trade coverage unavailable')


def main_point(p):
    if not os.getenv('EVIDENCE_SOCKET'):
        return
    try:
        if p.get('financial_evidence_verified') is not True or p['account_id']!='default':
            return
        send('main',p['baseline']['uid_sha256'],'point',dict(t=p['as_of_ms'],
            policy=p['acceptance_sha256'],base=p['baseline']['equity_usd'],
            equity=p['adjusted_equity_usdt'],peak=p['high_water_adjusted_equity_usdt'],
            adjust=p['cumulative_net_transfer_usdt'],safe=p.get('known_breach') is None
            and p['status'] in ('VERIFIED_WITH_ACCEPTED_HISTORY','BLOCKED_DATA')
            and not (set(p['reasons'])-{'classic_sampling_gap'})))
    except Exception:
        LOG.warning('backup main point unavailable')


def grid_point(store,exchange,limits,evidence,result):
    if not os.getenv('EVIDENCE_SOCKET') or getattr(exchange,'pm',True) is not False:
        return
    try:
        identity=grid_id(store.conn.execute("SELECT value FROM schema_meta WHERE key='account_identity'").fetchone()[0])
        if identity!=getattr(exchange,'_evidence_id',None):
            return
        state=store.engine_state()
        send('grid',identity,'point',dict(t=evidence.observed_at_ms,
          policy=digest([str(limits.max_daily_loss_usdt),str(limits.max_drawdown_usdt),evidence.baseline_day]),
          base=str(evidence.baseline_equity_usdt),adjust='0',equity=str(evidence.equity_usdt),
          peak=str(result.next_peak_equity_usdt),safe=result.status.value=='ALLOW' and
          limits.max_daily_loss_usdt==15 and limits.max_drawdown_usdt==30 and
          state['state'] not in ('LOCKED','EXITING') and evidence.transfer_count==0))
    except Exception:
        LOG.warning('backup grid point unavailable')


def activity(exchange,event):
    if os.getenv('EVIDENCE_SOCKET') and isinstance(event,dict) and event.get('e') in (
            'ACCOUNT_UPDATE','ORDER_TRADE_UPDATE','ACCOUNT_CONFIG_UPDATE'):
        identity=getattr(exchange,'_evidence_id',None)
        try:
            order=event.get('o',{})
            fields={k:order[k] for k in ('s','S','X','l','L','z','n','N','rp') if k in order}
            assets=event.get('a',{}).get('B',[])
            if len(assets)>64:raise ValueError()
            balances=[{k:r[k] for k in ('a','wb','bc') if k in r} for r in assets]
            send('grid',identity,'activity',dict(event=event['e'],time=event.get('E'),order=fields,assets=balances))
        except Exception:
            send('grid',identity,'invalid',{})
