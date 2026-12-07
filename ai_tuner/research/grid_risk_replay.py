"""冻结时点风险比较。成交模型不是交易所重放；仅允许在本机执行CLI。"""
import argparse
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path


def number(value, *, positive=False, nonnegative=False):
    x=D(str(value))
    if not x.is_finite() or (positive and x<=0) or (nonnegative and x<0):
        raise ValueError('invalid finite replay number')
    return x


def replay(case):
    for key in ('event_id','account_identity','epoch_id','config_hash'):
        if not case.get(key):raise ValueError('missing frozen identity: '+key)
    if case.get('version')!=1:raise ValueError('unsupported replay version')
    e=case['evidence']
    if any(e.get(k) is not True for k in ('eligible','trade_complete','mark_complete','funding_complete')):
        raise ValueError('incomplete replay evidence')
    if e.get('liquidity_model')!='frozen_crossing_budget':raise ValueError('liquidity model missing')
    qty=number(case['position']);entry=number(case['entry_price'],positive=True)
    if not qty:raise ValueError('no position to compare')
    sign=1 if qty>0 else -1
    stop=number(case['stop_price'],positive=True)
    fees={k:number(case[k],nonnegative=True) for k in ('maker_fee','taker_fee','slippage')}
    if any(v>=1 for v in fees.values()):raise ValueError('invalid cost rate')
    gap=case['max_gap_ms']
    if not isinstance(gap,int) or isinstance(gap,bool) or not 0<gap<=1000:raise ValueError('invalid sample gap')
    decision_ms=case['decision_ms'];start_ms=case['window_start_ms'];end_ms=case['window_end_ms']
    if any(not isinstance(t,int) or isinstance(t,bool) for t in (decision_ms,start_ms,end_ms)) or decision_ms!=start_ms or end_ms<=start_ms:
        raise ValueError('window must start at frozen decision time')
    ticks=case['ticks']
    if len(ticks)<2:raise ValueError('incomplete window')
    if ticks[0]['ms']!=start_ms or ticks[-1]['ms']!=end_ms:raise ValueError('window endpoints missing')
    for i,t in enumerate(ticks):
        if not isinstance(t['ms'],int) or isinstance(t['ms'],bool):raise ValueError('invalid timestamp')
        if i and not 0<t['ms']-ticks[i-1]['ms']<=gap:raise ValueError('sample coverage gap')
        for k in ('trade','mark'):number(t[k],positive=True)
        number(t['pair_liquidity'],nonnegative=True)
    pairs=[]
    for p in case['pairs']:
        if p['side']!=('SELL' if sign>0 else 'BUY'):raise ValueError('pair opens risk')
        pairs.append(dict(price=number(p['price'],positive=True),remaining=number(p['quantity'],positive=True)))
    # 委托优先级按更容易成交价格固定；所有场景使用同一份输入。
    pairs.sort(key=lambda p:p['price'],reverse=sign<0)
    funding={}
    times={t['ms'] for t in ticks}
    for f in case['funding']:
        if f['ms'] not in times or f['ms'] in funding:raise ValueError('funding sample missing or duplicated')
        funding[f['ms']]=number(f['rate'])
    baseline=(number(ticks[0]['mark'])-entry)*qty
    scenarios={}
    for mode in ('immediate','keep_pairs','stop_only'):
        remaining=abs(qty);realized=D(0);fee=D(0);fund=D(0);peak=baseline;dd=D(0);fills=[]
        orders=[dict(p) for p in pairs]
        def close(amount,price,rate,reason,t):
            nonlocal remaining,realized,fee
            amount=min(amount,remaining)
            if amount<=0:return
            realized+=(price-entry)*amount*sign;fee+=price*amount*rate;remaining-=amount
            fills.append(dict(ms=t['ms'],reason=reason,quantity=str(amount),price=str(price)))
        for i,t in enumerate(ticks):
            trade=number(t['trade']);mark=number(t['mark'])
            # 资金费先按该时点仍持有数量计提；费用发生顺序冻结。
            if t['ms'] in funding:fund-=mark*remaining*sign*funding[t['ms']]
            market=trade*(1-fees['slippage']*sign)
            if mode=='immediate' and i==0:close(remaining,market,fees['taker_fee'],'immediate',t)
            if remaining and (mark<=stop if sign>0 else mark>=stop):
                close(remaining,market,fees['taker_fee'],'mark_stop',t)
            if remaining and mode=='keep_pairs':
                budget=number(t['pair_liquidity'])
                for p in orders:
                    if (trade>p['price'] if sign>0 else trade<p['price']):
                        amount=min(remaining,p['remaining'],budget)
                        close(amount,p['price'],fees['maker_fee'],'paired_reduce',t)
                        p['remaining']-=amount;budget-=amount
            if i==len(ticks)-1:close(remaining,market,fees['taker_fee'],'window_end',t)
            equity=realized-fee+fund+(mark-entry)*remaining*sign
            peak=max(peak,equity);dd=max(dd,peak-equity)
        net=realized-fee+fund
        scenarios[mode]=dict(net_pnl=str(net),decision_delta_pnl=str(net-baseline),fees=str(fee),funding=str(fund),
                             max_drawdown_usdt=str(dd),fills=fills)
    digest=hashlib.sha256(json.dumps(case,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return dict(version=1,status='MODEL_COMPARISON',event_id=case['event_id'],input_sha256=digest,
                decision_ms=decision_ms,window_start_ms=start_ms,window_end_ms=end_ms,scenarios=scenarios,limitations=['frozen crossing liquidity budget is an assumption, not queue reconstruction',
                'remaining positions liquidated at window end; no new entries or margin liquidation simulation',
                'not evidence for automatic live policy promotion'])


def main():
    if Path('/root/trading_system').exists() or Path('/app/strategies').exists():
        raise SystemExit('Research replay must run locally, never in production')
    parser=argparse.ArgumentParser();parser.add_argument('input');parser.add_argument('--output',required=True)
    args=parser.parse_args();case=json.loads(Path(args.input).read_text())
    result=replay(case);Path(args.output).write_text(json.dumps(result,indent=2,ensure_ascii=False)+'\n')

if __name__=='__main__':main()
