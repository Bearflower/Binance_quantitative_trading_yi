"""07:35 HRS 运行验收与研究观察，只读取生产证据。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from decimal import Decimal
from contextlib import closing
from pathlib import Path

try:
    from ai_tuner.ops import digest_outbox
except ImportError:
    import digest_outbox

ROOT = Path("/root/trading_system")
STORE = ROOT / "research/hrs-mode-observer/observations/receipts.sqlite"
OBSERVER = "trading_system-hrs-research-observer"


def output(args, timeout=20, *, input_text=None):
    return subprocess.run(args, input=input_text, capture_output=True, text=True, check=True, timeout=timeout).stdout


def fresh(stamp, now, max_age):
    elapsed = (now - dt.datetime.fromisoformat(stamp)).total_seconds()
    return -10 <= elapsed <= max_age


def acceptance(now):
    report = json.loads(output(["docker", "exec", "trading_system-hrs-acceptance",
                                "cat", "/app/logs/hrs-acceptance.json"]))
    issues = []
    if not fresh(report["generated_at"], now, 45 * 60):
        issues.append("验收报告过期")
    if report["database_snapshot_coherent"] is not True:
        issues.append("验收快照不一致")
    if issues:
        from ai_tuner.ops.hrs_report_source_check import SOURCE_ERROR_CODES, SOURCE_ERROR_PHASES
        kind = report.get('source_error_type')
        details = [kind] if isinstance(kind, str) and re.fullmatch('[A-Za-z_]{1,100}',kind) else []
        for key, allowed in (('source_error_code', SOURCE_ERROR_CODES), ('source_error_phase', SOURCE_ERROR_PHASES)):
            value = report.get(key)
            if isinstance(value,str) and value in allowed:
                details.append(value)
        reason = '；'.join(details) if details else "、".join(issues)
        return f"P0 验收 · 本期进度未知（{reason}）。", issues
    t, f = report["technical"], report["financial"]
    if t['consecutive_complete_hours'] < t['required_complete_hours']:
        issues.append('连续完整小时证据未达标')
    verified = sum(s.get("status") == "RECONCILED" for s in f["samples"])
    engineered = sum(s.get("status") == "RECONCILED" and s.get("engineering_status") == "READY"
                     for s in f["samples"])
    if min(f["observed_closed_lifecycles"], f["required_lifecycles"]) > verified:
        issues.append("闭仓待对账")
    if min(f["observed_closed_lifecycles"], f["required_lifecycles"]) > engineered:
        failed = sum(any(c.get('status') == 'FAILED' for c in s.get('engineering_checks', {}).values())
                     for s in f['samples'])
        issues.append(f"工程证据待验（失败 {failed} 笔）")
    text = (f"P0 验收 · 连续合格 {t['consecutive_complete_hours']}/{t['required_complete_hours']} 小时，"
            f"财务对账闭仓 {verified}/{f['required_lifecycles']}，工程证据 {engineered}/{f['required_lifecycles']}，"
            f"实际观察闭仓 {f['observed_closed_lifecycles']}。")
    paused = sum(slot.get('modes', {}).get('unknown', {}).get('denial_reasons', {}).get('legacy_pause', 0)
                 for slot in t.get('hourly_slots', []))
    if paused:
        text += f' 近 24 小时风控暂停扫描 {paused} 次，暂停不计作完整行情扫描。'
    return text, issues


def quotes(now, path=STORE):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=4)) as db:
        db.execute("BEGIN")
        seen, = db.execute("SELECT value FROM scan_state WHERE key='scanned_at'").fetchone()
        counts = dict(db.execute("SELECT phase,count(*) FROM receipts WHERE status='ok' GROUP BY phase"))
        missing, = db.execute("SELECT count(*) FROM receipts WHERE status<>'ok'").fetchone()
        pair_count, = db.execute("""SELECT count(*) FROM receipts e JOIN receipts x USING(evidence_id)
            WHERE e.phase='entry' AND x.phase='exit_6h' AND e.status='ok' AND x.status='ok'""").fetchone()
        pending, overdue = db.execute("""SELECT count(*),count(CASE WHEN julianday(due_at)
            < julianday(?) THEN 1 END) FROM tasks""", ((now-dt.timedelta(seconds=60)).isoformat(),)).fetchone()
    issues = []
    if not fresh(seen, now, 120):
        issues.append("盘口心跳过期")
    if overdue:
        issues.append(f"盘口待采逾期 {overdue}")
    text = (f"LV-RM 盘口累计 · 入场 {counts.get('entry', 0)}，六小时退出 {counts.get('exit_6h', 0)}，"
            f"同信号双侧齐全 {pair_count}，缺失 {missing}，待采 {pending}。")
    if pair_count:
        text += " 已有配对样本可在本地按每边额外 0/5 基点复算。"
    return text, issues


OBSERVER_REVISION = 'fba781ac7bdceae3834801ce0d92e7ad427ce157'
OBSERVER_ID = '72243462b5691fce2f2300a7e715023da808dde2cb974c85b93130a2dddf53f7'
OBSERVER_STARTED_AT = '2026-11-25T13:26:49.637052702Z'
OBSERVER_IMAGE = 'sha256:e2a38b3e5a2e41d5592c427d0cb2cbb332cf1aff8aaaa1311f9e3d880eadf207'
MODE_REPORT_SHA256 = '8cf06ae9d61019bce16e456911fe42b525bfad930108fb1bb02658d40660e7fb'
REPORT_IMPORT_HASHES = {
    'research_liquidity.py': '926b7de919a948202b4bab2d7e9e54c0acd3a772b0e67ed19f0499b1a6994602',
    'research_export.py': '1aa5f206f14088eda9f75ce6b78c6d306837311a30e9e7e918f005129783bb0f',
    'acceptance_report.py': '859f06634f1dbe40f25bd58a007bf52764893c71ed4550fc9b725bd1f76efe4c',
}


def inspect_instance(name):
    rows = json.loads(output(['docker', 'inspect', name]))
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError('invalid inspected runtime')
    return rows[0]


def verify_report_observer(row):
    config, host, state = row['Config'], row['HostConfig'], row['State']
    expected_command = ['-m', 'strategies.hrs.research_liquidity', '--dsn-env',
                        'DATABASE_URL', '--sqlite', '/observations/receipts.sqlite']
    safe = (row['Id'] == OBSERVER_ID and row['Image'] == OBSERVER_IMAGE
        and state['Running'] is True and state['StartedAt'] == OBSERVER_STARTED_AT
        and row['RestartCount'] == 0 and config['User'] == '65532:65532'
        and config['WorkingDir'] == '/app' and config['Entrypoint'] == ['python']
        and config['Cmd'] == expected_command
        and config.get('Labels', {}).get('hrs.observer.revision') == OBSERVER_REVISION
        and host['ReadonlyRootfs'] is True and host['Privileged'] is False
        and not host.get('CapAdd') and host.get('CapDrop') == ['ALL']
        and host.get('SecurityOpt') == ['no-new-privileges'])
    entries = config.get('Env', [])
    env = dict(entry.split('=', 1) for entry in entries)
    safe = safe and len(env) == len(entries) and not any(key in env for key in ('BINANCE_API_KEY', 'BINANCE_API_SECRET'))
    safe = safe and env.get('PYTHONPATH', '') in ('', '/app') and not any(env.get(k) for k in (
        'PYTHONHOME', 'PYTHONSTARTUP', 'LD_PRELOAD', 'LD_LIBRARY_PATH'))
    module_root = '/root/trading_system/.deploy_tmp/hrs-mode-observer-' + OBSERVER_REVISION + '/strategies/hrs/'
    expected = {'/app/strategies/hrs/' + name: (module_root + name, False)
                for name in (*REPORT_IMPORT_HASHES, 'mode_report.py')}
    expected['/observations'] = ('/root/trading_system/research/hrs-mode-observer/observations', True)
    mounts = row['Mounts']
    safe = safe and len(mounts) == len(expected) and {m.get('Destination') for m in mounts} == set(expected) and all(
        m.get('Type') == 'bind' and expected.get(m.get('Destination')) == (m.get('Source'), m.get('RW'))
        for m in mounts)
    if not safe:
        raise ValueError('reviewed report observer runtime drift')


def mode_report_wrapper():
    # The mounted historical mode_report is older than the canonical packet.
    # Execute only the sealed packet bytes in memory; never replace a bind mount.
    return """import hashlib,json,os,sys,types
