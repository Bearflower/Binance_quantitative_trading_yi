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


REPORT_PACKET_REVISION = 'fba781ac7bdceae3834801ce0d92e7ad427ce157'
REPORT_RUNTIME = 'trading_system-hrs-acceptance'
LIVE_STRATEGY_RUNTIME = 'trading_system-hrs'
REPORT_PYTHON = '/usr/local/bin/python3.11'
REPORT_PYTHON_SHA256 = '92d7e40ec50be176cb1b790c7568b7e08cd862137b5aa69f1413ba1967886b79'
REPORT_PACKET_HASHES = {
    'research_liquidity.py': '926b7de919a948202b4bab2d7e9e54c0acd3a772b0e67ed19f0499b1a6994602',
    'research_export.py': '1aa5f206f14088eda9f75ce6b78c6d306837311a30e9e7e918f005129783bb0f',
    'mode_report.py': '8cf06ae9d61019bce16e456911fe42b525bfad930108fb1bb02658d40660e7fb',
    'acceptance_report.py': '859f06634f1dbe40f25bd58a007bf52764893c71ed4550fc9b725bd1f76efe4c',
}
_IMAGE_ENV_KEYS = {'PATH', 'LANG', 'GPG_KEY', 'PYTHON_VERSION', 'PYTHON_SHA256', 'HRS_IMAGE_REVISION', 'PYTHONPATH'}
_SERVICE_ENV_KEYS = _IMAGE_ENV_KEYS | {'TRADE_ACCOUNT_ID', 'DATABASE_URL', 'HRS_RELEASE_SHA',
    'HRS_ACCEPTANCE_MAX_SOURCE_PAYLOAD_BYTES', 'BINANCE_ACCOUNT_MODE', 'BINANCE_CLASSIC_CUTOVER_MS',
    'USE_UNIFIED_ACCOUNT', 'HRS_PROTECTION_MAX_SOURCE_PAYLOAD_BYTES'}


def inspect_instance(name):
    rows = json.loads(output(['docker', 'inspect', name]))
    if not isinstance(rows, list) or len(rows) != 1:
        raise ValueError('invalid inspected runtime')
    return rows[0]


def report_environment(entries, *, image=False):
    env = dict(entry.split('=', 1) for entry in entries)
    allowed = _IMAGE_ENV_KEYS if image else _SERVICE_ENV_KEYS
    if (len(env) != len(entries) or not set(env) <= allowed
        or (image and set(env) != _IMAGE_ENV_KEYS)
        or any(k.startswith('LD_') or re.search('SECRET|TOKEN|PASSWORD|API_KEY|ACCESS_KEY', k) for k in env)
        or env.get('PYTHONPATH', '') not in ('', '/app')):
        raise ValueError('unsafe report execution environment')
    return env


def report_image_environment(entries):
    env = report_environment(entries, image=True)
    if (not re.fullmatch('[A-Fa-f0-9]{40}', env['GPG_KEY'])
        or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', env['PYTHON_VERSION'])
        or not re.fullmatch('[a-f0-9]{64}', env['PYTHON_SHA256'])
        or not re.fullmatch('[a-f0-9]{40}', env['HRS_IMAGE_REVISION'])
        or any(not part.startswith('/') for part in env['PATH'].split(':'))):
        raise ValueError('invalid sealed image environment')
    return env


def verify_report_runtime(row, baseline, image_id):
    """校验验收容器运行时安全属性。

    容器 ID 和启动时间不再固定——部署会重建容器；改为校验镜像一致性。
    其余安全约束（只读根、无特权、无额外能力/安全选项、单网络、单 bind 挂载、
    环境变量白名单、重启计数为零等）全部保留。
    """
    config, host, state = row['Config'], row['HostConfig'], row['State']
    env = report_environment(config.get('Env', []))
    safe = (row['Image'] == image_id
        and state['Running'] is True
        and row['RestartCount'] == 0 and config['User'] == '' and config['WorkingDir'] == '/app'
        and config['Entrypoint'] is None
        and config['Cmd'] == ['python', '-m', 'strategies.hrs.acceptance_report', '--interval', '900']
        and host['ReadonlyRootfs'] is True and host['Privileged'] is False
        and not host.get('CapAdd') and not host.get('CapDrop') and not host.get('SecurityOpt')
        and host.get('Tmpfs') == {'/tmp': ''} and env.get('PATH') == baseline['PATH']
        and len(row['NetworkSettings']['Networks']) == 1)
    mounts = row['Mounts']
    safe = safe and len(mounts) == 1 and all(
        m.get('Type') == 'bind' and m.get('Source') == '/root/trading_system/logs/hrs-acceptance'
        and m.get('Destination') == '/app/logs' and m.get('RW') is True for m in mounts)
    if not safe:
        raise ValueError('reviewed report runtime drift')


