#!/usr/bin/env python3
"""AI 请求预算的双镜像构建和精确实例发布；不迁移、不交易、不发送通知。"""
from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
PLAN_PATH = Path('deployment/ai-tuner-request-budget/plan.json')
AUDIT_FILES = ('scripts/database_permissions.py', 'database/postgres/permissions.json')
INVENTORY_FILE = '/root/inspection/inspection_container_inventory.py'
BUNDLE_FILES = (str(PLAN_PATH), 'scripts/ai_tuner_budget_release.py', *AUDIT_FILES)
PATHS = ('ai_tuner/main.py', 'ai_tuner/engine/request_budget.py')
TARGETS = {
    'ai-tuner': ('ai-tuner', PATHS, 'ghcr.io/bearflower/trading-ai-tuner'),
    'hrs': ('trading_system-hrs', PATHS, 'ghcr.io/bearflower/trading-hrs'),
}


DIAGNOSTIC_PROFILE = False
DIAGNOSTIC_SCOPE = {'ai-tuner': ('ai-tuner',
              ('shared/utils.py', 'ai_tuner/ops/inspection_log_severity.py'),
              'ghcr.io/bearflower/trading-ai-tuner'),
 'ai-tuner-funding-schedule': ('ai-tuner-funding-schedule',
                               ('shared/utils.py',),
                               'ghcr.io/bearflower/trading-ai-tuner'),
 'ai-tuner-snapshot': ('ai-tuner-snapshot', ('shared/utils.py',), 'ghcr.io/bearflower/trading-ai-tuner'),
 'btc_eth': ('trading_system-btc_eth', ('shared/utils.py',), 'ghcr.io/bearflower/trading-btc-eth'),
 'btc_eth_aggressive': ('trading_system-btc_eth_aggressive',
                        ('shared/utils.py',),
                        'ghcr.io/bearflower/trading-btc-eth-aggr'),
 'dashboard-api': ('dashboard-api', ('shared/utils.py',), 'ghcr.io/bearflower/trading-dashboard-api'),
 'execution-facts': ('trading_system-execution-facts',
                     ('shared/utils.py',),
                     'ghcr.io/bearflower/trading-execution-facts'),
 'grid': ('trading_system-grid', ('shared/utils.py',), 'ghcr.io/bearflower/trading-grid'),
 'grid-dashboard-exporter': ('trading_system-grid-dashboard-exporter',
                             ('shared/utils.py',),
                             'ghcr.io/bearflower/trading-grid'),
 'grid-executor': ('trading_system-grid-executor',
                   ('shared/utils.py',),
                   'ghcr.io/bearflower/trading-grid'),
 'grid-notifier': ('trading_system-grid-notifier',
                   ('shared/utils.py',),
                   'ghcr.io/bearflower/trading-grid'),
 'grid-pg-projector': ('trading_system-grid-pg-projector',
                       ('shared/utils.py',),
                       'ghcr.io/bearflower/trading-grid'),
 'grid-realtime': ('trading_system-grid-realtime',
                   ('shared/utils.py',),
                   'ghcr.io/bearflower/trading-grid'),
 'hrs': ('trading_system-hrs',
         ('shared/utils.py',
          'ai_tuner/ops/inspection_log_severity.py',
          'services/market_cap/assets.json'),
         'ghcr.io/bearflower/trading-hrs'),
 'hrs-acceptance': ('trading_system-hrs-acceptance',
                    ('shared/utils.py',),
                    'ghcr.io/bearflower/trading-hrs-acceptance'),
 'market-cap': ('trading_system-market-cap',
                ('shared/utils.py', 'services/market_cap/assets.json'),
                'ghcr.io/bearflower/trading-hrs'),
 'mtcps-xau-calibrated-shadow': ('trading_system-mtcps-xau-calibrated-shadow',
                                 ('shared/utils.py',),
                                 'ghcr.io/bearflower/trading-btc-eth'),
 'mtcps-xau-shadow': ('trading_system-mtcps-xau-shadow',
                      ('shared/utils.py',),
                      'ghcr.io/bearflower/trading-btc-eth'),
 'mtpcs-direction-shadow': ('trading_system-mtpcs-direction-shadow',
                            ('shared/utils.py',),
                            'ghcr.io/bearflower/trading-btc-eth'),
 'new_coin': ('trading_system-new_coin', ('shared/utils.py',), 'ghcr.io/bearflower/trading-new-coin')}


def use_collector_diagnostics_plan():
    global DIAGNOSTIC_PROFILE, TARGETS, PLAN_PATH, BUNDLE_FILES
    DIAGNOSTIC_PROFILE = True
    TARGETS = DIAGNOSTIC_SCOPE
    PLAN_PATH = Path('deployment/collector-diagnostics/plan.json')
    paths = sorted({p for _, files, _ in TARGETS.values() for p in files})
    BUNDLE_FILES = (str(PLAN_PATH), 'scripts/ai_tuner_budget_release.py', *paths, *AUDIT_FILES,
                    'deployment/daily-dec5/activate.py', 'deployment/ai-tuner-risk-alerts/activate.py',
                    'scripts/deploy_full_regression.py', 'scripts/full_regression_build.py')


def use_risk_evidence_plan():
    global TARGETS, PLAN_PATH, BUNDLE_FILES
    use_collector_diagnostics_plan()  # preserve durable HRS boot/rollback guards
    paths = ('ai_tuner/monitor/evidence_jobs.py','ai_tuner/monitor/risk_incidents.py')
    TARGETS = {name:(container,paths,repo) for name,(container,_,repo) in DIAGNOSTIC_SCOPE.items()
               if name in {'ai-tuner','hrs'}}
    PLAN_PATH = Path('deployment/risk-evidence-notices/plan.json')
    BUNDLE_FILES = (str(PLAN_PATH),'scripts/ai_tuner_budget_release.py',*paths,*AUDIT_FILES,
                   'deployment/daily-dec5/activate.py','deployment/ai-tuner-risk-alerts/activate.py',
                   'scripts/deploy_full_regression.py','scripts/full_regression_build.py')


def use_timing_grid_plan():
    global TARGETS, PLAN_PATH, BUNDLE_FILES
    use_risk_evidence_plan()
    paths = ('ai_tuner/engine/request_budget.py','ai_tuner/adapters/grid_adapter.py')
    TARGETS = {name:(container,paths,repo) for name,(container,_,repo) in TARGETS.items()}
    PLAN_PATH = Path('deployment/timing-grid/plan.json')
    BUNDLE_FILES = (str(PLAN_PATH),'scripts/ai_tuner_budget_release.py',*paths,*AUDIT_FILES,
                   'deployment/daily-dec5/activate.py','deployment/ai-tuner-risk-alerts/activate.py',
                   'scripts/deploy_full_regression.py','scripts/full_regression_build.py')


RISK_OBSERVATION_PLAN = Path('deployment/risk-observation-shadow/plan.json')
RISK_OBSERVATION_NEW_FILE = 'ai_tuner/monitor/classic_observation.py'


def use_risk_observation_shadow_plan():
    global TARGETS, PLAN_PATH, BUNDLE_FILES
    use_risk_evidence_plan()  # retain durable HRS generation and rollback guards
    paths = ('ai_tuner/monitor/evidence_jobs.py', 'ai_tuner/monitor/risk_incidents.py',
             'ai_tuner/monitor/classic_account_risk.py', RISK_OBSERVATION_NEW_FILE,
             'ai_tuner/engine/request_budget.py')
    TARGETS = {name: (container, paths, repo) for name, (container, _, repo) in TARGETS.items()}
    PLAN_PATH = RISK_OBSERVATION_PLAN
    BUNDLE_FILES = (str(PLAN_PATH), 'scripts/ai_tuner_budget_release.py', *paths, *AUDIT_FILES,
                   'deployment/daily-dec5/activate.py', 'deployment/ai-tuner-risk-alerts/activate.py',
                   'scripts/deploy_full_regression.py', 'scripts/full_regression_build.py')



RISK_WATERMARK_PLAN = Path('deployment/risk-watermark/plan.json')
RISK_WATERMARK_NEW_FILE = 'scripts/continuous_execution_facts.py'
WATERMARK_OLD_CMD = ['/bin/sh', '-c',
    'rm -f /tmp/execution-facts-last-success; while python -m scripts.collect_execution_facts --days 2; do touch /tmp/execution-facts-last-success; sleep 3600; done; exit 1']
WATERMARK_OLD_HEALTHCHECK = {
    'Test': ['CMD', 'python', '-c', "import os,time,sys; p='/tmp/execution-facts-last-success'; age=time.time()-os.path.getmtime(p) if os.path.isfile(p) else float('inf'); sys.exit(0 if 0 <= age < 5400 else 1)"],
    'Interval': 60000000000, 'Timeout': 5000000000, 'StartPeriod': 180000000000, 'Retries': 2}
