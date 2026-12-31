"""Private transport for computed references. No delivery or trading receipt."""
from dataclasses import asdict
from decimal import Decimal
import json
from pathlib import Path
from strategies.grid.realtime.rules import ReferenceSnapshot, validate_snapshot
from strategies.grid.realtime.reference_store import make_reference_id, NO_ACTIVE_REFERENCE

FILE = Path('/app/data/local-reference.json')


def publish(bot, x, now):
    from strategies.grid.signal_bot import _datetime_ms
    if getattr(x.market_analysis, 'history_error', None):
        raise ValueError('untrusted history')
    stamp = _datetime_ms(x.timestamp)
    data = dict(session=bot._state.session_id, symbol=x.symbol, calculated=stamp,
                version=bot._history_version(), kind='non_numeric', snapshot=None)
    if x.grid_params is not None:
        gp = x.grid_params
        key = make_reference_id(stamp, gp.lower_boundary, gp.upper_boundary,
                                gp.stop_loss_low, gp.stop_loss_high)
        snap = bot._build_snapshot(x, key, stamp)
        validate_snapshot(snap, 'ETHUSDT')
        data.update(kind='numeric', snapshot=dict(asdict(snap), source='internal_locked'))
    if not 0 <= now-stamp <= 120000:
        raise ValueError('stale computation')
    tmp = FILE.with_suffix('.part')
    tmp.write_text(json.dumps(data, default=str, allow_nan=False))
    tmp.replace(FILE)
    return data['kind']


def decode(data, session, now, version, max_age, silence):
    if (session is None or session['status'] != 'ACTIVE' or session['pending_seq'] is not None
            or data['session'] != session['session_id'] or data['symbol'] != 'ETHUSDT'
            or data['version'] != version or not version
            or not 0 <= now-session['updated_at_ms'] <= silence
            or not 0 <= now-data['calculated'] <= max_age):
        raise ValueError('stale or wrong session')
    item = data['snapshot']
    if data['kind'] == 'non_numeric' and item is None:
        return None, NO_ACTIVE_REFERENCE
    if data['kind'] != 'numeric':
        raise ValueError('invalid kind')
    item = dict(item)
    for k in ('grid_lower','grid_upper','stop_lower','stop_upper','stop_move_up_price',
              'stop_move_down_price','atr','adx_1h','adx_4h'):
        if item.get(k) is not None:
            item[k] = Decimal(item[k])
            if not item[k].is_finite():
                raise ValueError('invalid number')
    s = ReferenceSnapshot(**item)
    validate_snapshot(s, 'ETHUSDT')
    if (s.source != 'internal_locked' or s.message_id is not None or s.config_hash != version
            or s.effective_at_ms != data['calculated'] or s.calculated_at_ms != data['calculated']
            or s.reference_id != make_reference_id(s.calculated_at_ms, s.grid_lower,
                                                  s.grid_upper, s.stop_lower, s.stop_upper)):
        raise ValueError('invalid reference')
    return s, 'VALID'


class InternalReader:
    status = 'MISSING'

    def __init__(self, reader, version):
        self.reader = reader
        self.version = version

    def current_snapshot(self, now):
        cfg = self.reader._cfg
        try:
            result = decode(json.loads(FILE.read_text()), self.reader._latest_session(), now,
                            self.version, cfg['reference']['max_age_seconds']*1000,
                            cfg['reference_sync']['max_silence_seconds']*1000)
        except Exception:
            result = None, 'INVALID'
        self.status = result[1]
        return result

    def historical_snapshot(self):
        return None
