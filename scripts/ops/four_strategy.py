"""Emit a standalone local Compose candidate. Never merge with the legacy service list."""
from copy import deepcopy
import argparse
import hashlib
import json
import re
from pathlib import Path

import yaml

from shared.live_portfolio import PROFILE, VARIABLE

RETIRED_SERVICES = ('hrs-strategy', 'hrs-acceptance-reporter', 'ai-tuner-snapshot')
REQUIRED = ('execution-facts-collector', 'income-attribution', 'btc-eth-strategy',
            'btc-eth-aggressive-strategy', 'new-coin-strategy', 'grid-strategy',
            'grid-executor', 'grid-notifier', 'grid-dashboard-exporter',
            'grid-pg-projector', 'ai-tuner', 'ai-tuner-funding-schedule')
EXIT_PROOFS = ('writers_stopped', 'exchange_flat', 'ordinary_orders_clear',
               'conditional_orders_clear', 'no_inflight', 'ownership_complete',
               'account_matches', 'history_restored', 'two_reads_agree')


# Only processes that use the common outbound REST client or a budgeted feed.
EGRESS_SERVICES = (
    'execution-facts-collector', 'income-attribution', 'btc-eth-strategy',
    'btc-eth-aggressive-strategy', 'new-coin-strategy', 'grid-strategy',
    'grid-executor', 'grid-realtime', 'aggtrade-collector', 'ai-tuner',
    'ai-tuner-funding-schedule', 'kline-service', 'mtcps-xau-shadow',
    'mtcps-xau-calibrated-shadow', 'user-data-stream',
)


PRODUCTION_EGRESS_ENV = 'BINANCE_EGRESS_BUDGET_DB=/app/data/egress/egress.db'
PRODUCTION_EGRESS_MOUNT = './data/egress123:/app/data/egress'


def bind_egress(services):
    target = '/run/trading-budget'
    variable = 'BINANCE_EGRESS_BUDGET_DB'
    for name in EGRESS_SERVICES:
        service = services[name]
        env = service['environment']
        mounts = service.setdefault('volumes', [])
        existing = [x for x in env if x.split('=', 1)[0] in (variable, 'AI_GET_BUDGET_DB')]
        if existing:
            # 生产清单已绑定 ./data/egress123；生成独立共享目录候选时迁移该绑定。
            if existing != [PRODUCTION_EGRESS_ENV]:
                raise ValueError('ambiguous shared budget binding: ' + name)
            if mounts.count(PRODUCTION_EGRESS_MOUNT) != 1:
                raise ValueError('ambiguous shared budget binding: ' + name)
            env.remove(PRODUCTION_EGRESS_ENV)
            mounts.remove(PRODUCTION_EGRESS_MOUNT)
        if any(target in str(v) for v in mounts):
            raise ValueError('ambiguous shared budget binding: ' + name)
        env.append(f'{variable}={target}/egress.db')
        mounts.append(dict(type='bind', source='/var/lib/trading-egress', target=target,
                           bind=dict(create_host_path=False)))


def candidate(original, *, shared_egress=False):
    model = deepcopy(original)
    services = model['services']
    if not set((*REQUIRED, *RETIRED_SERVICES)) <= services.keys():
        raise ValueError('unexpected portfolio services')
    for name in RETIRED_SERVICES:
        del services[name]
    for name, service in services.items():
        if set(service.get('depends_on', ())) - services.keys():
            raise ValueError('orphan dependency: '+name)
        if name == 'postgres':
            continue
        env = service.setdefault('environment', [])
        if not isinstance(env, list):
            raise ValueError('unexpected portfolio binding: '+name)
        bound = [item for item in env if item.split('=')[0] == VARIABLE]
        if len(bound) > 1 or (bound and bound[0] != f'{VARIABLE}={PROFILE}'):
            raise ValueError('unexpected portfolio binding: '+name)
        if not bound:
            env.append(f'{VARIABLE}={PROFILE}')
        if name in ('btc-eth-strategy','btc-eth-aggressive-strategy','new-coin-strategy'):
            if any(item.split('=')[0]=='BINANCE_CLASSIC_CUTOVER_MS' for item in env):
                raise ValueError('ambiguous classic cutover binding')
            env.append('BINANCE_CLASSIC_CUTOVER_MS=${BINANCE_CLASSIC_CUTOVER_MS:?required}')
    # Applying the old logging override afterwards would recreate retired names.
    logging_file = Path(__file__).resolve().parents[2]/'docker-compose.logging.yml'
    overrides = yaml.safe_load(logging_file.read_text().replace('logging: !override', 'logging:'))
    for name, options in overrides['services'].items():
        if options != {'logging': {'driver': 'journald'}}:
            raise ValueError('unexpected logging override')
        if name not in RETIRED_SERVICES:
            services[name].update(options)
    # 健康检查每 30 秒执行，不重复加载完整采集进程。
    services['execution-facts-collector']['healthcheck']['test'] = [
        'CMD', 'python', '-ISB', '/app/scripts/execution_facts_health.py']
    # Only the realtime observer. Equal RAM and combined limits disable swap.
    grid = services['grid-realtime']
    grid['mem_limit'] = grid['memswap_limit'] = '320m'
    grid['healthcheck']['test'] = [
        'CMD', 'python', '-IB', '/app/strategies/grid/realtime/runtime_health.py']
    tuner = services['ai-tuner']
    tuner['volumes'].remove('./logs/hrs:/app/consumer_receipts/hrs:ro')
    # Keep the historical code importable even with the shared writable strategy mount.
    tuner['volumes'].append('./strategies/hrs:/app/strategies/hrs:ro')
    if shared_egress:
        bind_egress(services)
    return model