def report_process_security_code():
    return """import ctypes,os
libc=ctypes.CDLL(None,use_errno=True)
if libc.prctl(38,1,0,0,0)!=0 or libc.prctl(39,0,0,0,0)!=1:
 raise ValueError('report process no-new-privileges unproven')
with open('/proc/self/status') as status_file:
 status=dict(line.split(':',1)for line in status_file if ':'in line)
if (any(status[k].split()!=['65532']*4 for k in ('Uid','Gid'))
 or any(int(status[k].strip(),16)!=0 for k in ('CapEff','CapPrm','CapInh','CapAmb'))
 or status['NoNewPrivs'].strip()!='1' or os.getgroups()!=[65532]
 or os.access('/app/logs',os.W_OK)):
 raise ValueError('report process identity or capabilities unproven')
"""


def sealed_packet_loader_code():
    return """import importlib.abc,importlib.util
class SealedPacketFinder(importlib.abc.MetaPathFinder,importlib.abc.Loader):
 def __init__(self,sources):
  self.sources=sources
 def find_spec(self,fullname,path=None,target=None):
  prefix='strategies.hrs.'
  if fullname.startswith(prefix) and fullname[len(prefix):]+'.py' in self.sources:
   return importlib.util.spec_from_loader(fullname,self)
 def create_module(self,spec):return None
 def exec_module(self,module):
  filename=module.__name__.rsplit('.',1)[1]+'.py'
  module.__file__='/app/strategies/hrs/'+filename
  module.__package__='strategies.hrs'
  exec(compile(self.sources[filename],module.__file__,'exec'),module.__dict__)
"""


def mode_report_wrapper():
    # Original --report-start used this same acceptance image plus four packet
    # mounts, image.Config.Env and exactly three overrides. Reproduce those
    # inputs in one unprivileged exec process; never consume service-only env or
    # old observer monthly accounting. SQL, CLI arguments and packet bytes stay
    # unchanged. Without --output the sealed report only prints JSON; -B and a
    # non-writable /app/logs also prevent persistent source/log writes.
    return report_process_security_code() + """import hashlib,json,sys,types
body=json.load(sys.stdin)
if set(body)!={'sources','image_env','database_url','account','start','end'}:
 raise ValueError('invalid report inputs')
expected=%r
if (set(body['sources'])!=set(expected)
 or any(hashlib.sha256(body['sources'][name].encode()).hexdigest()!=sha for name,sha in expected.items())):
 raise ValueError('report packet digest mismatch')
os.environ.clear()
os.environ.update(body['image_env'])
os.environ.update(DATABASE_URL=body['database_url'],TRADE_ACCOUNT_ID=body['account'],PYTHONDONTWRITEBYTECODE='1')
sys.path.insert(0,'/app')
""" % REPORT_PACKET_HASHES + sealed_packet_loader_code() + """
sys.meta_path.insert(0,SealedPacketFinder(body['sources']))
path='/app/strategies/hrs/mode_report.py'
sys.argv=[path,'--start',body['start']]
if body['end'] is not None:sys.argv+=['--end',body['end']]
module=types.ModuleType('__main__')
module.__file__=path
module.__package__='strategies.hrs'
sys.modules['__main__']=module
sys.modules['strategies.hrs.mode_report']=module
exec(compile(body['sources']['mode_report.py'],path,'exec'),module.__dict__)
"""