WATERMARK_RUNTIME_OVERRIDE = {
    'expected': {'Cmd': WATERMARK_OLD_CMD, 'Healthcheck': WATERMARK_OLD_HEALTHCHECK},
    'replacement': {
        'Cmd': ['python', '-m', 'scripts.continuous_execution_facts'],
        'Healthcheck': {'Test': ['CMD', 'python', '-m', 'scripts.continuous_execution_facts', '--healthcheck'],
                      'Interval': 30000000000, 'Timeout': 10000000000,
                      'StartPeriod': 90000000000, 'Retries': 3}}}


def use_risk_watermark_plan():
    global TARGETS, PLAN_PATH, BUNDLE_FILES
    use_collector_diagnostics_plan()  # preserve durable HRS fresh-boot rollback
    ai = ('ai_tuner/monitor/evidence_jobs.py', 'ai_tuner/monitor/risk_incidents.py')
    collector = ('scripts/collect_execution_facts.py', RISK_WATERMARK_NEW_FILE)
    scopes = {'ai-tuner': ai, 'execution-facts': collector, 'hrs': ai + collector}
    # The reviewed parallel release moved the collector onto the HRS image.
    # Keep base and output in that exact repository for this profile only; tags
    # include target name, so its two-file overlay cannot collide with HRS's four.
    TARGETS = {name: (DIAGNOSTIC_SCOPE[name][0], paths,
                     'ghcr.io/bearflower/trading-hrs' if name == 'execution-facts'
                     else DIAGNOSTIC_SCOPE[name][2]) for name, paths in scopes.items()}
    PLAN_PATH = RISK_WATERMARK_PLAN
    BUNDLE_FILES = (str(PLAN_PATH), 'scripts/ai_tuner_budget_release.py', *ai, *collector, *AUDIT_FILES,
                   'deployment/daily-dec5/activate.py', 'deployment/ai-tuner-risk-alerts/activate.py',
                   'scripts/deploy_full_regression.py', 'scripts/full_regression_build.py',
                   'scripts/flatten_release_image.py')


def validate_runtime_override(row):
    if PLAN_PATH == RISK_WATERMARK_PLAN and row.get('name') == 'execution-facts':
        require(row.get('runtime_override') == WATERMARK_RUNTIME_OVERRIDE,
                'watermark runtime override must match reviewed command and healthcheck')
        return row['runtime_override']
    require('runtime_override' not in row, 'runtime override outside reviewed collector scope')
    return None


def allowed_absent_predecessor(path, expected):
    return (expected is None and ((PLAN_PATH == RISK_OBSERVATION_PLAN and path == RISK_OBSERVATION_NEW_FILE)
            or (PLAN_PATH == RISK_WATERMARK_PLAN and path == RISK_WATERMARK_NEW_FILE)))


def verify_previous_sources(row):
    for path, expected in row['previous_hashes'].items():
        if allowed_absent_predecessor(path, expected):
            # Both predicates are required: a dangling symlink is not absence.
            run('docker', 'exec', row['container'], 'sh', '-c',
                'test ! -e /app/'+path+' && test ! -L /app/'+path)
        else:
            require(valid_sha(expected), 'diagnostic predecessor hashes missing')
            actual = run('docker', 'exec', row['container'], 'sha256sum', '/app/'+path).split()[0]
            require(actual == expected, 'diagnostic source drift')


def use_uid_reconnect_plan():
    global TARGETS, PLAN_PATH, BUNDLE_FILES
    use_collector_diagnostics_plan()
    paths = ('shared/accounting/equity_bridge.py',)
    TARGETS = {name:(container,paths,repo) for name,(container,_,repo) in DIAGNOSTIC_SCOPE.items()
               if container in UID_CONTAINERS}
    PLAN_PATH = Path('deployment/uid-reconnect/plan.json')
    BUNDLE_FILES = (str(PLAN_PATH),'scripts/ai_tuner_budget_release.py',*paths,*AUDIT_FILES,
                   'deployment/daily-dec5/activate.py','deployment/ai-tuner-risk-alerts/activate.py',
                   'scripts/deploy_full_regression.py','scripts/full_regression_build.py')


UID_PROFILE = False
UID_CONTAINERS = {
    'ai-tuner': 'ai-tuner',
    'trading_system-btc_eth': 'btc-eth',
    'trading_system-btc_eth_aggressive': 'btc-eth-aggr',
    'trading_system-new_coin': 'new-coin',
    'trading_system-grid': 'grid',
    'trading_system-grid-executor': 'grid',
    'trading_system-hrs': 'hrs',
    'trading_system-execution-facts': 'hrs',
    'trading_system-mtcps-xau-shadow': 'btc-eth',
    'trading_system-mtcps-xau-calibrated-shadow': 'btc-eth',
}
UID_FILE = 'shared/accounting/equity_bridge.py'
UID_NEEDLE = '        result = await spot._request("GET", "/api/v3/account", {"omitZeroBalances": "true"}, signed=True)'


def use_uid_prewarm_plan():
    global UID_PROFILE, TARGETS, PLAN_PATH, BUNDLE_FILES
    UID_PROFILE = True
    PLAN_PATH = Path('deployment/uid-prewarm/plan.json')
    TARGETS = {name: (name, (UID_FILE,), 'ghcr.io/bearflower/trading-'+repo)
               for name, repo in UID_CONTAINERS.items()}
    BUNDLE_FILES = (str(PLAN_PATH), 'scripts/ai_tuner_budget_release.py', UID_FILE, *AUDIT_FILES)






def direction_record_verified(proof, baseline, now):
    from datetime import datetime, timedelta, timezone
    try:
        at = datetime.fromisoformat(proof['at'])
        before = datetime.fromisoformat(baseline['at'])
        cutoff = (now.astimezone(timezone.utc)-timedelta(minutes=10)).replace(minute=0,second=0,microsecond=0,tzinfo=None)
        if (at.tzinfo is not None or at.minute or at.second or at.microsecond
                or not before < at <= cutoff or proof['profiles'] != baseline['profiles']):
            return False
        state, records = proof['state'], proof['records']
        expected = {(v,k) for v in ('btc_eth','btc_eth_aggressive') for k in ('BNBUSDT','BTCUSDT','ETHUSDT','SOLUSDT','XRPUSDT')}
        return (isinstance(state['positions'],dict) and isinstance(state['filters'],list)
                and len(state['filters']) == 2 and state['overheat_study_start'] == '2026-11-24T01:00:00'
                and isinstance(records,list) and len(records) == 10
                and {(r['variant'],r['symbol']) for r in records} == expected
                and all(isinstance(r['candidate'],dict) and isinstance(r['exits'],dict)
                        and isinstance(r['arms'],list) and type(r['alignment_passed']) is bool
                        and r['candidate']['market_state'] in {'STRONG_TREND','RANGING'}
                        and isinstance(r['candidate']['state_reason'],str) and bool(r['candidate']['state_reason'])
                        and r['candidate']['route'] in {'trend','ranging'} for r in records))
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def direction_ledger_snapshot(path):
    import sqlite3
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), 'direction ledger path unavailable')
    conn = sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    try:
        row = conn.execute('SELECT at,state,records FROM hours ORDER BY at DESC LIMIT 1').fetchone()
        profiles = [r[0] for r in conn.execute('SELECT settings FROM profile ORDER BY settings')]
        require(row is not None and len(profiles) == 1, 'direction ledger baseline incomplete')
        return {'at':row[0],'state':json.loads(row[1]),'records':json.loads(row[2]),'profiles':profiles}
    finally:
        conn.close()


def market_cap_quotes_verified(rows, now):
    import math
    wanted = {'XLMUSDT':'stellar','ZROUSDT':'layerzero'}
    try:
        if set(rows) != set(wanted):
            return False
        for symbol, identity in wanted.items():
            row = rows[symbol]
            value, observed = row['value'], row['as_of']
            if (type(value) not in (int,float) or not math.isfinite(value) or value <= 0
                    or type(observed) not in (int,float) or not 0 <= now-observed <= 3600
                    or row['provider'] != 'coingecko' or row['asset_id'] != identity
                    or row['source'] not in {'coingecko','coingecko_cache','cache_hit'}
                    or row.get('is_proxy') is not False or row.get('missing_reason')):
                return False
        return True
    except (KeyError, TypeError, ValueError):
        return False


def acceptance_report_verified(report, started_at):
    from datetime import datetime
    try:
        generated = datetime.fromisoformat(report['generated_at'].replace('Z','+00:00'))
        started = datetime.fromisoformat(started_at.replace('Z','+00:00'))
        financial = report['financial']
        return (generated.utcoffset() is not None and started.utcoffset() is not None
                and generated >= started and report.get('database_snapshot_coherent') is True
                and financial.get('status') == 'READY' and financial.get('reasons') == []
                and not any(report.get(k) for k in ('source_error_type','source_error_code','source_error_phase'))
                and report.get('performance_accepted') is False)
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def funding_cutover_window(now):
    # A late start at second 120 may run for 90 seconds. Leave time to restart
    # before the next five-minute slot, even with the 60-second stop grace.
    return 210 <= now % 300 <= 225