body=json.load(sys.stdin)
if set(body)!={'source','database_url','account','start','end'}:
 raise ValueError('invalid report inputs')
if hashlib.sha256(body['source'].encode()).hexdigest()!=%r:
 raise ValueError('report source digest mismatch')
os.environ['DATABASE_URL']=body['database_url']
os.environ['TRADE_ACCOUNT_ID']=body['account']
path='/app/strategies/hrs/mode_report.py'
sys.argv=[path,'--start',body['start'],'--end',body['end']]
module=types.ModuleType('__main__')
module.__file__=path
module.__package__='strategies.hrs'
sys.modules['__main__']=module
sys.modules['strategies.hrs.mode_report']=module
exec(compile(body['source'],path,'exec'),module.__dict__)
""" % MODE_REPORT_SHA256


def read_mode_report(now):
    """Read only: no new container, publisher event or digest/outbox mutation."""
    before = inspect_instance(OBSERVER)
    verify_report_observer(before)
    packet = ROOT/'.releases/hrs-mode-report'/OBSERVER_REVISION/'strategies/hrs/mode_report.py'
    source = packet.read_bytes()
    if hashlib.sha256(source).hexdigest() != MODE_REPORT_SHA256:
        raise ValueError('sealed mode report packet drift')
    paths = ['/app/strategies/hrs/' + name for name in REPORT_IMPORT_HASHES]
    actual = output(['docker', 'exec', before['Id'], 'sha256sum', *paths])
    hashes = {Path(path).name: sha for sha, path in (line.split() for line in actual.splitlines())}
    if hashes != REPORT_IMPORT_HASHES:
        raise ValueError('mode report import source drift')
    live = inspect_instance('trading_system-hrs')
    if live['State']['Running'] is not True:
        raise ValueError('HRS report account source not running')
    entries = live['Config']['Env']
    env = dict(entry.split('=', 1) for entry in entries)
    if len(env) != len(entries) or not env.get('DATABASE_URL') or not env.get('TRADE_ACCOUNT_ID', 'default'):
        raise ValueError('invalid HRS report account identity')
    body = dict(source=source.decode(), database_url=env['DATABASE_URL'],
                account=env.get('TRADE_ACCOUNT_ID', 'default'),
                start=(now-dt.timedelta(days=7)).isoformat(), end=now.isoformat())
    report = json.loads(output(['docker', 'exec', '-i', before['Id'], 'python', '-c', mode_report_wrapper()],
                               timeout=55, input_text=json.dumps(body)))
    after = inspect_instance(OBSERVER)
    verify_report_observer(after)
    if (after['Id'], after['State']['StartedAt']) != (before['Id'], before['State']['StartedAt']):
        raise ValueError('report observer changed during read')
    return report


def modes(now):
    report = read_mode_report(now)
    canonical = json.loads(output(["docker", "exec", "trading_system-hrs-acceptance",
                                   "cat", "/app/logs/hrs-acceptance.json"]))
    return canonical_modes(report, canonical, now)


def canonical_modes(metadata, canonical, now):
    """Join mode labels to authoritative cash by exact exchange lifecycle identity."""
    financial = canonical.get('financial', {})
    if (canonical.get('account_id') != 'default'
            or canonical.get('database_snapshot_coherent') is not True
            or not fresh(canonical['generated_at'], now, 20*60)
            or financial.get('status') != 'READY' or financial.get('reasons')
            or not isinstance(financial.get('research_lifecycles'), list)):
        return '近七日实盘 · 权威财务证据待核验，净额 —。', ['四模式权威财务证据待核验']
    keys = ('standard', 'emm', 'semi_emm', 'lv_rm', 'unknown')
    def identity(row):
        return (row['symbol'], str(row['opening_trade_id']),
                dt.datetime.fromisoformat(row['opened_at']), dt.datetime.fromisoformat(row['closed_at']))
    labels = {}
    for key in keys:
        for row in metadata['modes'][key]['live']['lifecycles']:
            labels.setdefault(identity(row), []).append(key)
    groups = {k: [0, 0, Decimal(0)] for k in keys}
    issues, seen = [], set()
    for row in financial['research_lifecycles']:
        ident = identity(row)
        if not now-dt.timedelta(days=7) <= ident[3] < now:
            continue
        if ident in seen:
            raise ValueError('duplicate canonical lifecycle')
        seen.add(ident)
        choices = labels.get(ident, [])
        key = choices[0] if len(choices) == 1 else 'unknown'
        if len(choices) != 1:
            issues.append('闭仓模式身份缺失或冲突')
        groups[key][0] += 1
        if row['status'] == 'RECONCILED' and row.get('net_income_usdt') is not None:
            amount = Decimal(row['net_income_usdt'])
            if not amount.is_finite():
                raise ValueError('nonfinite canonical net')
            groups[key][1] += 1
            groups[key][2] += amount
    if set(labels) != seen:
        issues.append('模式标签与权威闭仓范围不一致')
    values = [f"{key} {verified}/{count} 笔 {amount if verified == count and count else '—'}"
              for key, (count, verified, amount) in groups.items()]
    return ('近七日实盘 · 已核净额/观察闭仓笔数，净额 USDT（权威财务账本）\n'
            + '｜'.join(values)), sorted(set(issues))


# Read only scan identities. Outcomes and holdout returns are outside this query.
SCAN_PROBE = """
import asyncio, datetime as dt, json, os, sys
import asyncpg
async def main():
    db = await asyncpg.connect(os.environ['DATABASE_URL'], timeout=5, command_timeout=5)
    try:
        async with db.transaction(readonly=True, isolation='repeatable_read'):
            rows = {}
            for date in sys.argv[1:]:
                start = dt.datetime.fromisoformat(date + 'T00:00:00+08:00')
                row = await db.fetchrow(
                    "SELECT event_time,run_id FROM hrs.hrs_decision_evidence "
                    "WHERE kind='scan_start' AND event_time >= $1 AND event_time <= $2 "
                    "AND available_at <= now() AND event_time <= now() ORDER BY event_time,evidence_id LIMIT 1",
                    start, start + dt.timedelta(hours=1))
                rows[date] = [row['event_time'].isoformat(), row['run_id']] if row else None
            print(json.dumps(rows, default=str))
    finally:
        await db.close()
