"""Offline diagnostic for constant linear USDT positions. Never creates formal points.

A single opening fill is an estimate of basis, not proof of historical continuity.
Use only official markPriceKlines day archives and their paired checksum files.
"""
import csv
import hashlib
import io
import json
import sys
import zipfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

MINUTE = 60000


def check(ok):
    if not ok:
        raise ValueError('incomplete or inconsistent gap evidence')


def number(value):
    n = Decimal(str(value))
    check(n.is_finite())
    return n


def archive(path, symbol, day):
    check(path.name == f'{symbol}-1m-{day}.zip' and path.stat().st_size < 5_000_000)
    sha, filename = Path(str(path)+'.CHECKSUM').read_text().split()
    check(filename == path.name and hashlib.sha256(path.read_bytes()).hexdigest() == sha)
    start = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())*1000
    with zipfile.ZipFile(path) as z:
        info, = z.infolist()
        check(info.filename == path.stem+'.csv' and info.file_size < 10_000_000)
        rows = list(csv.reader(io.StringIO(z.read(info).decode())))
    if rows and rows[0][0]=='open_time':
        rows.pop(0)
    check(len(rows)==1440)
    result = {}
    for i,row in enumerate(rows):
        t = start+i*MINUTE
        check(int(row[0])==t and int(row[6])==t+MINUTE-1)
        op,high,low,close = map(number,row[1:5])
        check(0 < low <= min(op,close) <= max(op,close) <= high)
        result[symbol,t] = low,high
    return result


def holdings(p):
    out = {}
    for symbol,qty,_,pnl in p['positions']:
        check(symbol not in out and number(qty)!=0)
        out[symbol] = number(qty)
    check(out and sum(number(v[3]) for v in p['positions'])==number(p['pnl']))
    return out


def review(row, trades, marks):
    a,b = row['a'], row['b']
    left,right = row['samples']
    check(0 < b-a <= 86400000 and (left['time'],right['time'])==(a,b))
    check(row['fills']==row['income']==0 and left['balance']==right['balance'])
    positions = holdings(left)
    check(positions==holdings(right))
    balance = number(left['balance'])
    basis = {}
    for s,q in positions.items():
        history = [f for f in trades if f[0]==s and f[5]<=b]
        check(history and max(f[5] for f in history)<=a)
        stamp = max(f[5] for f in history)
        check(sum(f[5]==stamp for f in history)==1)
        _,side,qty,price,realized,_ = max(history,key=lambda f:f[5])
        check(side==('BUY' if q>0 else 'SELL') and number(qty)==abs(q)
              and number(realized)==0 and number(price)>0)
        basis[s] = number(price)
    lows,highs,missing = [],[],0
    for t in range(a//MINUTE*MINUTE,b+1,MINUTE):
        low = high = balance
        for s,q in positions.items():
            if (s,t) not in marks:
                missing += 1
                continue
            lo,hi = map(number,marks[s,t])
            check(0 < lo <= hi)
            pnl = [(m-basis[s])*q for m in (lo,hi)]
            for point in (left,right):
                if point['time']//MINUTE*MINUTE == t:
                    observed = next(number(v[3]) for v in point['positions'] if v[0]==s)
                    check(min(pnl) <= observed <= max(pnl))
            low += min(pnl)
            high += max(pnl)
        lows.append(low)
        highs.append(high)
    ends = [balance+number(p['pnl']) for p in (left,right)]
    if not missing:
        check(lows[0]<=ends[0]<=highs[0] and lows[-1]<=ends[1]<=highs[-1])
    return dict(start=a,end=b,official=False,assumption='single_opening_fill',
                start_equity=str(ends[0]),end_equity=str(ends[1]),missing=missing,
                lower=None if missing else str(min(lows)),upper=None if missing else str(max(highs)))


def run(root):
    rows = [json.loads(line) for line in (root/'gapfacts.out').read_text().splitlines()]
    trades = json.loads((root/'fillsreview.out').read_text().splitlines()[0])
    marks = {}
    for symbol in ('ETHUSDT','BNBUSDT'):
        for path in sorted((root/'marks').glob(symbol+'-1m-????-??-??.zip')):
            marks.update(archive(path,symbol,path.stem[-10:]))
    for row in rows:
        print(json.dumps(review(row,trades,marks)))


if __name__=='__main__':
    run(Path(sys.argv[1]))