def verify_funding_cutover():
    now = time.time()
    require(funding_cutover_window(now), 'funding cutover window closed')
    slot = int(now // 300) * 300
    query = ("SELECT EXISTS (SELECT 1 FROM public.ai_tuner_funding_schedule_runs "
             f"WHERE scheduled_at=to_timestamp({slot}) AND status='success')")
    result = run('docker', 'exec', 'trading_system-postgres', 'psql', '-X', '-At',
                 '-U', 'trading_migration_admin', '-d', 'trading_platform',
                 '-v', 'ON_ERROR_STOP=1', '-c', query, timeout=10)
    require(result == 't', 'current funding capture not persisted successfully')
    after = time.time()
    require(funding_cutover_window(after) and int(after // 300) * 300 == slot,
            'funding cutover window expired during verification')
    return slot



def protect_funding_rollback(identifier):
    while True:
        current = inspect(identifier)
        if not current['State']['Running']:
            return
        health = current['State'].get('Health', {}).get('Status')
        if health == 'unhealthy':
            return
        require(health == 'healthy', 'funding rollback health evidence unavailable')
        if funding_cutover_window(time.time()):
            try:
                verify_funding_cutover()
            except (ReleaseError, subprocess.TimeoutExpired):
                latest = inspect(identifier)
                if not latest['State']['Running'] or latest['State'].get('Health', {}).get('Status') == 'unhealthy':
                    return
                raise
            return
        time.sleep(1)


def uid_warm_fragment():
    source = (ROOT/UID_FILE).read_text()
    start = source.index('        # Establish DNS/TCP/TLS before generating')
    end = source.index(UID_NEEDLE, start)
    return source[start:end]


def patch_uid_source(base):
    fragment = uid_warm_fragment()
    require(base.count(UID_NEEDLE) == 1 and fragment not in base, 'UID source is drifted/already patched')
    return base.replace(UID_NEEDLE, fragment + UID_NEEDLE)


def patch_uid_reconnect_source(base):
    """Insert only the reviewed helper/call, retaining each deployed variant."""
    source = (ROOT/'shared/accounting/equity_bridge.py').read_text()
    start = '\ndef _sign_identity_at_transport('
    marker = '\nasync def signed_spot_uid_sha256('
    call = '        _sign_identity_at_transport(spot)\n'
    needle = '        result = await spot._request("GET", "/api/v3/account", {"omitZeroBalances": "true"}, signed=True)'
    require(source.count(start)==1 and source.count(marker)==1 and source.count(call)==1,
            'reviewed identity helper is ambiguous')
    require(start not in base and call not in base and base.count(marker)==1 and base.count(needle)==1
            and 'raise ValueError("账户身份连接预检未返回有效服务器时间")' in base,
            'base identity source differs from reviewed prewarm shape')
    helper = source[source.index(start):source.index(marker)]
    result = base.replace(marker,helper+marker,1).replace(needle,call+needle,1)
    require(result.replace(helper,'',1).replace(call,'',1)==base,'identity patch altered unrelated source')
    return result


class ReleaseError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise ReleaseError(message)


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def valid_sha(value, length=64):
    return isinstance(value, str) and re.fullmatch('[0-9a-f]{' + str(length) + '}', value) is not None


def validate_plan(doc):
    require(doc.get('version') == 1 and isinstance(doc.get('targets'), list), 'invalid release plan')
    require(len(doc['targets']) == len(TARGETS) and {r.get('name') for r in doc['targets']} == set(TARGETS), 'target scope mismatch')
    if PLAN_PATH == RISK_WATERMARK_PLAN:
        require(set(doc) <= {'version', 'targets', 'inventory_sha256'}, 'unknown watermark plan field')
    for row in doc['targets']:
        validate_runtime_override(row)
        if PLAN_PATH == RISK_WATERMARK_PLAN:
            expected_keys = {'name', 'container', 'files', 'repository', 'old_id', 'old_image',
                             'base', 'environment', 'modules', 'previous_hashes'}
            if row['name'] == 'execution-facts':
                expected_keys.add('runtime_override')
            require(set(row) == expected_keys, 'unknown watermark target modification')
        name, paths, repository = TARGETS[row['name']]
        require(row.get('container') == name and row.get('files') == list(paths) and row.get('repository') == repository, 'source scope mismatch')
        require(valid_sha(row.get('old_id')) and re.fullmatch(r'sha256:[a-f0-9]{64}', row.get('old_image', '')), 'invalid predecessor identity')
        require(row.get('base') == repository + '@' + row['old_image'], 'base must match pinned predecessor')
        expected = {}
        require(row.get('environment') == expected, 'environment scope mismatch')
        if PLAN_PATH == Path('deployment/uid-reconnect/plan.json'):
            require(set(row.get('expected_hashes',{})) == set(paths) and all(valid_sha(h) for h in row['expected_hashes'].values()), 'UID reconnect output hash scope mismatch')
            require(set(row.get('expected_md5',{})) == set(paths) and all(valid_sha(h,32) for h in row['expected_md5'].values()), 'UID reconnect output MD5 scope mismatch')
        modules = [path[:-3].replace('/', '.') for path in paths if path.endswith('.py')]
        if row['name'] == 'hrs' and PLAN_PATH in (Path('deployment/risk-evidence-notices/plan.json'), RISK_OBSERVATION_PLAN):
            # This service carries monitor sources, but does not run the AI scheduler.
            # Compile both; import the dependency-free notification module.
            modules = ['ai_tuner.monitor.risk_incidents']
        if row['name'] == 'hrs' and PLAN_PATH == Path('deployment/timing-grid/plan.json'):
            # HRS carries these AI sources but has no AI scheduler/runtime packages.
            # Both files still compile and hash-check; its real HRS startup is verified.
            modules = []
        if row['name'] == 'hrs' and not UID_PROFILE and not DIAGNOSTIC_PROFILE:
            modules = []
        if row['name'] == 'hrs' and PLAN_PATH == RISK_WATERMARK_PLAN:
            # HRS always compiles all four files. Full collector imports are only
            # selected in a reviewed plan after predecessor dependencies pass.
            allowed = [['ai_tuner.monitor.risk_incidents'],
                       ['ai_tuner.monitor.risk_incidents', 'scripts.collect_execution_facts',
                        'scripts.continuous_execution_facts']]
            require(row.get('modules') in allowed, 'import scope mismatch')
        else:
            require(row.get('modules') == modules, 'import scope mismatch')
        if row.get('mount_override'):
            spec = row['mount_override']
            require(DIAGNOSTIC_PROFILE and row['name'] == 'mtpcs-direction-shadow'
                    and set(spec) == {'source','target','tree_sha256'}
                    and spec['target'] == '/app/shared' and valid_sha(spec['tree_sha256'])
                    and re.fullmatch(r'/root/trading_system/\.releases/mtpcs-shadow/[a-f0-9]{40}/shared', spec['source']),
                    'unapproved code mount override')
        if DIAGNOSTIC_PROFILE:
            require(set(row.get('previous_hashes', {})) == set(paths)
                    and all(valid_sha(v) or allowed_absent_predecessor(p, v)
                            for p, v in row['previous_hashes'].items()), 'diagnostic predecessor hashes missing')
        if UID_PROFILE:
            require(valid_sha(row.get('previous_sha256')) and valid_sha(row.get('expected_sha256')), 'UID source pins missing')
    return doc


def read_plan(path):
    return validate_plan(json.loads(Path(path).read_text()))


def run(*args, timeout=180):
    result = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
    require(result.returncode == 0, f'{args[0]} failed with status {result.returncode}; output withheld')
    return result.stdout.strip()


def inspect(name):
    return json.loads(run('docker', 'inspect', name))[0]


def private_write(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)



def tree_entries(root):
    root = Path(root)
    require(root.is_dir() and not root.is_symlink(), 'invalid code mount directory')
    entries = {}
    for path in sorted(root.rglob('*')):
        require(not path.is_symlink(), 'code mount symlink rejected')
        if path.is_file():
            entries[str(path.relative_to(root))] = sha256(path)
        else:
            require(path.is_dir(), 'special code mount entry rejected')
    return entries


def tree_digest(root):
    return digest(tree_entries(root))


def expected_mount_signature(old, body):
    before = old['HostConfig'].get('Binds') or []
    after = body['HostConfig'].get('Binds') or []
    require(len(before) == len(after), 'mount count drift')
    changed = {}
    for prior, current in zip(before, after):
        left, right = prior.split(':'), current.split(':')
        require(left[1:] == right[1:], 'mount target or mode drift')
        if left[0] != right[0]:
            changed[left[1]] = right[0]
    before_mounts = old['HostConfig'].get('Mounts') or []
    after_mounts = body['HostConfig'].get('Mounts') or []
    require(len(before_mounts) == len(after_mounts), 'structured mount count drift')
    for prior, current in zip(before_mounts, after_mounts):
        require({k:v for k,v in prior.items() if k != 'Source'} ==
                {k:v for k,v in current.items() if k != 'Source'}, 'structured mount options drift')
        if prior.get('Source') != current.get('Source'):
            changed[prior['Target']] = current['Source']
    return sorted((m['Type'], changed.get(m['Destination'], m['Source']), m['Destination'], m['RW'])
                  for m in old['Mounts'])


def network_config(row):
    result = {}
    for name, value in row['NetworkSettings']['Networks'].items():
        require(not value.get('IPAMConfig') and not value.get('DriverOpts'), 'custom network addressing requires review')
        result[name] = {'Aliases': value.get('Aliases') or []}
    return result


def fingerprint(row):
    config = copy.deepcopy(row['Config'])
    config.pop('Hostname', None)
    config.pop('MacAddress', None)
    return digest({'config': config, 'host': row['HostConfig'], 'networks': network_config(row)})


def mount_signature(row):
    return sorted((m['Type'], m['Source'], m['Destination'], m['RW']) for m in row['Mounts'])


def clone_body(old, target, image, source, mount_sources=None):
    require(old['Id'] == target['old_id'] and old['Image'] == target['old_image']
            and old['Name'] == '/' + target['container'] and old['State']['Running'], 'predecessor identity drift')
    require(valid_sha(source, 40) and re.fullmatch(r'sha256:[a-f0-9]{64}', image), 'invalid release identity')
    entries = old['Config'].get('Env') or []
    require(all('=' in value for value in entries) and len({v.split('=', 1)[0] for v in entries}) == len(entries), 'ambiguous environment')
    spec = target.get('mount_override')
    approved = set()
    if spec:
        require(DIAGNOSTIC_PROFILE and mount_sources and set(mount_sources) == {spec['source']}, 'code mount not staged')
        matches = [m for m in old['Mounts'] if m['Source'] == spec['source'] and m['Destination'] == spec['target']]
        require(len(matches) == 1 and matches[0]['Type'] == 'bind' and not matches[0]['RW'], 'code mount provenance drift')
        approved.add(spec['target'])
    for changed in target['files'] + ['VERSION']:
        path = PurePosixPath('/app') / changed
        require(not any(path == PurePosixPath(m['Destination']) or PurePosixPath(m['Destination']) in path.parents
                        for m in old['Mounts'] if m['Destination'] not in approved), 'runtime mount hides release source')
        require(not any(path == PurePosixPath(b.split(':')[1]) or PurePosixPath(b.split(':')[1]) in path.parents
                        for b in old['HostConfig'].get('Binds') or [] if b.split(':')[1] not in approved), 'code mount hides release source')
    override = validate_runtime_override(target)
    if override:
        require(all(old['Config'].get(key) == value for key, value in override['expected'].items()),
                'collector predecessor runtime drift')
    body = copy.deepcopy(old['Config'])
    if override:
        body.update(copy.deepcopy(override['replacement']))
    body.pop('Hostname', None)
    body.pop('MacAddress', None)
    env = dict(v.split('=', 1) for v in entries)
    env.update(target['environment'])
    if DIAGNOSTIC_PROFILE and target['name'] in {'hrs','hrs-acceptance','execution-facts','market-cap'}:
        for key in ('HRS_IMAGE_REVISION','HRS_RELEASE_SHA'):
            if key in env:
                env[key] = source
    body['Env'] = [k + '=' + v for k, v in env.items()]
    body['Labels'] = dict(body.get('Labels') or {}, **{'codex.server-inspection.source': source, 'org.opencontainers.image.revision': source})
    host = copy.deepcopy(old['HostConfig'])
    if spec:
        count = 0
        for index, bind in enumerate(host.get('Binds') or []):
            fields = bind.split(':')
            if fields[:2] == [spec['source'], spec['target']]:
                fields[0] = mount_sources[spec['source']]
                host['Binds'][index] = ':'.join(fields)
                count += 1
        for mount in host.get('Mounts') or []:
            if mount.get('Source') == spec['source'] and mount.get('Target') == spec['target']:
                require(mount.get('Type') == 'bind' and mount.get('ReadOnly') is True, 'structured code mount is not readonly')
                mount['Source'] = mount_sources[spec['source']]
                count += 1
        require(count == 1, 'unrecognized code mount representation')
    if host.get('OomKillDisable') is None and 'OomKillDisable' in host:
        host['OomKillDisable'] = False
    host['RestartPolicy'] = {'Name': 'no', 'MaximumRetryCount': 0}
    body.update(Image=image, HostConfig=host, NetworkingConfig={'EndpointsConfig': network_config(old)})
    return body


def verify_protected(protected, getter=inspect):
    for name, expected in protected.items():
        current = getter(name)
        require(current['Id'] == expected['id'] and current['State']['Running']
                and current['State']['StartedAt'] == expected['started'], 'protected container changed: ' + name)


def retirement_registry(registry, previous, targets, containers, evidence, module_path=None):
    """保留既有登记，只追加本次已停止、已有健康接替者的精确身份。"""
    module_path = module_path or Path(INVENTORY_FILE)
    require(sha256(module_path) == read_plan(ROOT / PLAN_PATH)['inventory_sha256'], 'inspection inventory tool drift')
    spec = importlib.util.spec_from_file_location('inspection_inventory', module_path)
    inventory = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inventory)
    candidate = copy.deepcopy(registry)
    require(candidate.get('version') == 1 and isinstance(candidate.get('entries'), list), 'invalid retirement registry')
    for target in targets:
        item = next(c for c in previous if c['Id'] == target['old_id'])
        entry = inventory.lifecycle_entry(item, successor=target['container'], lifecycle='retired',
            reason='本次巡检修复发布已由通过健康及源码核验的新实例接替', evidence=evidence)
        existing = [e for e in candidate['entries'] if e['id'] == item['Id'] or e['name'] == item['Name'].lstrip('/')]
        require(not existing or existing == [entry], 'retirement identity already registered differently')
        if not existing:
            candidate['entries'].append(entry)
    _, retired, issues = inventory.partition(containers, candidate)
    require(not issues and {t['old_id'] for t in targets} <= {c['Id'] for c in retired}, 'retirement successor validation failed')
    return candidate


class Engine(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect('/var/run/docker.sock')


def create(name, body):
    require(re.fullmatch(r'[a-zA-Z0-9_.-]+', name), 'invalid container name')
    connection = Engine('localhost', timeout=60)
    try:
        connection.request('POST', '/v1.44/containers/create?name=' + name, json.dumps(body), {'Content-Type': 'application/json'})
        response = connection.getresponse()
        payload = json.loads(response.read())
        require(response.status == 201, 'Docker create failed: ' + str(response.status))
        return payload['Id']
    finally:
        connection.close()


def prepare(name, output, source, deploy_id):
    target = next(r for r in read_plan(ROOT / PLAN_PATH)['targets'] if r['name'] == name)
    require(valid_sha(source, 40) and re.fullmatch('[0-9A-F]{8}', deploy_id), 'invalid build identity')
    output.mkdir(parents=True, exist_ok=False)
    hashes = {}
    for relative in target['files']:
        destination = output / 'app' / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if UID_PROFILE:
            run('docker', 'pull', target['base'], timeout=600)
            base = run('docker', 'run', '--rm', '--network', 'none', '--read-only',
                       '--entrypoint', 'cat', target['base'], '/app/'+relative) + '\n'
            require(hashlib.sha256(base.encode()).hexdigest() == target['previous_sha256'], 'base UID file drift')
            destination.write_text(patch_uid_source(base))
            require(sha256(destination) == target['expected_sha256'], 'patched UID hash mismatch')
        elif PLAN_PATH == Path('deployment/uid-reconnect/plan.json'):
            run('docker','pull',target['base'],timeout=600)
            base = run('docker','run','--rm','--network','none','--read-only','--entrypoint','cat',target['base'],'/app/'+relative)+'\n'
            require(hashlib.sha256(base.encode()).hexdigest()==target['previous_hashes'][relative], 'base reconnect source drift')
            destination.write_text(patch_uid_reconnect_source(base))
            require(sha256(destination)==target['expected_hashes'][relative], 'reconnect patched output drift')
        else:
            shutil.copyfile(ROOT / relative, destination)
        hashes[relative] = sha256(destination)
    (output / 'app/VERSION').write_text(f'GIT_SHA={source}\nDEPLOY_ID={deploy_id}\nBUILD_RUN_ID={os.environ["GITHUB_RUN_ID"]}\n')
    checks = ''
    if DIAGNOSTIC_PROFILE:
        checks = ''.join(('RUN test ! -e /app/'+path+' && test ! -L /app/'+path+'\n'
                          if allowed_absent_predecessor(path, sha) else 'RUN test "$(sha256sum /app/'+path+' | cut -d\' \' -f1)" = '+sha+'\n')
                         for path, sha in target['previous_hashes'].items())
    (output / 'Dockerfile').write_text(f'FROM {target["base"]}\n'+checks+f'COPY app/ /app/\nLABEL org.opencontainers.image.revision={source}\n')
    private_write(output / 'receipt.json', dict(target, source=source, deploy_id=deploy_id, hashes=hashes))


def code_check(receipt):
    return ("import hashlib,importlib,pathlib,sys; sys.path.insert(0,'/app'); expected=" + repr(receipt['hashes']) + "; "
            "assert all(hashlib.sha256((pathlib.Path('/app')/p).read_bytes()).hexdigest()==h for p,h in expected.items()); "
            "v=pathlib.Path('/app/VERSION').read_text(); assert " + repr('GIT_SHA=' + receipt['source']) + " in v; assert "
            + repr('DEPLOY_ID=' + receipt['deploy_id']) + " in v; "
            "[compile((pathlib.Path('/app')/p).read_text(),p,'exec') for p in expected if p.endswith('.py')]; "
            "[importlib.import_module(m) for m in " + repr(receipt['modules']) + "]; print('source_verified')")


def validate_flatten_scope(row):
    required = PLAN_PATH == RISK_WATERMARK_PLAN and row.get('name') == 'hrs'
    if required:
        require(isinstance(row.get('flatten_proof'), dict), 'watermark HRS flatten proof required')
    else:
        require('flatten_proof' not in row, 'flatten proof outside reviewed scope')
    return required


def validate_flatten_binding(row):
    if not validate_flatten_scope(row):
        return False
    proof = row['flatten_proof']
    require(proof.get('schema_version') == 1 and proof.get('profile') == 'risk-watermark'
            and proof.get('name') == 'hrs', 'flatten proof profile mismatch')
    for key, expected in (('source', row['source']), ('deploy_id', row['deploy_id']),
                          ('source_hashes', row['hashes']), ('base_repo_digest', row['base']),
                          ('base_image_id', row['old_image']), ('flat_repo_digest', row['image'])):
        require(proof.get(key) == expected, 'flatten proof binding mismatch: ' + key)
    parent = proof.get('parent_repo_digest', '')
    require(re.fullmatch(re.escape(row['repository']) + r'@sha256:[a-f0-9]{64}', parent)
            and parent != row['image'], 'flatten parent digest mismatch')
    return True


def verify_flatten_image(row, image, base, helper_root):
    require(validate_flatten_binding(row), 'flatten image outside reviewed scope')
    proof = row['flatten_proof']
    run('docker', 'pull', proof['parent_repo_digest'], timeout=600)
    parent = json.loads(run('docker', 'image', 'inspect', proof['parent_repo_digest']))[0]
    require(parent['RootFS']['Layers'][:len(base['RootFS']['Layers'])] == base['RootFS']['Layers']
            and bool(base['RootFS']['Layers']), 'flatten parent base mismatch')
    require(parent['Config'].get('Labels', {}).get('org.opencontainers.image.revision') == row['source']
            and proof['parent_repo_digest'] in parent.get('RepoDigests', [])
            and row['base'] in base.get('RepoDigests', []) and base['Id'] == row['old_image'],
            'flatten parent provenance mismatch')
    spec = importlib.util.spec_from_file_location('release_flatten_validator',
        Path(helper_root) / 'scripts/flatten_release_image.py')
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    try:
        helper.validate_flatten_proof(proof, row, parent_inspect=parent,
                                     base_inspect=base, flat_inspect=image)
    except (ValueError, KeyError, TypeError, RuntimeError) as exc:
        raise ReleaseError('flatten proof verification failed') from exc


def finish_build(receipt_path, image, flatten_proof=None):
    receipt = json.loads(receipt_path.read_text())
    require(re.fullmatch(re.escape(receipt['repository']) + r'@sha256:[a-f0-9]{64}', image), 'unexpected image repository')
    if flatten_proof is not None:
        receipt['flatten_proof'] = json.loads(Path(flatten_proof).read_text())
    receipt['image'] = image
    flattened = validate_flatten_binding(receipt)
    run('docker', 'pull', image, timeout=600)
    if flattened:
        run('docker', 'pull', receipt['base'], timeout=600)
        final = json.loads(run('docker', 'image', 'inspect', image))[0]
        base = json.loads(run('docker', 'image', 'inspect', receipt['base']))[0]
        verify_flatten_image(receipt, final, base, ROOT)
    run('docker', 'run', '--rm', '--network', 'none', '--read-only', '--tmpfs', '/tmp',
        '--tmpfs', '/app/logs:rw,mode=1777', '--entrypoint', 'python', image, '-B', '-c', code_check(receipt))
    private_write(receipt_path, receipt)


def bundle(receipts, output, source):
    plan = read_plan(ROOT / PLAN_PATH)
    rows = [json.loads(p.read_text()) for p in receipts.rglob('receipt.json')]
    require(len(rows) == len(TARGETS) and {r['name'] for r in rows} == set(TARGETS), 'incomplete build receipts')
    for row in rows:
        target = next(t for t in plan['targets'] if t['name'] == row['name'])
        require(all(row.get(k) == v for k, v in target.items()) and row['source'] == source, 'receipt plan mismatch')
        expected = ({p:target['expected_sha256'] for p in target['files']} if UID_PROFILE
                    else target['expected_hashes'] if PLAN_PATH == Path('deployment/uid-reconnect/plan.json')
                    else {p:sha256(ROOT/p) for p in target['files']})
        require(row['hashes'] == expected, 'receipt source mismatch')
        validate_flatten_binding(row)
        require(re.fullmatch(re.escape(row['repository']) + r'@sha256:[a-f0-9]{64}', row.get('image', '')), 'unverified image receipt')
    require(len({r['deploy_id'] for r in rows}) == 1, 'build version mismatch')
    output.mkdir(parents=True, exist_ok=False)
    hashes = {}
    for relative in BUNDLE_FILES:
        destination = output / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
        hashes[relative] = sha256(destination)
    private_write(output / 'release.json', dict(source=source, deploy_id=rows[0]['deploy_id'], targets=rows, files=hashes))


class Release:
    def __init__(self, bundle_path, source, project=Path('/root/trading_system')):
        self.bundle = bundle_path.resolve()
        self.doc = json.loads((self.bundle / 'release.json').read_text())
        require(valid_sha(source, 40) and self.doc['source'] == source, 'release source mismatch')
        require(set(self.doc['files']) == set(BUNDLE_FILES), 'bundle file scope mismatch')
        require(all(sha256(self.bundle / p) == h for p, h in self.doc['files'].items()), 'bundle checksum mismatch')
        require(sha256(__file__) == self.doc['files']['scripts/ai_tuner_budget_release.py'], 'executor mismatch')
        plan = read_plan(self.bundle / PLAN_PATH)
        self.rows = self.doc['targets']
        if DIAGNOSTIC_PROFILE:
            self.rows = sorted(self.rows, key=lambda r: ({'execution-facts':0,'hrs':1,'mtpcs-direction-shadow':3}.get(r['name'],2), r['name']))
        require(len(self.rows) == len(TARGETS) and {r['name'] for r in self.rows} == set(TARGETS), 'release target mismatch')
        for r in self.rows:
            t = next(t for t in plan['targets'] if t['name'] == r['name'])
            require(all(r.get(k) == v for k, v in t.items()) and r['source'] == source
                    and r['deploy_id'] == self.doc['deploy_id'], 'release target provenance mismatch')
            require(set(r['hashes']) == set(t['files']) and all(valid_sha(h) for h in r['hashes'].values()), 'release hash scope mismatch')
            if PLAN_PATH == Path('deployment/uid-reconnect/plan.json'):
                require(r['hashes']==t['expected_hashes'],'reconnect release output differs from reviewed variant')
            require(re.fullmatch(re.escape(r['repository']) + r'@sha256:[a-f0-9]{64}', r.get('image', '')), 'invalid release image')
            validate_flatten_binding(r)
        require(sha256(INVENTORY_FILE) == plan['inventory_sha256'], 'inspection inventory tool drift')
        self.source, self.project = source, project
        self.state = project / '.releases/server-inspection' / source
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)

    def save(self, name, value):
        private_write(self.state / name, value)

    def audit(self, phase):
        result = subprocess.run([sys.executable, str(self.bundle / AUDIT_FILES[0]), 'audit', '--manifest', str(self.bundle / AUDIT_FILES[1])],
                                capture_output=True, text=True, timeout=300)
        try:
            evidence = json.loads(result.stdout)
        except ValueError:
            raise ReleaseError('permission audit returned no proof') from None
        self.save(phase + '-permissions.json', evidence)
        require(result.returncode == 0 and evidence.get('ok') is True and evidence.get('issues') == []
                and evidence.get('mode') == 'audit' and evidence.get('manifest_sha256') == self.doc['files'][AUDIT_FILES[1]], 'permission audit failed')

    def verify_image(self, row):
        run('docker', 'pull', row['image'], timeout=600)
        image = json.loads(run('docker', 'image', 'inspect', row['image']))[0]
        base = json.loads(run('docker', 'image', 'inspect', row['old_image']))[0]
        require(row['image'] in image.get('RepoDigests', []) and image['Config'].get('Labels', {}).get('org.opencontainers.image.revision') == self.source,
                'image provenance mismatch')
        require(image['Os'] == 'linux' and image['Architecture'] == 'amd64', 'image platform mismatch')
        if validate_flatten_scope(row):
            verify_flatten_image(row, image, base, self.bundle)
        else:
            require(image['RootFS']['Layers'][:len(base['RootFS']['Layers'])] == base['RootFS']['Layers'],
                    'image base mismatch')
        run('docker', 'run', '--rm', '--network', 'none', '--read-only', '--tmpfs', '/tmp',
            '--tmpfs', '/app/logs:rw,mode=1777', '--entrypoint', 'python', row['image'], '-B', '-c', code_check(row))
        self.save(row['name'] + '-image.json', {'image_id': image['Id'], 'created': image['Created'], 'digest': row['image'], 'hashes': row['hashes']})
        return image['Id']

    def verify_clone(self, old, current, body, active=False):
        expected_config = {k: v for k, v in body.items() if k not in ('HostConfig', 'NetworkingConfig')}
        actual = copy.deepcopy(current['Config']); actual.pop('Hostname', None); actual.pop('MacAddress', None)
        require(actual == expected_config, 'candidate configuration drift')
        expected_host = copy.deepcopy(body['HostConfig'])
        if active:
            expected_host['RestartPolicy'] = old['HostConfig']['RestartPolicy']
        actual_host = copy.deepcopy(current['HostConfig'])
        # Docker create reports false, while restart-policy update may return
        # null for the same default. Preserve true and every other host field.
        for host in (expected_host, actual_host):
            if 'OomKillDisable' in host and host['OomKillDisable'] is None:
                host['OomKillDisable'] = False
        require(actual_host == expected_host and mount_signature(current) == expected_mount_signature(old, body), 'candidate host or mount drift')
        require(set(current['NetworkSettings']['Networks']) == set(old['NetworkSettings']['Networks']), 'candidate network drift')
        for name, value in network_config(old).items():
            require(set(value['Aliases']) <= set(network_config(current)[name]['Aliases']), 'candidate network alias drift')

    def register_retirements(self):
        registry_path = self.project / '.ops/container_retirements.json'
        lock_path = self.project / '.ops/container_retirements.lock'
        with lock_path.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            original = json.loads(registry_path.read_text()) if registry_path.exists() else {'version': 1, 'entries': []}
            if not (self.state / 'retirement-registry-before.json').exists():
                self.save('retirement-registry-before.json', original)
            ids = run('docker', 'ps', '-aq').split()
            containers = json.loads(run('docker', 'inspect', *ids))
            previous = [next(c for c in containers if c['Id'] == row['old_id']) for row in self.rows]
            candidate = retirement_registry(original, previous, self.rows, containers, str(self.state / 'activation.json'), Path(INVENTORY_FILE))
            self.save('retirement-registry-proposed.json', candidate)
            private_write(registry_path, candidate)
            self.save('retirement-registry-applied.json', {'sha256': sha256(registry_path), 'added': [r['old_id'] for r in self.rows]})

    def prepare_mount(self, row):
        spec = row.get('mount_override')
        if not spec:
            return None
        original = Path(spec['source'])
        require(tree_digest(original) == spec['tree_sha256'], 'code mount source drift')
        entries = tree_entries(original)
        destination = self.state / 'mounts' / row['name'] / 'shared'
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(original, destination)
        require(tree_digest(original) == tree_digest(destination) == spec['tree_sha256'], 'code mount copy drift')
        expected = dict(entries)
        for relative in row['files']:
            path = PurePosixPath('/app') / relative
            if PurePosixPath(spec['target']) in path.parents:
                suffix = str(path.relative_to(spec['target']))
                require(suffix in entries, 'unregistered code mount addition')
                shutil.copyfile(self.bundle / relative, destination / suffix)
                expected[suffix] = sha256(self.bundle / relative)
        require(tree_entries(destination) == expected, 'unrelated code mount file changed')
        self.save(row['name']+'-mount.json', {'destination': str(destination), 'tree_sha256': digest(expected), 'entries': expected})
        return {spec['source']: str(destination)}

    def verify_mount(self, row, body):
        spec = row.get('mount_override')
        if not spec:
            return
        require(tree_digest(spec['source']) == spec['tree_sha256'], 'code mount changed after stage')
        destination = self.state / 'mounts' / row['name'] / 'shared'
        binds = sum(b.split(':')[:2] == [str(destination), spec['target']]
                    for b in body['HostConfig'].get('Binds') or [])
        mounts = sum(m.get('Source') == str(destination) and m.get('Target') == spec['target']
                     and m.get('Type') == 'bind' and m.get('ReadOnly') is True
                     for m in body['HostConfig'].get('Mounts') or [])
        require(binds + mounts == 1, 'staged code mount path drift')
        expected = tree_entries(spec['source'])
        for relative in row['files']:
            path = PurePosixPath('/app') / relative
            if PurePosixPath(spec['target']) in path.parents:
                expected[str(path.relative_to(spec['target']))] = sha256(self.bundle / relative)
        require(tree_entries(destination) == expected, 'staged code mount drift')

    def stage(self):
        require(not (self.state / 'staged.json').exists(), 'stage already exists; review before retry')
        protected = {}
        targets = {r['container'] for r in self.rows}
        for name in run('docker', 'ps', '--format', '{{.Names}}').splitlines():
            if name not in targets:
                c = inspect(name)
                protected[name] = {'id': c['Id'], 'started': c['State']['StartedAt']}
        self.save('protected.json', protected)
        self.audit('stage')
        prepared = []
        stage_rows = sorted(self.rows, key=lambda r: r['name'] == 'hrs') if DIAGNOSTIC_PROFILE else self.rows
        for row in stage_rows:
            old = inspect(row['container'])
            require(old['Id'] == row['old_id'] and old['Image'] == row['old_image'] and old['State']['Running'], 'predecessor changed')
            if DIAGNOSTIC_PROFILE:
                require(old['State'].get('Health', {}).get('Status') == 'healthy', 'predecessor unhealthy')
                verify_previous_sources(row)
            if UID_PROFILE:
                actual = run('docker', 'exec', row['container'], 'sha256sum', '/app/'+UID_FILE).split()[0]
                require(actual == row['previous_sha256'], 'live UID source drift')
            self.save(row['name'] + '-before.json', old)
            image = self.verify_image(row)
            mounts = self.prepare_mount(row) if DIAGNOSTIC_PROFILE else None
            body = clone_body(old, row, image, self.source, mounts)
            new_id = create(row['container'] + '-inspection-ready-' + self.source[:8], body)
            self.save(row['name'] + '-candidate.json', {'id': new_id, 'old_id': old['Id'], 'image': image, 'status': 'created_unverified'})
            current = inspect(new_id)
            self.verify_clone(old, current, body)
            require(current['State']['Status'] == 'created' and current['Image'] == image, 'candidate state mismatch')
            self.save(row['name'] + '-body.json', body)
            prepared.append({'name': row['name'], 'old_id': old['Id'], 'new_id': new_id,
                             'old_fingerprint': fingerprint(old), 'new_fingerprint': fingerprint(current), 'image': image})
        verify_protected(protected)
        self.save('staged.json', {'source': self.source, 'targets': prepared})
        print(json.dumps({'staged': [r['container'] for r in self.rows], 'source': self.source}))

    def healthy(self, identifier):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            current = inspect(identifier)
            require(current['State']['Running'] and current['RestartCount'] == 0 and not current['State']['OOMKilled'], 'candidate exited or restarted')
            if current['State'].get('Health', {}).get('Status') == 'healthy':
                return current
            require(current['State'].get('Health', {}).get('Status') != 'unhealthy', 'candidate unhealthy')
            time.sleep(2)
        raise ReleaseError('candidate healthcheck timed out')

    def healthy_predecessor(self, baseline):
        """Accept recorded history, but reject any new runtime transition."""
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            current = inspect(baseline['Id'])
            require(current['Id'] == baseline['Id'] and current['Image'] == baseline['Image']
                    and current['State']['Running'] and not current['State']['OOMKilled']
                    and current['RestartCount'] == baseline['RestartCount']
                    and current['State']['StartedAt'] == baseline['State']['StartedAt'],
                    'predecessor exited, restarted or changed identity')
            health = current['State'].get('Health', {}).get('Status')
            if health == 'healthy':
                return current
            require(health != 'unhealthy', 'predecessor unhealthy')
            time.sleep(2)
        raise ReleaseError('predecessor healthcheck timed out')

    def hrs_support(self):
        if not hasattr(self, '_hrs_support'):
            spec = importlib.util.spec_from_file_location('diagnostic_daily_guard', self.bundle/'deployment/daily-dec5/activate.py')
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self._hrs_support = module, module.load_driver()
        return self._hrs_support

    def verify_hrs(self, identifier):
        module, driver = self.hrs_support()
        module.generation(driver, identifier, self.state)

    def direction_path(self, old):
        matches = [m for m in old['Mounts'] if m['Destination'] == '/ledger' and m['Type'] == 'bind']
        require(len(matches) == 1 and matches[0]['Source'] == '/root/trading_system/data/mtpcs-direction-shadow',
                'direction ledger mount drift')
        return Path(matches[0]['Source'])/'entries.sqlite3'

    def verify_direction(self, identifier):
        from datetime import datetime, timezone
        baseline = json.loads((self.state/'direction-baseline.json').read_text())
        deadline = time.monotonic()+900
        while True:
            current = inspect(identifier)
            require(current['State']['Running'] and current['RestartCount'] == 0, 'direction runtime stopped or restarted')
            proof = direction_ledger_snapshot(self.direction_path(current))
            if direction_record_verified(proof,baseline,datetime.now(timezone.utc)):
                self.save('direction-business.json', dict(proof, container_id=identifier,
                          started_at=current['State']['StartedAt'],verified_at=datetime.now(timezone.utc).isoformat()))
                return
            require(time.monotonic() < deadline, 'new direction hour not observed')
            time.sleep(5)

    def verify_market_cap(self, identifier):
        current = inspect(identifier)
        program = """import json,urllib.request
with urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=10) as r:
 assert r.status==200
 health=json.load(r)
request=urllib.request.Request('http://127.0.0.1:8080/collect',data=json.dumps({'symbols':['XLMUSDT','ZROUSDT']}).encode(),headers={'Content-Type':'application/json'})
with urllib.request.urlopen(request,timeout=40) as r:
 assert r.status==200
 quotes=json.load(r)
print(json.dumps({'health':health,'quotes':quotes}))
"""
        result = json.loads(run('docker','exec',identifier,'python','-B','-c',program,timeout=60))
        expected_assets = len(json.loads((self.bundle/'services/market_cap/assets.json').read_text()))
        require(result['health'].get('status') == 'ok' and result['health'].get('assets') == expected_assets,
                'market cap registry not active')
        require(market_cap_quotes_verified(result['quotes'],time.time()), 'verified market cap quotes unavailable')
        self.save('market-cap-business.json', dict(result, container_id=identifier,
                  started_at=current['State']['StartedAt'], verified_at_epoch=time.time()))

    def verify_acceptance(self, identifier):
        started = inspect(identifier)['State']['StartedAt']
        deadline = time.monotonic()+600
        while True:
            report = json.loads(run('docker','exec',identifier,'cat','/app/logs/hrs-acceptance.json'))
            if acceptance_report_verified(report, started):
                self.save('acceptance-business.json', report)
                return
            require(time.monotonic() < deadline, 'fresh coherent acceptance business evidence unavailable')
            time.sleep(3)

    def collector_idle(self, row, identifier):
        module, driver = self.hrs_support()
        module.collector_idle(driver, identifier)
        if PLAN_PATH == RISK_WATERMARK_PLAN:
            # The shell's sleep alone does not exclude a docker-exec monthly
            # reconciliation writer. Reject it before either stage of cutover.
            raw = driver.run('docker', 'top', identifier, '-eo', 'pid,comm,etimes,args')
            rows = [line.split(None, 3) for line in raw.splitlines()[1:]]
            active = any(len(parts) == 4 and parts[0].isdigit() and parts[1].startswith('python')
                         and any(name in parts[3] for name in ('reconcile_income_attribution',
                             'collect_execution_facts', 'continuous_execution_facts')) for parts in rows)
            require(not active, 'collector has an active income writer')

    def rollback(self, row, old, new_id):
        if DIAGNOSTIC_PROFILE and row['name'] == 'hrs':
            module, driver = self.hrs_support()
            wrapped = {'old': old, 'new_id': new_id, 'spec': {
                'name': 'hrs', 'container': row['container'], 'files': row['previous_hashes']}}
            failures = module.rollback(driver, [wrapped], [wrapped], self.state, self.source)
            restored = wrapped.get('rollback_replacement', old['Id'])
            self.save('hrs-rollback.json', {'old_id': old['Id'], 'restored_id': restored,
                                          'candidate_id': new_id, 'failures': failures})
            require(not failures, 'HRS fresh-identity rollback failed')
            return
        new = inspect(new_id)
        if DIAGNOSTIC_PROFILE and row['container'] == 'ai-tuner-funding-schedule':
            protect_funding_rollback(new_id)
        run('docker', 'update', '--restart=no', new_id)
        new = inspect(new_id)
        if new['State']['Running']:
            run('docker', 'stop', '-t', '60', new_id)
        if inspect(new_id)['Name'] == '/' + row['container']:
            run('docker', 'rename', new_id, row['container'] + '-inspection-failed-' + self.source[:8])
        if inspect(old['Id'])['Name'] != '/' + row['container']:
            run('docker', 'rename', old['Id'], row['container'])
        policy = old['HostConfig']['RestartPolicy']
        value = policy['Name'] or 'no'
        if value == 'on-failure' and policy['MaximumRetryCount']:
            value += ':' + str(policy['MaximumRetryCount'])
        baseline = inspect(old['Id'])
        override = validate_runtime_override(row)
        if override:
            require(all(baseline['Config'].get(key) == value
                        for key, value in override['expected'].items()),
                    'collector rollback predecessor runtime drift')
        if baseline['State']['Running']:
            require(baseline['RestartCount'] == old['RestartCount']
                    and baseline['State']['StartedAt'] == old['State']['StartedAt'],
                    'predecessor runtime changed before rollback')
        else:
            run('docker', 'update', '--restart=no', old['Id'])
            run('docker', 'start', old['Id'])
            baseline = inspect(old['Id'])
        restored = self.healthy_predecessor(baseline)
        require(restored['Id'] == row['old_id'] and restored['Image'] == row['old_image'], 'rollback identity mismatch')
        run('docker', 'update', '--restart=' + value, old['Id'])

    def reconcile_rollback(self, staged, failures):
        ids = run('docker', 'ps', '-aq').split()
        containers = json.loads(run('docker', 'inspect', *ids))
        by_id = {c['Id']: c for c in containers}
        for record in staged['targets']:
            current = by_id.get(record['new_id'])
            if current and current['State']['Status'] == 'created':
                zero = r'0001-01-01T00:00:00(?:\.0{1,9})?Z'
                require(not current['State']['Running'] and current['RestartCount'] == 0
                        and current['State'].get('Pid') == 0
                        and all(re.fullmatch(zero, current['State'].get(k, '')) for k in ('StartedAt','FinishedAt'))
                        and current['Config']['Labels'].get('codex.server-inspection.source') == self.source,
                        'unused rollback candidate provenance mismatch')
                self.save('never-started-'+current['Id']+'.json', current)
                run('docker', 'rm', current['Id'])
        if failures:
            return
        ids = run('docker', 'ps', '-aq').split()
        containers = json.loads(run('docker', 'inspect', *ids)); by_id = {c['Id']: c for c in containers}
        retired = []
        for record in staged['targets']:
            for identifier in (record['new_id'], record['old_id']):
                c = by_id.get(identifier)
                if c and not c['State']['Running'] and c['HostConfig']['RestartPolicy']['Name'] == 'no':
                    name = next(r['container'] for r in self.rows if r['name'] == record['name'])
                    retired.append((c, name))
        require(sha256(INVENTORY_FILE) == read_plan(self.bundle/PLAN_PATH)['inventory_sha256'], 'inventory drift during rollback')
        spec = importlib.util.spec_from_file_location('rollback_inventory', INVENTORY_FILE)
        inventory = importlib.util.module_from_spec(spec); spec.loader.exec_module(inventory)
        registry = self.project/'.ops/container_retirements.json'
        with (self.project/'.ops/container_retirements.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
            document = json.loads(registry.read_text())
            for c, successor in retired:
                if not any(e['id'] == c['Id'] for e in document['entries']):
                    document['entries'].append(inventory.lifecycle_entry(
                        c, successor=successor, lifecycle='retired', reason='本次失败发布已由验证的恢复实例接替',
                        evidence=str(self.state/'activation.json')))
            _, _, issues = inventory.partition(containers, document)
            require(not issues, 'rollback retirement inventory invalid')
            private_write(registry, document)
        self.save('rollback-retirements.json', {'retired_ids': [c['Id'] for c, _ in retired]})

    def verify_current(self, state):
        require(state['source'] == self.source and len(state['targets']) == len(TARGETS), 'incomplete active evidence')
        protected = json.loads((self.state / 'protected.json').read_text())
        verify_protected(protected)
        for row in self.rows:
            record = next(v for v in state['targets'] if v['name'] == row['name'])
            require(record.get('phase') == 'healthy', 'candidate not verified')
            current = self.healthy(record['new_id'])
            require(inspect(row['container'])['Id'] == record['new_id'] and current['Image'] == record['image']
                    and current['State']['StartedAt'] == record['started'], 'active identity changed')
            old = json.loads((self.state / (row['name'] + '-before.json')).read_text())
            body = json.loads((self.state / (row['name'] + '-body.json')).read_text())
            self.verify_clone(old, current, body, active=True)
            self.verify_mount(row, body)
            run('docker', 'exec', current['Id'], 'python', '-B', '-c', code_check(row))
            if DIAGNOSTIC_PROFILE and row['name'] == 'hrs':
                self.verify_hrs(current['Id'])
            if DIAGNOSTIC_PROFILE and row['name'] == 'hrs-acceptance':
                self.verify_acceptance(current['Id'])
            if DIAGNOSTIC_PROFILE and row['name'] == 'market-cap':
                self.verify_market_cap(current['Id'])
            if DIAGNOSTIC_PROFILE and row['name'] == 'mtpcs-direction-shadow':
                self.verify_direction(current['Id'])

    def finalize(self):
        state = json.loads((self.state / 'activation.json').read_text())
        require(state.get('status') in ('runtime_verified', 'complete'), 'runtime is not verified')
        self.verify_current(state)
        self.register_retirements()
        state['status'] = 'complete'
        self.save('activation.json', state)
        print(json.dumps({'status':'complete', 'source':self.source, 'changed':[r['container'] for r in self.rows]}))

    def activate(self):
        require(not (self.state / 'activation.json').exists(), 'activation already attempted; review before retry')
        staged = json.loads((self.state / 'staged.json').read_text())
        protected = json.loads((self.state / 'protected.json').read_text())
        require(staged['source'] == self.source, 'staged source mismatch')
        verify_protected(protected)
        self.audit('activation')
        originals = {}
        for row in self.rows:
            record = next(r for r in staged['targets'] if r['name'] == row['name'])
            old, new = inspect(row['container']), inspect(record['new_id'])
            require(old['Id'] == record['old_id'] == row['old_id'] and old['State']['Running']
                    and fingerprint(old) == record['old_fingerprint'], 'predecessor changed after stage')
            require(new['State']['Status'] == 'created' and fingerprint(new) == record['new_fingerprint'], 'candidate changed after stage')
            if row.get('mount_override'):
                spec = row['mount_override']
                require(tree_digest(spec['source']) == spec['tree_sha256'], 'code mount changed after stage')
                self.verify_mount(row, json.loads((self.state / (row['name']+'-body.json')).read_text()))
            if DIAGNOSTIC_PROFILE and row['name'] == 'execution-facts':
                self.collector_idle(row, old['Id'])
            originals[row['name']] = old
        attempted = []
        state = {'source': self.source, 'status': 'activating', 'targets': []}
        self.save('activation.json', state)
        try:
            for row in self.rows:
                record = next(r for r in staged['targets'] if r['name'] == row['name'])
                old = originals[row['name']]
                new_id = record['new_id']
                if DIAGNOSTIC_PROFILE and row['container'] == 'ai-tuner-funding-schedule':
                    # Retire only after the current five-minute capture window.
                    while not funding_cutover_window(time.time()):
                        time.sleep(1)
                    slot = verify_funding_cutover()
                    self.save('funding-cutover.json', {'slot_epoch': slot, 'persisted_success': True})
                if DIAGNOSTIC_PROFILE and row['name'] == 'execution-facts':
                    self.collector_idle(row, old['Id'])
                if DIAGNOSTIC_PROFILE and row['name'] == 'mtpcs-direction-shadow':
                    while not 480 <= time.time() % 3600 <= 510:
                        time.sleep(1)
                attempted.append((row, old, new_id))
                state['targets'].append({'name': row['name'], 'old_id': old['Id'], 'new_id': new_id, 'phase': 'stopping'})
                self.save('activation.json', state)
                run('docker', 'update', '--restart=no', old['Id'])
                run('docker', 'stop', '-t', '60', old['Id'])
                if DIAGNOSTIC_PROFILE and row['name'] == 'mtpcs-direction-shadow':
                    require(not inspect(old['Id'])['State']['Running'], 'direction predecessor still running')
                    baseline = direction_ledger_snapshot(self.direction_path(old))
                    self.save('direction-baseline.json', baseline)
                run('docker', 'rename', old['Id'], row['container'] + '-inspection-before-' + self.source[:8])
                run('docker', 'rename', new_id, row['container'])
                run('docker', 'start', new_id)
                current = self.healthy(new_id)
                if DIAGNOSTIC_PROFILE and row['name'] == 'hrs':
                    self.verify_hrs(new_id)
                run('docker', 'exec', new_id, 'python', '-B', '-c', code_check(row))
                if DIAGNOSTIC_PROFILE and row['name'] == 'market-cap':
                    self.verify_market_cap(new_id)
                if DIAGNOSTIC_PROFILE and row['name'] == 'mtpcs-direction-shadow':
                    self.verify_direction(new_id)
                logs = subprocess.run(['docker','logs','--since',current['State']['StartedAt'],new_id], text=True,capture_output=True,timeout=30)
                self.save(row['name']+'-logs.json',dict(stdout=logs.stdout,stderr=logs.stderr,returncode=logs.returncode))
                output=logs.stdout+'\n'+logs.stderr
                require(logs.returncode==0 and not re.search(r'ModuleNotFoundError|permission denied|deadlock detected|Traceback',output,re.I),'business startup logs blocked')
                if DIAGNOSTIC_PROFILE and row['name'] == 'hrs-acceptance':
                    self.verify_acceptance(new_id)
                elif not (DIAGNOSTIC_PROFILE and row['name'] in {'market-cap','mtpcs-direction-shadow'}):
                    require(output.strip(), 'business startup logs empty')
                policy = old['HostConfig']['RestartPolicy']
                restart = policy['Name'] or 'no'
                if restart == 'on-failure' and policy['MaximumRetryCount']:
                    restart += ':' + str(policy['MaximumRetryCount'])
                run('docker', 'update', '--restart=' + restart, new_id)
                current = inspect(new_id)
                body = json.loads((self.state / (row['name'] + '-body.json')).read_text())
                self.verify_clone(old, current, body, active=True)
                require(inspect(row['container'])['Id'] == new_id, 'canonical container identity changed')
                state['targets'][-1].update(phase='healthy', image=current['Image'], started=current['State']['StartedAt'])
                self.save('activation.json', state)
                verify_protected(protected)
            self.verify_current(state)
        except BaseException:
            failures = []
            for row, old, new_id in reversed(attempted):
                try:
                    self.rollback(row, old, new_id)
                except Exception as exc:
                    failures.append({'name':row['name'], 'error_type':type(exc).__name__})
            state.update(status='failed', rollback_failures=failures)
            self.save('activation.json', state)
            if DIAGNOSTIC_PROFILE:
                try:
                    self.reconcile_rollback(staged, failures)
                except Exception as exc:
                    state['rollback_cleanup_error'] = type(exc).__name__
                    self.save('activation.json', state)
            raise
        state['status'] = 'runtime_verified'
        self.save('activation.json', state)
        self.finalize()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['matrix','prepare','finish-build','bundle','stage','activate','finalize','deploy'])
    parser.add_argument('--name'); parser.add_argument('--output', type=Path); parser.add_argument('--source')
    parser.add_argument('--flatten-proof', type=Path)
    parser.add_argument('--deploy-id'); parser.add_argument('--receipt', type=Path); parser.add_argument('--image')
    parser.add_argument('--receipts', type=Path); parser.add_argument('--bundle', type=Path)
    profiles = parser.add_mutually_exclusive_group()
    profiles.add_argument('--uid-prewarm', action='store_true')
    profiles.add_argument('--collector-diagnostics', action='store_true')
    profiles.add_argument('--risk-evidence-notices', action='store_true')
    profiles.add_argument('--risk-observation-shadow', action='store_true')
    profiles.add_argument('--risk-watermark', action='store_true')
    profiles.add_argument('--uid-reconnect', action='store_true')
    profiles.add_argument('--timing-grid', action='store_true')
    args = parser.parse_args()
    if args.uid_prewarm:
        use_uid_prewarm_plan()
    elif args.risk_watermark:
        use_risk_watermark_plan()
    elif args.risk_observation_shadow:
        use_risk_observation_shadow_plan()
    elif args.timing_grid:
        use_timing_grid_plan()
    elif args.uid_reconnect:
        use_uid_reconnect_plan()
    elif args.risk_evidence_notices:
        use_risk_evidence_plan()
    elif args.collector_diagnostics:
        use_collector_diagnostics_plan()
    if args.action == 'matrix': print(json.dumps({'include': read_plan(ROOT/PLAN_PATH)['targets']}))
    elif args.action == 'prepare': prepare(args.name,args.output,args.source,args.deploy_id)
    elif args.action == 'finish-build': finish_build(args.receipt,args.image,args.flatten_proof)
    elif args.action == 'bundle': bundle(args.receipts,args.output,args.source)
    else:
        release = Release(args.bundle,args.source)
        with (release.project/'.deploy_tmp/compose_deploy.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            if args.action == "deploy":
                release.stage()
                release.activate()
            else:
                getattr(release,args.action)()


if __name__ == '__main__':
    main()
