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
            # Docker nanoseconds truncate to the same microseconds on every
            # reader, including Python 3.10's stricter ISO timestamp parser.
            value = re.sub(r'(?<=\d{2}:\d{2}:\d{2}\.)[0-9]+(?=Z|[+-]|$)',
                           lambda match: match[0][:6].ljust(6, '0'), value)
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


RUNTIME_AUDIT_SQL = """
WITH expected(rel,name,bits,fn,guard) AS (VALUES
 ('trading.entry_protocol_runtime_admission','entry_protocol_runtime_admission_immutable',27,'reject_entry_activity_mutation',false),
 ('trading.entry_protocol_runtime_admission','entry_protocol_runtime_admission_no_truncate',34,'reject_entry_activity_mutation',false),
 ('trading.entry_protocol_runtime_admission','entry_protocol_admission_guard',7,'guard_entry_protocol_admission',true),
 ('trading.entry_protocol_boot_claim','entry_protocol_boot_claim_immutable',27,'reject_entry_activity_mutation',false),
 ('trading.entry_protocol_boot_claim','entry_protocol_boot_claim_no_truncate',34,'reject_entry_activity_mutation',false),
 ('trading.entry_protocol_boot_claim','entry_protocol_boot_guard',7,'guard_entry_protocol_boot',true),
 ('trading.entry_protocol_runtime_event','entry_protocol_runtime_event_immutable',27,'reject_entry_activity_mutation',false),
 ('trading.entry_protocol_runtime_event','entry_protocol_runtime_event_no_truncate',34,'reject_entry_activity_mutation',false),
 ('trading.entry_protocol_runtime_event','entry_protocol_event_guard',7,'guard_entry_protocol_event',true),
 ('trading.entry_protocol_transport_receipt','entry_protocol_transport_receipt_immutable',27,'reject_entry_activity_mutation',false),
 ('trading.entry_protocol_transport_receipt','entry_protocol_transport_receipt_no_truncate',34,'reject_entry_activity_mutation',false),
 ('trading.entry_protocol_transport_receipt','entry_protocol_transport_guard',7,'guard_entry_protocol_transport',true))
SELECT count(t.oid)=12 AND bool_and(NOT t.tgisinternal AND t.tgenabled='A'
 AND t.tgtype=e.bits AND p.proname=e.fn AND n.nspname='trading' AND NOT p.prosecdef
 AND (NOT e.guard OR pg_get_userbyid(p.proowner)='trading_migration_admin')) AS healthy
FROM expected e LEFT JOIN pg_trigger t ON t.tgrelid=to_regclass(e.rel) AND t.tgname=e.name
LEFT JOIN pg_proc p ON p.oid=t.tgfoid LEFT JOIN pg_namespace n ON n.oid=p.pronamespace
"""