def exit_blockers(db, proofs):
    """An empty DB position table alone cannot prove exchange closure."""
    blockers = [key for key in EXIT_PROOFS if proofs.get(key) is not True]
    for key in ('positions', 'claims', 'reservations', 'entry_permissions'):
        if type(db.get(key)) is not int or db[key] != 0:
            blockers.append(key)
    return blockers


# Run only after validating the account binding, under a read-only DB role.
INVENTORY = """SELECT
 (SELECT count(*) FROM hrs.hrs_positions) AS positions,
 (SELECT count(*) FROM trading.position_claims
   WHERE strategy='hrs' AND claim_state IS DISTINCT FROM 'RELEASED') AS claims,
 (SELECT count(*) FROM trading.entry_risk_reservation
   WHERE account_id=$1 AND strategy_id='hrs' AND state IS DISTINCT FROM 'released') AS reservations,
 (SELECT count(*) FROM trading.strategy_risk_active a
   LEFT JOIN trading.strategy_risk_policy p USING(account_id,strategy_id,revision)
   WHERE a.account_id=$1 AND a.strategy_id='hrs' AND
   (p.mode IS NULL OR ((p.mode<>'monitor_only' OR p.allow_add IS DISTINCT FROM FALSE) AND
    (p.expires_at IS NULL OR p.expires_at>clock_timestamp())))) AS entry_permissions"""


def observed_blockers(db, readings, *, approved_uid, expected_hashes, now_ms):
    """Verify two independently pinned, recent snapshots. Never issue a release token."""
    if (not isinstance(approved_uid, str) or not re.fullmatch('[a-f0-9]{64}', approved_uid)
            or type(now_ms) is not int or not isinstance(readings, list) or len(readings) != 2
            or not isinstance(expected_hashes, list) or len(expected_hashes) != 2):
        return ['unbound_exit_evidence']
    problems = set()
    times = []
    for row, expected in zip(readings, expected_hashes):
        if not isinstance(row, dict):
            return ['invalid_exit_evidence']
        digest = hashlib.sha256(json.dumps(row, sort_keys=True, separators=(',', ':'),
                                           allow_nan=False).encode()).hexdigest()
        stamp = row.get('observed_ms')
        if (digest != expected or row.get('uid_sha256') != approved_uid
                or row.get('account') != 'default' or row.get('strategy') != 'hrs'
                or row.get('source') != 'signed-exchange-and-local-v1'
                or type(stamp) is not int or not 0 <= now_ms-stamp <= 120000):
            return ['invalid_exit_evidence']
        times.append(stamp)
        problems.update(exit_blockers(db, row))
    if times[0] >= times[1]:
        problems.add('duplicate_or_reversed_observations')
    return sorted(problems)


async def audit_exit(connection, account, readings, *, approved_uid, expected_hashes):
    if account != 'default':
        raise ValueError('unexpected main account')
    async with connection.transaction(isolation='repeatable_read', readonly=True):
        await connection.execute("SET LOCAL statement_timeout='4s'")
        row = dict(await connection.fetchrow(INVENTORY, account))
        stamp = await connection.fetchval("SELECT (extract(epoch FROM clock_timestamp())*1000)::bigint")
    blockers = observed_blockers(row, readings, approved_uid=approved_uid,
                                 expected_hashes=expected_hashes, now_ms=stamp)
    return dict(inventory=row, blockers=blockers, authorizes_release=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--shared-egress', action='store_true', help='Require the preflighted, shared Linux budget directory')
    args = parser.parse_args()
    source = Path(__file__).resolve().parents[2]/'docker-compose.yml'
    model = candidate(yaml.safe_load(source.read_text()), shared_egress=args.shared_egress)
    document = yaml.safe_dump(model, allow_unicode=True, sort_keys=False)
    if yaml.safe_load(document) != model:
        raise ValueError('lossy compose serialization')
    with args.output.open('x', encoding='utf-8') as f:
        f.write(document)


if __name__ == '__main__':
    main()
