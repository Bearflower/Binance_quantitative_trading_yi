"""Replay missing scheduled observations on a private detector, never publish backfill."""
from copy import copy
from hashlib import sha256
from decimal import Decimal
import json
import math

H = 3600000
STEPS = {'1h': H, '15m': H // 4, '4h': H * 4}
FIELDS = ('_adx_history', '_atr_history', '_atr_abnormal_count', '_atr_peak',
          '_is_vol_alarm_active')


def read_history(store, symbol, version, count):
    rows = []
    for key, payload, config in store.conn.execute(
            'SELECT decision_id, payload_json, config_hash FROM decisions ORDER BY rowid DESC'):
        if key != 'grid-' + sha256((payload + config).encode()).hexdigest()[:32]:
            raise ValueError('decision fingerprint mismatch')
        item = json.loads(payload)
        if item.get('symbol') != symbol:
            continue
        if version != config:
            break
        ma = item.get('market_analysis')
        if not ma or not item.get('history_verified', True):
            continue
        if ma['last_closed_kline_ms'] != item['last_closed_kline_ms']:
            raise ValueError('inconsistent observation')
        if not rows and 'history_checkpoint' in item:
            cp = item['history_checkpoint']
            if not cp or cp[-1]['last_closed_kline_ms'] != ma['last_closed_kline_ms']:
                raise ValueError('invalid checkpoint')
            if not item.get('history_verified') or len(cp) != count:
                raise ValueError('unverified checkpoint')
            if any(Decimal(str(cp[-1][k])) != Decimal(str(ma[k])) for k in ('adx_1h','atr_smooth')):
                raise ValueError('inconsistent checkpoint')
            return cp
        if not item.get('executable') or not ma.get('state') or ma['state'] != item['state']:
            raise ValueError('untrusted legacy seed')
        rows.append(ma)
        if len(rows) == count:
            break
    for newer, older in zip(rows, rows[1:]):
        if Decimal(str(newer['adx_prev_1h'])) != Decimal(str(older['adx_1h'])):
            raise ValueError('legacy ADX history discontinuity')
    return rows[::-1]


def validate(bars, symbol, tf, end):
    step = STEPS[tf]
    for i, row in enumerate(reversed(bars)):
        if (row['close_time'] != end - i*step or
                row.get('symbol') != symbol or row.get('interval') != tf or
                row.get('open_time') != end-i*step-step+1):
            raise ValueError('invalid candle identity')
        o,h,l,c = (float(row[k]) for k in ('open','high','low','close'))
        if not all(math.isfinite(x) and x > 0 for x in (o,h,l,c)) or not l <= min(o,c) <= max(o,c) <= h:
            raise ValueError('invalid OHLC')


async def resume(det, symbol, history, now, current=None):
    size = max(det.adx_history_size, det.atr_history_size)
    if len(history) < size:
        raise ValueError('missing verified seed')
    rows = history[-size:]
    ends = [r['last_closed_kline_ms']['1h'] for r in rows]
    if any(t <= 0 or (t+1)%H for t in ends) or any(b-a not in (0,H) for a,b in zip(ends,ends[1:])):
        raise ValueError('invalid seed chronology')
    shadow = copy(det)
    shadow._adx_history = [Decimal(str(r['adx_1h'])) for r in rows[-det.adx_history_size:]]
    shadow._atr_history = [Decimal(str(r['atr_smooth'])) for r in rows[-det.atr_history_size:]]
    last = rows[-1]
    shadow._atr_abnormal_count = last['atr_abnormal_count']
    shadow._atr_peak = Decimal(str(last['atr_peak']))
    shadow._is_vol_alarm_active = last['is_volatility_alarm_active']
    if (type(shadow._atr_abnormal_count) is not int or shadow._atr_abnormal_count < 0 or
            type(shadow._is_vol_alarm_active) is not bool or
            any(not n.is_finite() or n < 0 for n in shadow._adx_history+shadow._atr_history+[shadow._atr_peak]) or
            any(n > 100 for n in shadow._adx_history) or
            (shadow._is_vol_alarm_active and not shadow._atr_peak)):
        raise ValueError('invalid detector seed')
    if "state" in last:
        # Legacy B stored the output of _update_atr_history, before the
        # state-dependent second check. Complete only that missing operation.
        if "atr_2h_ago" not in last or Decimal(str(last["atr_2h_ago"])) != shadow._atr_history[0]:
            raise ValueError("legacy ATR window not proven")
        values = {k: Decimal(str(last[k])) for k in (
            "adx_1h", "adx_4h", "adx_15m", "ema20_1h", "ema50_1h",
            "ema20_4h", "ema50_4h", "price_change_1h", "price_change_15m")}
        if any(not v.is_finite() for v in values.values()):
            raise ValueError("invalid legacy evidence")
        previous, _ = shadow._determine_state(**values, atr_smooth_1h=shadow._atr_history[-1])
        if previous.name != getattr(last["state"], "name", last["state"]):
            raise ValueError("legacy state not reproducible")
    current = current or await det._get_multi_timeframe_data(symbol)
    target = current['1h'][-1]['close_time']
    if target >= now or (target+1)%H or now-target > 90*60000:
        raise ValueError('untrusted hourly observation')
    if target < ends[-1]:
        raise ValueError('negative step')
    # Retain exactly the window for each historical decision. Fetch older pages
    # only up to the first opening time, never crossing the visible cutoff.
    start = min(target,ends[-1]+H)
    data = {}
    for tf,step in STEPS.items():
        bars = list(current[tf])
        end = bars[-1]['close_time']
        if end >= now or (end+1)%step or now-end > {'15m':1800000,'1h':5400000,'4h':18000000}[tf]:
            raise ValueError('untrusted close')
        if len(bars) != 100:
            raise ValueError('short current window')
        validate(bars,symbol,tf,end)
        first = (start+1)//step*step-1
        needed = 0 if start == target else (end-first)//step
        if needed < 0:
            raise ValueError('missing replay frame')
        while needed:
            n = min(100,needed)
            cutoff = bars[0]['close_time']+1-step
            from shared.kline_service import require_grid_origin
            with require_grid_origin():
                page = await det.kline_service.get_klines(symbol,tf,n,closed_before_ms=cutoff)
            if len(page) != n:
                raise ValueError('short history page')
            validate(page,symbol,tf,cutoff-1)
            bars = page+bars
            needed -= n
        data[tf] = bars
    for t in range(start,target+1,H):
        frame = {}
        for tf,step in STEPS.items():
            stop = len(data[tf])-((data[tf][-1]['close_time']+1)//step-(t+1)//step if t != target else 0)
            frame[tf] = data[tf][stop-100:stop]
        result = await shadow._analyze(symbol,frame)
        point = dict(last_closed_kline_ms=result.last_closed_kline_ms,
                     adx_1h=result.adx_1h, atr_smooth=result.atr_smooth)
        point.update(atr_abnormal_count=shadow._atr_abnormal_count,
                     atr_peak=shadow._atr_peak,
                     is_volatility_alarm_active=shadow._is_vol_alarm_active)
        rows = rows[1:] + [point]
    result.history_checkpoint = rows
    for name in FIELDS:
        setattr(det,name,getattr(shadow,name))
    return result


def qualified_frames(frames, symbol, now):
    accepted = {}
    for tf, step in STEPS.items():
        try:
            bars = frames[tf]
            end = bars[-1]['close_time']
            if (len(bars) != 100 or type(end) is not int or end <= 0 or (end+1)%step
                    or not 0 < now-end <= {'15m':1800000,'1h':5400000,'4h':18000000}[tf]):
                continue
            validate(bars, symbol, tf, end)
            accepted[tf] = bars
        except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
            continue
    return accepted


async def safe_fallback(det, symbol, data):
    """Only verified windows reach indicators. Missing windows cannot authorize entry."""
    from .market_state import MarketAnalysis, MarketState
    if len(data) == 3:
        shadow = copy(det)
        shadow._adx_history = []
        shadow._atr_history = []
        result = await shadow._analyze(symbol, data)
        result.exit_inputs = tuple(data)
        return result
    zero = Decimal(0)
    result = MarketAnalysis(MarketState.OSCILLATION, zero, zero, zero, zero,
                            zero, zero, zero, zero)
    result.last_closed_kline_ms = {tf: data[tf][-1]['close_time'] if tf in data else 0
                                   for tf in STEPS}
    for tf, limit in (('1h', det.price_emergency_1h), ('15m', det.price_emergency_15m)):
        if tf not in data:
            continue
        change = det._calculate_price_change(data[tf])
        setattr(result, 'price_change_'+tf, change)
        if change >= limit:
            result.state = MarketState.PRICE_EMERGENCY
            result.current_price = Decimal(str(data[tf][-1]['close']))
            result.confidence = det.confidence_price_emergency
            result.exit_inputs = (tf,)
            return result
    if '1h' in data:
        hourly = det._calculate_indicators(data['1h'], adx_period=det.adx_period)
        result.current_price = hourly['current_price']
        result.adx_1h = hourly['adx']
        if '15m' in data:
            result.adx_15m = det._calculate_indicators(data['15m'])['adx']
        if (result.adx_1h >= det.emergency_adx_threshold and
                (result.price_change_1h < det.price_early_warning_1h or
                 ('15m' in data and result.adx_15m < det.adx_early_warning_15m))):
            result.state = MarketState.TREND_CONFIRMED_1H
            result.confidence = det.confidence_trend_confirmed_1h
            result.exit_inputs = ('1h',) if result.price_change_1h < det.price_early_warning_1h else ('1h','15m')
    return result


async def rebuild_checkpoint(det, symbol, version, frames, *, confirmed_initial_ms):
    """Offline only, starting at an independently confirmed clean detector birth.
    Return material for review. Never install it or emit a historical decision.
    """
    size = max(det.atr_history_size, det.adx_history_size)
    if (not version or not symbol or not frames or frames[0][0] != confirmed_initial_ms
            or det._adx_history or det._atr_history or det._atr_abnormal_count
            or det._atr_peak or det._is_vol_alarm_active):
        raise ValueError('unverified initial state')
    shadow = copy(det)
    shadow._adx_history, shadow._atr_history = [], []
    previous = None
    rows = []
    for at, frame in frames:
        if previous is not None and at//H != previous//H + 1:
            raise ValueError('missing or duplicated observation')
        if len(qualified_frames(frame, symbol, at)) != len(STEPS):
            raise ValueError('bad recovery frame')
        if any(frame[tf][-1]['close_time'] != at//step*step-1 for tf, step in STEPS.items()):
            raise ValueError('incorrect frame cutoff')
        result = await shadow._analyze(symbol, frame)
        rows.append(dict(last_closed_kline_ms=result.last_closed_kline_ms,
                         adx_1h=str(result.adx_1h), atr_smooth=str(result.atr_smooth),
                         atr_abnormal_count=shadow._atr_abnormal_count,
                         atr_peak=str(shadow._atr_peak),
                         is_volatility_alarm_active=shadow._is_vol_alarm_active))
        rows = rows[-size:]
        previous = at
    if len(rows) != size:
        raise ValueError('insufficient observations')
    return dict(symbol=symbol, version=version, start=confirmed_initial_ms, end=previous, rows=rows)
