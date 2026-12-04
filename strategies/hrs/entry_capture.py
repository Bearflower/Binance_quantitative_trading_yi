"""One-use task-local admission from immutable HRS submitting intent facts."""
import asyncio
import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from shared.binance_api import LocalOrderValidationError
from shared.order_submission_authorization import reject_before_transport

VERSION = 'hrs_entry_transport_v2'
_ORDINARY = {'/fapi/v1/order', '/papi/v1/um/order'}
_ALGO = {'/fapi/v1/algoOrder', '/papi/v1/um/algo/order'}
_SETTINGS = {'/fapi/v1/leverage', '/papi/v1/um/leverage', '/fapi/v1/marginType',
             '/papi/v1/um/marginType', '/fapi/v1/positionSide/dual',
             '/papi/v1/um/positionSide/dual', '/fapi/v1/multiAssetsMargin'}
_LISTEN_KEYS = {'/fapi/v1/listenKey', '/papi/v1/listenKey'}
_scope = ContextVar('hrs_entry_capture', default=None)

# Query the actual catalogs, not a producer-authored audit flag. The INSERT
# source guard overwrites created_by with the SECURITY DEFINER capture owner.
CAPTURE_SELECT = """
WITH expected(rel,name,bits,fn) AS (VALUES
 ('trading.entry_risk_reservation','entry_activity_capture_intent',31,'capture_entry_activity_intent'),
 ('trading.entry_activity_source_fact','entry_activity_source_fact_immutable',27,'reject_entry_activity_mutation'),
 ('trading.entry_activity_source_fact','entry_activity_source_fact_no_truncate',34,'reject_entry_activity_mutation'),
 ('trading.entry_activity_source_fact','entry_activity_source_guard',7,'guard_entry_activity_source')),
owner AS (SELECT pg_get_userbyid(p.proowner) AS capture_owner,p.prosecdef
 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
 WHERE n.nspname='trading' AND p.proname='capture_entry_activity_intent' AND p.pronargs=0),
audit AS (SELECT count(t.oid)=4 AND bool_and(t.tgenabled='A' AND NOT t.tgisinternal
 AND t.tgtype=e.bits AND p.proname=e.fn AND n.nspname='trading') AS healthy
 FROM expected e LEFT JOIN pg_trigger t ON t.tgrelid=to_regclass(e.rel) AND t.tgname=e.name
 LEFT JOIN pg_proc p ON p.oid=t.tgfoid LEFT JOIN pg_namespace n ON n.oid=p.pronamespace)
SELECT f.*,o.capture_owner,(a.healthy AND o.prosecdef AND o.capture_owner<>'trading_user') AS capture_healthy
FROM trading.entry_activity_source_fact f CROSS JOIN owner o CROSS JOIN audit a
WHERE f.account_id=$1 AND f.kind IN ('intent','intent_state')
 AND f.payload->>'client_order_id'=$2 ORDER BY f.id DESC LIMIT 1
"""


async def runtime_claim(db, client):
    from .entry_protocol_runtime import runtime_claim as claim
    return await claim(db, client)


async def persist_transport_receipt(db, client, row, claim, source_fact, *, side, order_type):
    from .entry_protocol_runtime import persist_transport_receipt as persist
    return await persist(db, client, row, claim, source_fact, side=side, order_type=order_type)


def runtime_receipt_valid(claim, client):
    from .entry_protocol_runtime import runtime_receipt_valid as valid
    return valid(claim, client)


def _deny(reason):
    raise LocalOrderValidationError('hrs_entry_capture:' + reason)


