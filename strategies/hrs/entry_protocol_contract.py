"""Pure, shared canonical contract for the reviewed HRS entry transport."""
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import re
from pathlib import Path
from uuid import UUID

VERSION = 'hrs_entry_transport_v2'
CERT_VERSION = 'hrs_entry_protocol_v2'
GUARD_FILES = tuple('strategies/hrs/' + name + '.py' for name in (
    'entry_capture', 'api_client', 'executor', 'strategy', 'main', 'decision_capture',
    'entry_protocol_runtime', 'entry_protocol_contract')) + tuple('shared/' + name + '.py' for name in (
    'binance_api', 'order_submission_authorization', 'entry_risk_policy'))


def normalize(value, _key=None):
    if isinstance(value, str) and _key in ('payload', 'runtime_metadata', 'geometry'):
        value = json.loads(value, parse_float=Decimal)
    if _key in ('quantity', 'price', 'limit_price') and value is not None:
        if isinstance(value, bool):
            raise ValueError('boolean numeric field')
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError('nonfinite numeric field')
        return format(number.normalize(), 'f') if number else '0'
    if isinstance(value, datetime) or (isinstance(value, str) and _key and (
            _key.endswith('_at') or _key in ('producer_started_at', 'event_time'))):
        if isinstance(value, str):
            value = re.sub(r'(?<=\d{2}:\d{2}:\d{2}\.)[0-9]{1,6}(?=Z|[+-]|$)',
                           lambda match: match[0].ljust(6, '0'), value)
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if value.tzinfo is None:
            raise ValueError('aware timestamp required')
        return value.astimezone(timezone.utc).isoformat(timespec='microseconds')
    if isinstance(value, dict):
        return {str(k): normalize(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize(v) for v in value]
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError('nonfinite decimal')
        return format(value.normalize(), 'f')
    if isinstance(value, UUID):
        return str(value)
    if value is None or type(value) in (str, int, bool):
        return value
    if isinstance(value, float):
        if not Decimal(str(value)).is_finite():
            raise ValueError('nonfinite float')
        return value
    raise ValueError('unsupported canonical value')


def digest(value):
    return hashlib.sha256(json.dumps(normalize(value), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def profile_digest(payload):
    return digest({k: v for k, v in payload.items() if k != 'profile_hash'})


def profile_fingerprint(root):
    return {name: hashlib.sha256((Path(root) / name).read_bytes()).hexdigest() for name in GUARD_FILES}