asyncio.run(main())
"""


def boundary_scans(now):
    day = now.astimezone(digest_outbox.TZ).date().isoformat()
    dates = [d for d in ("2026-11-24", "2026-12-01", "2027-01-01", "2027-02-01") if d <= day]
    if not dates:
        return "P1 固定边界 · 首个研究窗口尚未开始。", []
    rows = json.loads(output(["docker", "exec", OBSERVER, "python", "-c", SCAN_PROBE, *dates], timeout=30))
    values, warnings = [], []
    for date in dates:
        if rows[date]:
            stamp, run_id = rows[date]
            clock = dt.datetime.fromisoformat(stamp).astimezone(digest_outbox.TZ)
            values.append(f"{date} {clock:%H:%M:%S}（{run_id}）")
        else:
            warnings.append(f"{date} 容差内缺首扫描")
    return "P1 固定边界 · 已观察首扫描 " + ("、".join(values) or "暂无") + "。", warnings


def milestones(now):
    day = now.astimezone(digest_outbox.TZ).date().isoformat()
    if day < "2026-11-24":
        p1 = "待 11/24 00:00 固定首扫描"
    elif day < "2026-12-01":
        p1 = "研究窗内，核对 11/24 零点后第一实际扫描及一小时容差"
    else:
        p1 = "核验 11/24、12/01 固定首扫描，按 24 候选、每组至少 20 闭环及三档成本验证后本地冻结"
    if day >= "2026-12-14":
        p1 += "；核对 r8 政策衔接"
    if day >= "2026-12-18":
        p1 += "；核对满 30 天的真实权益覆盖"
    if day >= "2027-02-01":
        p1 += "；12 月和 1 月留出已到期，待按冻结凭证验证"
    if day < "2026-12-01":
        p2 = "发现期，12 月独立观察"
    elif now < dt.datetime(2027, 1, 1, 6, 1, tzinfo=digest_outbox.TZ):
        p2 = "12 月独立样本采集中，等待末笔退出窗口"
    else:
        p2 = "12 月样本已到导出时点，待本地核验双锚、成本与集中度"
    return f"P1 止盈止损 · {p1}。\nP2 回调研究 · {p2}。"


def prepare_digest(*, dry_run):
    now = dt.datetime.now(digest_outbox.TZ)
    lines, issues = [], []
    for label, reader in (("验收报告", acceptance), ("盘口", quotes), ("四模式账本", modes),
                          ("固定首扫描", boundary_scans)):
        try:
            line, warnings = reader(now)
        except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
            issues.append(f"{label}读取失败（{type(exc).__name__}）")
        else:
            lines.append(line)
            issues.extend(warnings)
    from ai_tuner.ops.hrs_gap_permit import read_progress
    try:
        lines.append(read_progress(now))
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        issues.append(f"七天授权读取失败（{type(exc).__name__}）")
    lines.append(milestones(now))
    if issues:
        lines.append("读取告警 · " + "、".join(issues))
    entry = dict(text="\n".join(lines), status="warn" if issues else "ok", summary="、".join(issues))
    if not dry_run:
        digest_outbox.publish("hrs_observation", **entry, now=now)
    return entry