def _number(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        _deny('invalid_number')
    if not result.is_finite() or result <= 0:
        _deny('invalid_number')
    return result


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            _deny('invalid_json')
    if not isinstance(value, dict):
        _deny('invalid_object')
    return value


def _binding(params):
    if params.get('type') not in ('LIMIT', 'MARKET'):
        _deny('unsupported_entry_type')
    if params.get('side') not in ('BUY', 'SELL') or not params.get('symbol') or not params.get('newClientOrderId'):
        _deny('invalid_identity')
    if params.get('positionSide', 'BOTH') != 'BOTH':
        _deny('entry_position_side')
    return (params['symbol'], params['side'], _number(params.get('quantity')), params['type'],
            _number(params.get('price')) if params['type'] == 'LIMIT' else None,
            params['newClientOrderId'])


@dataclass
class _Receipt:
    client: object
    account: str
    slot: str
    task: object
    binding: tuple
    claim: dict
    proof: dict
    active: bool = True
    used: bool = False


@asynccontextmanager
async def capture_entry(db, client, row, *, side, order_type):
    """Bind one submitting fact only while its existing policy scope is held."""
    params = dict(symbol=row.get('symbol'), side=side, quantity=row.get('quantity'),
                  type=order_type, price=row.get('price'), newClientOrderId=row.get('client_order_id'))
    try:
        account = getattr(client, 'entry_capture_account_id', None)
        slot = getattr(client, 'entry_capture_slot', None)
        if not isinstance(account, str) or not account or not isinstance(slot, str) or not slot.strip():
            _deny('runtime_identity_missing')
        # Copy before awaits so callers cannot modify the admitted intent.
        saved = json.loads(json.dumps(dict(row), default=str))
        binding = _binding(params)
        geometry = _object(saved.get('geometry'))
        if (saved.get('account_id') != account or saved.get('strategy_id') != 'hrs'
                or saved.get('state') != 'submitting' or geometry.get('entry_side') != side
                or geometry.get('entry_protocol_slot') != slot or geometry.get('entry_protocol_version') != VERSION):
            _deny('reservation_identity')
        claim = await runtime_claim(db, client)
        if claim.get('account_id') != account or claim.get('slot_id') != slot:
            _deny('runtime_claim_identity')
        from .entry_protocol_runtime import evidence_database
        source = await evidence_database(db).fetch_one(CAPTURE_SELECT, account, saved['client_order_id'])
        if (not source or source['capture_healthy'] is not True or not source['capture_owner']
                or source['capture_owner'] == 'trading_user' or source['created_by'] != source['capture_owner']
                or source['account_id'] != account or source['kind'] != 'intent_state'):
            _deny('capture_source_unproven')
        payload = _object(source['payload'])
        for key in ('account_id','client_order_id','strategy_id','symbol','revision','state'):
            if payload.get(key) != saved.get(key):
                _deny('captured_identity_changed')
        if (_number(payload.get('quantity')) != binding[2]
                or _number(payload.get('price')) != _number(saved.get('price'))
                or _object(payload.get('geometry')) != geometry):
            _deny('captured_geometry_changed')
        proof = await persist_transport_receipt(db, client, saved, claim, source,
                                                side=side, order_type=order_type)
        if not isinstance(proof, dict) or not proof.get('receipt_id'):
            _deny('transport_receipt_unproven')
        receipt = _Receipt(client, account, slot, asyncio.current_task(), binding, claim, proof)
    except BaseException as exc:
        reject_before_transport('POST', '/fapi/v1/order', params)
        if isinstance(exc, Exception) and not isinstance(exc, LocalOrderValidationError):
            raise LocalOrderValidationError('hrs_entry_capture:persistence_unavailable') from exc
        raise
    token = _scope.set(receipt)
    try:
        yield receipt
    finally:
        receipt.active = False
        _scope.reset(token)


def _flag(params, name):
    value = params.get(name, False)
    if value is True or value == 'true':
        return True
    if value is False or value == 'false':
        return False
    _deny('malformed_' + name)


def _protective(params):
    reducing, closing = _flag(params, 'reduceOnly'), _flag(params, 'closePosition')
    if not reducing and not closing:
        return False
    if (reducing and closing or params.get('side') not in ('BUY','SELL')
            or not params.get('symbol')):
        _deny('invalid_protection')
    kind = params.get('type')
    position = params.get('positionSide', 'BOTH')
    if reducing:
        if position != 'BOTH' or kind not in ('LIMIT','MARKET','STOP','STOP_MARKET','TAKE_PROFIT','TAKE_PROFIT_MARKET','TRAILING_STOP_MARKET'):
            _deny('invalid_reduce_only')
        _number(params.get('quantity'))
    elif (kind not in ('STOP_MARKET','TAKE_PROFIT_MARKET') or 'quantity' in params
          or position not in ('BOTH','LONG','SHORT')
          or (params['side'],position) in (('BUY','LONG'),('SELL','SHORT'))):
        _deny('invalid_close_position')
    return True


def enforce_transport(client, method, endpoint, params):
    """Synchronous and called before the first transport preparation await."""
    try:
        method = method.upper()
        if method in ('GET','HEAD','DELETE'):
            return
        if method == 'POST' and endpoint in _SETTINGS:
            return
        if method in ('POST', 'PUT') and endpoint in _LISTEN_KEYS:
            return
        if method != 'POST' or endpoint not in _ORDINARY | _ALGO:
            _deny('unsupported_write')
        if _protective(params):
            return
        if endpoint not in _ORDINARY:
            _deny('unreserved_algo')
        receipt = _scope.get()
        if (receipt is None or not receipt.active or receipt.used
                or receipt.task is not asyncio.current_task() or receipt.client is not client
                or receipt.account != client.entry_capture_account_id
                or receipt.slot != client.entry_capture_slot):
            _deny('scope_missing_or_invalid')
        if runtime_receipt_valid(receipt.claim, client) is not True:
            _deny('runtime_fenced')
        if _binding(params) != receipt.binding:
            _deny('wire_geometry_changed')
        receipt.used = True
    except BaseException:
        reject_before_transport(method, endpoint, params)
        raise
