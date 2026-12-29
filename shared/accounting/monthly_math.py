"""Approved arithmetic only. No writer or trading dependencies."""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import hashlib
import json


from shared.live_portfolio import MAIN, january_preview

SCALE = 100_000_000
# Calculation approved 2026-12-14. No authority to publish or renew entry.
WEIGHTS = (30, 25, 20)


def approved_rule():
    return dict(account='default', strategies=list(MAIN), rank_weights=list(WEIGHTS),
                rank_metric='net_realized_return', minimum_reserve='0.15',
                redistribute_capped=False, approval_date='2026-12-14',
                independent_risk_check_required=True, automatic_entry_renewal=False)


def require(ok):
    if not ok:
        raise ValueError('invalid or unverified simulation inputs')


def units(value, *, signed=False):
    require(type(value) in (int, str) and len(str(value)) < 40)
    try:
        n = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError('invalid amount') from exc
    require(n.is_finite() and n.as_tuple().exponent >= -8 and abs(n) < 10**12 and (signed or n >= 0))
    return int(n * SCALE)


def money(n):
    return f'{n//SCALE}.{n%SCALE:08d}'


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,allow_nan=False).encode()).hexdigest()


def split(pool, weights):
    total = sum(weights)
    if not total:
        return [0]*len(weights)
    shares, rem = zip(*(divmod(pool*w,total) for w in weights))
    result = list(shares)
    for i in sorted(range(len(weights)), key=lambda i:(-rem[i],i))[:pool-sum(shares)]:
        result[i] += 1
    return result


def monthly(period, data, previous):
    start = date.fromisoformat(period+'-01')
    source = (start-timedelta(days=1)).isoformat()[:7]
    require(data.get('account')=='default' and data.get('source_month')==source
            and data.get('verified') is True and data.get('frozen') is False
            and type(data.get('gaps')) is int and data['gaps']==0)
    old = data.get('closing')
    require(isinstance(old,dict))
    if previous is None:
        require(period=='2027-01' and set(old)=={*MAIN,'hrs'})
        january_preview(source,[dict(strategy_id=k,allocated_amount=v) for k,v in old.items()])
        retired = units(old['hrs'])
    else:
        require(previous['period']==source and old==previous['amounts'])
        retired = 0
    # Gross includes all main-account funds. A supplied net ceiling already
    # includes retired capital. Do not add the old HRS amount or deduct twice.
    gross=units(data.get('gross'))
    pool=min(gross*85//100,units(data.get('distributable')))
    metrics=data.get('metrics')
    require(pool>0 and isinstance(metrics,dict) and set(metrics)==set(MAIN))
    returns,limits={},{}
    for key in MAIN:
        row=metrics[key]
        require(isinstance(row,dict) and row.get('allowed') is True)
        basis=units(row.get('base'))
        require(basis>0)
        net=(units(row.get('realized'),signed=True)+units(row.get('funding'),signed=True)
             -units(row.get('fees')))
        returns[key]=Fraction(net,basis)
        limits[key]=units(row.get('limit'))
    order=sorted(MAIN,key=lambda k:-returns[k])
    shares=dict(zip(order,split(pool,WEIGHTS)))
    amounts={k:min(limits[k],shares[k]) for k in MAIN}
    return dict(period=period,order=order,amounts={k:money(v) for k,v in amounts.items()},
                pool=money(pool),retired_in_pool=money(retired),
                retained=money(pool-sum(amounts.values())),outside_pool=money(gross-pool))