def read_mode_report(now, *, start=None, end=None):
    """Original full raw report semantics, without creating a producer container.

    运行时校验策略改为「镜像一致性」：先取在役 trading_system-hrs 容器的 Image ID，
    以此作为本次发布的基准镜像，再校验验收容器是否运行在同一镜像上。
    不再硬编码容器 ID/启动时间/镜像 sha256。
    """
    # 1. inspect 在役 trading_system-hrs 容器，取镜像 ID 作为本次发布基准
    live_hrs = inspect_instance(LIVE_STRATEGY_RUNTIME)
    if live_hrs['State']['Running'] is not True:
        raise ValueError('在役 hrs 容器未运行')
    image_id = live_hrs['Image']

    # 2. 校验该镜像存在且身份匹配
    images = json.loads(output(['docker', 'image', 'inspect', image_id]))
    if len(images) != 1 or images[0]['Id'] != image_id:
        raise ValueError('report image identity drift')
    baseline = report_image_environment(images[0]['Config'].get('Env', []))

    # 3. inspect 验收容器并做运行时安全校验
    before = inspect_instance(REPORT_RUNTIME)
    verify_report_runtime(before, baseline, image_id)

    # 4. 读取 sealed packet 并校验哈希
    packet = ROOT/'.releases/hrs-mode-report'/REPORT_PACKET_REVISION/'strategies/hrs'
    sources = {}
    for name, sha in REPORT_PACKET_HASHES.items():
        raw = (packet/name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError('sealed mode report packet drift')
        sources[name] = raw.decode()

    # 5. 校验验收容器内的 python 解释器哈希
    actual = output(['docker', 'exec', before['Id'], '/usr/bin/sha256sum', REPORT_PYTHON])
    if actual.split() != [REPORT_PYTHON_SHA256, REPORT_PYTHON]:
        raise ValueError('sealed report interpreter drift')

    # 6. 再次确认在役 hrs 容器身份（已取 image_id，这里只取 env 用于 DB/账户）
    entries = live_hrs['Config']['Env']
    env = dict(entry.split('=', 1) for entry in entries)
    if len(env) != len(entries) or not env.get('DATABASE_URL') or not env.get('TRADE_ACCOUNT_ID', 'default'):
        raise ValueError('invalid HRS report account identity')

    # 7. 执行报告
    # The standalone legacy CLI used docker(timeout=120); daily digest used 55.
    report_timeout = 120 if start is not None else 55
    if start is None:
        start, end = (now-dt.timedelta(days=7)).isoformat(), now.isoformat()
    body = dict(sources=sources, image_env=baseline, database_url=env['DATABASE_URL'],
                account=env.get('TRADE_ACCOUNT_ID', 'default'), start=start, end=end)
    report = json.loads(output(['docker', 'exec', '--user', '65532:65532', '--workdir', '/app', '-i',
                               before['Id'], REPORT_PYTHON, '-I', '-B', '-c', mode_report_wrapper()],
                              timeout=report_timeout, input_text=json.dumps(body)))

    # 8. 报告完成后再次校验验收容器——镜像/容器 ID/启动时间三者前后一致
    after = inspect_instance(REPORT_RUNTIME)
    verify_report_runtime(after, baseline, image_id)
    if (after['Id'], after['State']['StartedAt'], after['Image']) != \
       (before['Id'], before['State']['StartedAt'], before['Image']):
        raise ValueError('report runtime changed during read')

    # 9. 再复核在役 hrs 容器——Image 仍等于基准 image_id，
    # 避免读到跨发布混用证据（期间若被重建则抛错）
    live_after = inspect_instance(LIVE_STRATEGY_RUNTIME)
    if live_after['Image'] != image_id:
        raise ValueError('live hrs 容器在报告读取期间镜像被替换')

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
SCAN_PROBE = report_process_security_code() + """
import asyncio, datetime as dt, json, os, sys
import asyncpg
async def main():
    if os.environ.get('TRADE_ACCOUNT_ID', 'default') != 'default':
        raise ValueError('unexpected report account')
    db = await asyncpg.connect(os.environ['DATABASE_URL'], timeout=5, command_timeout=5)
    try:
        async with db.transaction(readonly=True, isolation='repeatable_read'):
            if await db.fetchval('SELECT current_user') != 'hrs_acceptance_reader':
                raise ValueError('unexpected report role')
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


def _scan_runtime():
    live = inspect_instance(LIVE_STRATEGY_RUNTIME)
    image = live['Image']
    images = json.loads(output(['docker', 'image', 'inspect', image]))
    if not live['State']['Running'] or len(images) != 1 or images[0]['Id'] != image:
        raise ValueError('首扫描镜像身份不符')
    reader = inspect_instance(REPORT_RUNTIME)
    verify_report_runtime(reader, report_image_environment(images[0]['Config']['Env']), image)
    return reader['Id'], reader['State']['StartedAt'], image, live['Id'], live['State']['StartedAt']


def _read_boundary_scans(dates):
    before = _scan_runtime()
    actual = output(['docker', 'exec', before[0], '/usr/bin/sha256sum', REPORT_PYTHON])
    if actual.split() != [REPORT_PYTHON_SHA256, REPORT_PYTHON]:
        raise ValueError('首扫描解释器不符')
    rows = json.loads(output(['docker', 'exec', '--user', '65532:65532', before[0],
                              REPORT_PYTHON, '-I', '-B', '-c', SCAN_PROBE, *dates], timeout=30))
    if _scan_runtime() != before or not isinstance(rows, dict) or set(rows) != set(dates):
        raise ValueError('首扫描查询期间容器身份或窗口变化')
    return rows


def boundary_scans(now):
    day = now.astimezone(digest_outbox.TZ).date().isoformat()
    dates = [d for d in ("2026-11-24", "2026-12-01", "2027-01-01", "2027-02-01") if d <= day]
    if not dates:
        return "P1 固定边界 · 首个研究窗口尚未开始。", []
    rows = _read_boundary_scans(dates)
    values, warnings = [], []
    for date in dates:
        if rows[date] is not None:
            stamp, run_id = rows[date]
            ts = dt.datetime.fromisoformat(stamp)
            start = dt.datetime.fromisoformat(date + "T00:00:00+08:00")
            if not ts.tzinfo or not start <= ts <= min(now, start + dt.timedelta(hours=1)) or not run_id:
                raise ValueError('固定首扫描时间或身份不符')
            clock = ts.astimezone(digest_outbox.TZ)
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
