"""Four-strategy morning reports. Read-only collectors, no webhook or order client."""
import datetime as dt
from decimal import Decimal, InvalidOperation
import fcntl
import json
import os
import re
from pathlib import Path
import sqlite3
import subprocess
import sys

TZ = dt.timezone(dt.timedelta(hours=8))
NAMES = {'btc_eth':'MCTPS 原版', 'btc_eth_aggressive':'MCTPS 激进版', 'new_coin':'新币做空'}
SQL = """
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout='6s';
SET LOCAL TIME ZONE 'Asia/Shanghai';
WITH pts AS (
 SELECT sample_time_ms t, payload::jsonb p,
        lag(sample_time_ms) OVER (ORDER BY sample_time_ms) prev
 FROM trading.classic_account_risk_point
 WHERE account_id='default' AND sample_time_ms >= extract(epoch FROM now()-interval '25 hours')*1000
), day AS (
 SELECT * FROM pts WHERE t>=extract(epoch FROM now()-interval '24 hours')*1000
), last_point AS (SELECT * FROM day ORDER BY t DESC LIMIT 1)
SELECT json_build_object(
 'mismatch',(SELECT CASE WHEN jsonb_typeof(p#>'{observation,raw_snapshot,positions}')='array' THEN
    ARRAY(SELECT DISTINCT elt->>'symbol' FROM jsonb_array_elements(p#>'{observation,raw_snapshot,positions}') elt
          WHERE abs((elt->>'positionAmt')::numeric)>0 ORDER BY 1)
    IS DISTINCT FROM ARRAY(SELECT DISTINCT symbol::text FROM trading.strategy_open_positions
          WHERE strategy_id IN ('btc_eth','btc_eth_aggressive','new_coin') AND abs(quantity)>0 ORDER BY 1)
    ELSE NULL END FROM last_point),
 'n',count(*),'last',max(t),'gap',max(t-prev),'gaps',count(*) FILTER(WHERE t-prev>300000),
 'gap_intervals',(SELECT coalesce(json_agg(json_build_object('start_ms',prev,'end_ms',t)),'[]'::json)
                  FROM day WHERE t-prev>300000),
 'accepted_gaps',coalesce((SELECT payload->'classic_sampling_gap_exceptions'
     FROM trading.historical_risk_acceptance WHERE account_id='default'
     ORDER BY revision DESC LIMIT 1),'[]'::jsonb),
 'blocked',count(*) FILTER(WHERE p->'income_attribution'->>'ready' IS DISTINCT FROM 'true'),
 'timeouts',count(*) FILTER(WHERE p->'income_attribution'->>'reason'='classic_attribution_read_timeout'),
 'budget',count(*) FILTER(WHERE p->'income_attribution'->>'stage'='request_budget'),
 'status',(SELECT p->>'status' FROM last_point),
 'reasons',(SELECT p->'reasons' FROM last_point),
 'dd',(SELECT p->>'max_drawdown_ratio' FROM last_point),
 'limit',(SELECT p->>'limit_ratio' FROM last_point)) FROM day;
SELECT json_build_object('month',left(month::text,7),'state',status,
 'receipt_count',(SELECT count(*) FROM trading.monthly_settlement_receipt r
   WHERE r.account_id='default' AND r.period=left(c.month::text,7) AND r.allocation_id=c.id),
 'copies',(SELECT count(*) FROM public.capital_allocation z WHERE left(z.month::text,7)=left(c.month::text,7)),
 'entry_count',jsonb_array_length(c.entries::jsonb),
 'retired',(SELECT json_agg(x->>'retired_in_pool') FROM jsonb_array_elements(c.entries::jsonb) x),
 'entries',
 (SELECT json_object_agg(x->>'strategy_id',x->>'allocated_amount') FROM jsonb_array_elements(entries::jsonb) x))
 FROM public.capital_allocation c WHERE status='active' ORDER BY id DESC LIMIT 1;
SELECT coalesce(json_object_agg(strategy_id,json_build_object('mode',mode,'expires',expires_at,
 'effective',effective_at,'frozen',freeze_allocation,'add',allow_add,'cap',entry_ceiling)), '{}')
 FROM trading.strategy_risk_active JOIN trading.strategy_risk_policy USING(account_id,strategy_id,revision)
 WHERE account_id='default' AND strategy_id IN ('btc_eth','btc_eth_aggressive','new_coin');
"""
for key in NAMES:
    signals = 'short_signals' if key=='new_coin' else 'trade_signals'
    SQL += f"""
SELECT json_build_object('strategy','{key}',
 'signals',(SELECT count(*) FROM {key}.{signals} WHERE created_at>=localtimestamp-interval '24 hours'),
 'positions',(SELECT count(*) FROM trading.strategy_open_positions WHERE strategy_id='{key}' AND abs(quantity)>0),
 'unprotected',(SELECT count(*) FROM trading.strategy_open_positions s WHERE strategy_id='{key}' AND abs(s.quantity)>0
    AND NOT EXISTS (SELECT 1 FROM btc_eth.condition_orders o WHERE o.account_id='default' AND o.strategy_name='{key}'
    AND o.symbol=s.symbol AND o.order_type='STOP_LOSS' AND o.status='OPEN')),
 'orders',(SELECT count(*) FROM btc_eth.condition_orders WHERE account_id='default'
 AND strategy_name='{key}' AND status='OPEN'),
 'fills',(SELECT count(*) FROM trading.trade_records WHERE account_id='default'
 AND strategy='{key}' AND status='FILLED' AND executed_at>=localtimestamp-interval '24 hours'));
"""
SQL += 'ROLLBACK;'

def database():
    cmd=['docker','exec','-i','trading_system-postgres','sh','-c',
         'psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"']
    lines=subprocess.run(cmd,input=SQL,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
                         timeout=35,check=True).stdout.splitlines()
    rows=[json.loads(line) for line in lines]
    stats={r['strategy']:r for r in rows if 'strategy' in r}
    if set(stats)!=set(NAMES) or len(rows) not in (5,6):
        raise ValueError('missing database report')
    return rows[0],rows[1] if len(rows)==6 else {},rows[-4],stats

def complete_cycle(record):
    if not isinstance(record, dict):
        return False
    coverage=record.get('common_covered_until_ms')
    attempts=record.get('attempts')
    return (record.get('account_id')=='default' and record.get('complete') is True
            and not record.get('deferred') and not record.get('error_type')
            and not record.get('error') and not record.get('errors')
            and record.get('error_count',0)==0
            and type(coverage) is int and type(record.get('target_ms')) is int
            and coverage==record['target_ms'] and isinstance(attempts,list)
            and all(isinstance(a,dict) and a.get('complete') is True and not a.get('error_type')
                    and not a.get('error') and not a.get('errors') and not a.get('deferred')
                    and type(a.get('error_count')) is int and a['error_count']==0 for a in attempts))


def trim_cycles(lines):
    # Only discard exactly identified healthy telemetry, before Bash materializes
    # multi-kilobyte JSON lines. Keep any unfamiliar shape for normal triage.
    keys={'account_id','account_mode','attempts','collector_recovery_sha256',
          'common_covered_until_ms','complete','cycle_duration_ms','observed_at_ms',
          'required_symbols','streams','target_ms','uid_sha256'}
    for line in lines:
        if line.startswith('{') and 'common_covered_until_ms' in line:
            try:
                row=json.loads(line)
                if (set(row)==keys and complete_cycle(row) and row['attempts']
                    and row['account_mode']=='classic' and row['streams']
                    and all(set(a)=={'covered_until_ms','income_type','lag_ms','symbol'}
                            and type(a['covered_until_ms']) is int and a['covered_until_ms']>=row['target_ms']
                            and a['lag_ms']==0 for a in row['streams'])
                    and all(set(a) <= {'complete','duration_ms','end_ms','error_count','income_type',
                                       'previous_covered_until_ms','row_count','start_ms','symbol'}
                            for a in row['attempts'])):
                    continue
            except (ValueError,TypeError,AttributeError):
                pass
        yield line


def cycles(lines, now):
    start=now-86400000
    n=bad=run=longest=0
    last=coverage=None
    max_gap=0
    for raw in lines:
        if 'observed_at_ms' not in raw:
            continue
        r=json.loads(raw)
        if r.get('account_id')!='default':
            continue
        t=r['observed_at_ms']
        if type(t)!=int or t>now+5000:
            raise ValueError('invalid clock')
        if t<start:
            continue
        if last is not None and t<=last:
            raise ValueError('cycle order')
        max_gap=max(max_gap,t-(last or start))
        last=t
        n+=1
        point=r.get('common_covered_until_ms')
        good=complete_cycle(r) and point<=now+5000
        if good:
            coverage=point
            run=0
        else:
            bad+=1
            run+=1
            longest=max(run,longest)
    if not n:
        raise ValueError('no cycles')
    lag=(now-coverage)//1000 if coverage else None
    note=f'24 小时可查 {n} 轮，延期或不完整 {bad} 轮，最长连续 {longest} 轮，末尾未恢复 {run} 轮。最近完整覆盖距今 {lag if lag is not None else "未知"} 秒。'
    if max(max_gap,now-last)>90000:
        note+=' 日志窗口有缺失。'
    return note, bool(run or lag is None or lag>90 or max(max_gap,now-last)>90000 or bad)

def fact_report(now):
    # Stream one day. Bound memory regardless of the number of SQL debug lines.
    cmd=['timeout','35','journalctl','-q','--no-pager','-o','cat',
         'CONTAINER_NAME=trading_system-execution-facts',
         '--since','@'+str(now//1000-86400),'--until','@'+str(now//1000)]
    with subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True) as p:
        try:
            result=cycles(p.stdout,now)
        except Exception:
            p.stdout.close()
            raise
        if p.wait()!=0:
            raise ValueError('cycle query failed')
    return result

def job_status(lines):
    jobs={'EvidenceJobs.run_allocation_shadow':'10:05 影子分配','缩量试跑日巡检':'10:15 日评估'}
    status={k:'缺执行记录' for k in jobs}
    for line in lines:
        for key in jobs:
            if line.startswith(f'Running job "{key} ('):
                status[key]='缺结束记录'
            elif line.startswith(f'Job "{key} ('):
                status[key]='调度完成' if line.rstrip().endswith('executed successfully') else '调度异常'
    return ('昨日'+'，'.join(label+' '+status[k] for k,label in jobs.items()),
            any(v!='调度完成' for v in status.values()))


JOB_JOURNAL = Path('/root/trading_system/logs/ai_tuner/ai-tuner-jobs.jsonl')
JOURNAL_JOBS = {'allocation_shadow': '10:05 影子分配', 'reduced_trial_daily': '10:15 日评估'}
JOB_FAILURE_STATUSES = {'error', 'missed', 'max_instances', 'queue_timeout', 'already_waiting'}


def journal_job_status(rows, now):
    """按持久任务回执判定昨日两项定时任务；缺记录时明确待核查而非推断未执行。"""
    target = (now - dt.timedelta(days=1)).date()
    seen = {job: set() for job in JOURNAL_JOBS}
    for row in rows:
        if not isinstance(row, dict):
            continue
        job = row.get('job_id')
        if job not in seen:
            continue
        slot = row.get('scheduled_utc')
        try:
            stamp = dt.datetime.fromisoformat(str(slot).replace('Z', '+00:00')).astimezone(TZ)
        except (TypeError, ValueError):
            continue
        if stamp.date() != target or stamp.hour != 10:
            continue
        status = row.get('status')
        if isinstance(status, str):
            seen[job].add(status)
    labels = []
    for job, label in JOURNAL_JOBS.items():
        statuses = seen[job]
        if statuses & JOB_FAILURE_STATUSES:
            state = '调度异常'
        elif 'completed' in statuses:
            state = '调度完成'
        elif 'submitted' in statuses:
            state = '缺结束记录'
        else:
            state = '回执缺失，待核查'
        labels.append(f'{label} {state}')
    return ('昨日' + '，'.join(labels), any(not item.endswith('调度完成') for item in labels))


def recovered_trial(root, now):
    import hashlib
    slot=(now.astimezone(TZ)-dt.timedelta(days=1)).replace(hour=0,minute=0,second=0,microsecond=0)
    day=slot.date().isoformat()
    try:
        record=json.loads((root/'recovery'/(day+'.json')).read_bytes())
        if (record.get('day')!=day or record.get('phase')!='done' or record.get('account')!='default'
                or record.get('strategy')!='btc_eth_aggressive' or type(record.get('attempt'))!=int
                or record['attempt'] not in (2,3)):
            return None
        target=root/'reports'/slot.astimezone(dt.timezone.utc).strftime('daily-%Y%m%dT%H%M%SZ')/'btc_eth_aggressive.json'
        raw=target.read_bytes()
        report=json.loads(raw)
        if (hashlib.sha256(raw).hexdigest()==record['report_sha256']
                and dt.datetime.fromisoformat(report['window_end'])==slot
                and dt.datetime.fromisoformat(report['window_start'])==slot-dt.timedelta(days=1)
                and re.fullmatch('[A-Z_]{2,40}',report['status'])):
            return report['status']
    except (KeyError,ValueError,TypeError,AttributeError,OSError):
        return None


def jobs_report(now, journal=JOB_JOURNAL):
    paths = [Path(journal)] + [Path(str(journal) + f'.{i}') for i in range(1, 4)]
    rows = []
    found = False
    for path in paths:
        try:
            with path.open(encoding='utf-8', errors='ignore') as stream:
                found = True
                for line in stream:
                    try:
                        item = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(item, dict):
                        rows.append(item)
        except OSError:
            continue
    if not found:
        return ('昨日' + '，'.join(f'{label} 回执缺失，待核查'
                                 for label in JOURNAL_JOBS.values()), True)
    note, warn = journal_job_status(rows, now)
    if journal == JOB_JOURNAL and warn:
        recovered = recovered_trial(Path(journal).parent / 'reduced_trial', now)
        if recovered:
            note += '。日评估补跑产物已核验，保留原调度异常。评估结果 '+recovered
    if journal == JOB_JOURNAL and '缺结束记录' in note:
        start = (now - dt.timedelta(days=1)).replace(hour=10,minute=5,second=0,microsecond=0)
        try:
            query = subprocess.run(['journalctl','-q','--no-pager','-o','cat',
                'CONTAINER_NAME=ai-tuner','--since','@'+str(int(start.timestamp())),
                '--until','@'+str(int(start.timestamp())+3600),
                '--grep','[Ss]cheduler has been shut down|[Ss]hutting down|调度器已停止',
                '-n','1'], capture_output=True, timeout=8)
            if query.returncode == 0 and query.stdout.strip():
                note += '。同期有退出记录，核对评估产物，禁止将提交当完成'
        except (OSError,subprocess.TimeoutExpired):
            note += '。退出记录核查失败'
    return note, warn


def risk_gaps(risk):
    """将超 5 分钟缺口拆分为已批准历史与新增/未恢复，避免混合计数。"""
    intervals = risk.get('gap_intervals')
    if not isinstance(intervals, list):
        total = int(risk.get('gaps') or 0)
        return total, 0, total
    accepted = set()
    raw_accepted = risk.get('accepted_gaps')
    if isinstance(raw_accepted, list):
        for item in raw_accepted:
            if isinstance(item, dict):
                try:
                    accepted.add((int(item['start_ms']), int(item['end_ms'])))
                except (KeyError, TypeError, ValueError):
                    continue
    total = approved = 0
    for item in intervals:
        if not isinstance(item, dict):
            continue
        total += 1
        try:
            pair = (int(item['start_ms']), int(item['end_ms']))
        except (KeyError, TypeError, ValueError):
            continue
        if pair in accepted:
            approved += 1
    return total, approved, total - approved


# 固定期望校验集合：核心标的 + XAUUSDT（生产 btc_eth schema 下 kline_xauusdt_{15m,1h,4h} 表）。
# 不纳入 1d：日周期写入时机特殊，按实际表结构避免误报；XAUUSDT 周期对齐核心标的 15m/1h/4h。
KLINE_SYMBOLS = ('BTCUSDT', 'ETHUSDT', 'BNBUSDT', 'SOLUSDT', 'XRPUSDT', 'XAUUSDT')
KLINE_INTERVALS = ('15m', '1h', '4h')
KLINE_INTERVAL_MS = {'15m': 900000, '1h': 3600000, '4h': 14400000}


def kline_freshness_sql():
    """构造只读 SQL：返回核心标的×周期最新时间、24h/7d 缺失根数与最长连续缺口。"""
    parts = []
    for symbol in KLINE_SYMBOLS:
        for interval in KLINE_INTERVALS:
            table = f'btc_eth.kline_{symbol.lower()}_{interval}'
            secs = KLINE_INTERVAL_MS[interval] // 1000
            expected_ts = (
                f"to_timestamp(floor(extract(epoch from clock_timestamp())/{secs})::bigint"
                f"*{secs}-{secs}) AT TIME ZONE 'UTC'"
            )
            start_7d = f"({expected_ts}) - interval '7 days' + interval '{secs} seconds'"
            start_24h = f"({expected_ts}) - interval '24 hours' + interval '{secs} seconds'"
            missing_cond = (
                f"NOT EXISTS (SELECT 1 FROM {table} t WHERE t.open_time = g)"
            )
            parts.append(
                f"SELECT '{symbol}' AS symbol, '{interval}' AS interval, "
                f"(SELECT floor(extract(epoch from (max(open_time) AT TIME ZONE 'UTC'))*1000)::bigint "
                f"FROM {table}) AS last_open_ms, "
                f"(SELECT count(*) FROM generate_series({start_24h}, {expected_ts}, "
                f"interval '{secs} seconds') g WHERE {missing_cond}) AS missing_24h, "
                f"(SELECT count(*) FROM generate_series({start_7d}, {expected_ts}, "
                f"interval '{secs} seconds') g WHERE {missing_cond}) AS missing_7d, "
                f"(SELECT COALESCE(max(cnt), 0) FROM ("
                f"SELECT count(*) AS cnt FROM ("
                f"SELECT g - (row_number() OVER (ORDER BY g) * interval '{secs} seconds') AS grp "
                f"FROM generate_series({start_7d}, {expected_ts}, interval '{secs} seconds') g "
                f"WHERE {missing_cond}"
                f") m GROUP BY grp) z) AS longest_gap_bars"
            )
    return (
        "BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;\n"
        "SET LOCAL statement_timeout='10s';\n"
        "SELECT json_build_object("
        "'now_ms', floor(extract(epoch from clock_timestamp())*1000)::bigint, "
        "'tables', (SELECT coalesce(json_agg(x), '[]'::json) FROM ("
        + ' UNION ALL '.join(parts)
        + ") x));\nROLLBACK;"
    )


def _parse_kline_count(value):
    """解析缺口计数字段。

    返回 (ok, value)：ok=True 时 value 为非负整数；
    字段缺失/None/非法类型（含布尔、不可转 int）/负数时 ok=False、value=None，
    调用方必须按「证据缺失」记为失败 issue，严禁当 0 通过。
    """
    if value is None or isinstance(value, bool):
        return False, None
    try:
        ivalue = int(value)
    except (TypeError, ValueError):
        return False, None
    if ivalue < 0:
        return False, None
    return True, ivalue


def assess_kline_freshness(now_ms, rows):
    """评估核心行情最新延迟与历史完整性，返回 (ok, 文本)。

    缺口计数字段（missing_24h/missing_7d/longest_gap_bars）缺字段、None 或非法类型
    均视为「证据缺失」并记为失败 issue，与「数值为 0」严格区分；last_open_ms 缺失同样失败。
    """
    if not isinstance(rows, list):
        return False, 'K 线行情新鲜度证据格式无效'
    by_pair = {}
    for item in rows:
        if isinstance(item, dict) and item.get('symbol') and item.get('interval'):
            try:
                latest = item.get('last_open_ms')
                entry = {'latest': None if latest is None else int(latest)}
            except (TypeError, ValueError):
                # last_open_ms 非法：按缺失处理（下游已当边界异常失败）
                entry = {'latest': None}
            for field in ('missing_24h', 'missing_7d', 'longest_gap_bars'):
                ok, val = _parse_kline_count(item.get(field))
                entry[field] = val if ok else None  # None = 证据缺失，不得当 0
            by_pair[(item['symbol'], item['interval'])] = entry
    issues = []
    total = 0
    total_missing_7d = 0
    max_gap = 0
    for symbol in KLINE_SYMBOLS:
        for interval in KLINE_INTERVALS:
            total += 1
            step = KLINE_INTERVAL_MS[interval]
            expected = int(now_ms) // step * step - step
            info = by_pair.get((symbol, interval))
            if info is None or info['latest'] is None or info['latest'] % step != 0 or info['latest'] > expected:
                issues.append(f'{symbol} {interval} 缺失或时间边界异常')
                continue
            lag = (expected - info['latest']) // step
            missing_evidence = [
                label for field, label in (
                    ('missing_24h', '24h缺口计数缺证'), ('missing_7d', '7d缺口计数缺证'),
                    ('longest_gap_bars', '最长连续缺口计数缺证'))
                if info[field] is None
            ]
            if missing_evidence:
                issues.append(f'{symbol} {interval} 证据缺失（{"、".join(missing_evidence)}），不得按 0 通过')
                continue
            missing_24h = info['missing_24h']
            missing_7d = info['missing_7d']
            longest = max(info['longest_gap_bars'], 0)
            total_missing_7d += missing_7d
            max_gap = max(max_gap, longest)
            if lag > 0 or missing_24h > 0 or missing_7d > 0 or longest > 0:
                issues.append(
                    f'{symbol} {interval} 最新落后{lag}根/24h缺{missing_24h}根/'
                    f'7d缺{missing_7d}根/最长连续{longest}根'
                )
    if not issues:
        return True, (
            f'核心行情完整：{total} 个核心标的×周期（15m/1h/4h，含 XAUUSDT）最新延迟 0 根，'
            f'最近24小时缺失 0 根，最近7天缺失 0 根，最长连续缺口 0 根。'
        )
    examples = '；'.join(issues[:5])
    more = f' 等共 {len(issues)} 项' if len(issues) > 5 else ''
    return False, (
        f'核心行情异常（影响 MCTPS 原版/激进版 BTC/ETH/BNB/SOL/XRP/XAUUSDT 的 15m/1h/4h 信号）：'
        f'{examples}{more}；7天合计仍待回补 {total_missing_7d} 根，最长连续缺口 {max_gap} 根。'
    )


def kline_reconcile_summary():
    """读取 K 线服务最近一次缺口对账摘要，返回 (ok, 文本)。

    fail-closed：查询失败、health 缺 reconcile 字段、或 failed 字段缺证/失败组 >0
    均判为不通过并给出明确 issue；仅当 failed==0 且证据完整时 ok=True。
    不再把缺证当成功，也不再丢弃 failed 数量。
    """
    try:
        cmd = ['docker', 'exec', 'trading_system-kline', 'python', '-c',
               "import json, requests; "
               "print(json.dumps(requests.get('http://localhost:8000/api/v1/health', timeout=5).json().get('reconcile')))"]
        result = subprocess.run(cmd, text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=8, check=True)
        data = json.loads(result.stdout.strip() or 'null')
    except Exception as err:  # noqa: BLE001 - 对账缺证按 fail-closed 记为失败
        return False, f'K 线缺口对账查询失败（{type(err).__name__}），无法确认回补状态'
    if not isinstance(data, dict) or not data:
        return False, 'K 线健康响应缺少 reconcile 对账字段，无法确认回补状态'
    # 证据完整性 fail-closed：目标集合解析必须明确健康（注册表读取失败不得静默按零失败通过）。
    if data.get('evidence_ok') is not True:
        detail = data.get('evidence_detail') or '未标记 evidence_ok=True'
        return False, (
            f'K 线对账目标证据不足（{str(detail)[:120]}）：注册表读取异常或无法确认目标集合，'
            '本轮不可确认回补状态'
        )
    required = {}
    for field in ('checked', 'backfilled', 'filled_bars', 'failed'):
        ok, value = _parse_kline_count(data.get(field))
        if not ok:
            if field == 'failed':
                return False, 'K 线对账缺少 failed 字段，无法确认是否存在回补失败组'
            return False, f'K 线对账证据不足：缺少或非法 {field} 字段，无法确认回补状态'
        required[field] = value
    checked, backfilled, filled_bars, failed = (
        required['checked'], required['backfilled'], required['filled_bars'], required['failed']
    )
    if checked <= 0:
        return False, 'K 线对账证据不足：检查总组数为 0，无法确认核心与动态标的已纳入对账'
    if backfilled > checked:
        return False, f'K 线对账证据异常：回补成功 {backfilled} 组大于检查 {checked} 组'

    core_ok, failed_core = _parse_kline_count(data.get('failed_core'))
    dynamic_ok, failed_dynamic = _parse_kline_count(data.get('failed_dynamic'))
    has_breakdown = any(k in data for k in ('failed_core', 'failed_dynamic', 'core_checked', 'dynamic_checked'))
    if has_breakdown:
        if not (core_ok and dynamic_ok):
            return False, 'K 线对账证据不足：核心/动态失败分解字段缺失或非法'
        if failed_core + failed_dynamic != failed:
            return False, (
                f'K 线对账证据异常：核心失败 {failed_core} + 动态失败 {failed_dynamic} '
                f'与失败总数 {failed} 不一致'
            )
    if core_ok and dynamic_ok and has_breakdown:
        # 固定业务标的（核心）与动态注册标的分别报告异常，避免混在一起无法判断影响面。
        core_checked_ok, core_checked = _parse_kline_count(data.get('core_checked'))
        dynamic_checked_ok, dynamic_checked = _parse_kline_count(data.get('dynamic_checked'))
        if not (core_checked_ok and dynamic_checked_ok):
            return False, 'K 线对账证据不足：核心/动态检查组数分解字段缺失或非法'
        if core_checked + dynamic_checked != checked:
            return False, 'K 线对账证据异常：核心/动态检查组数与检查总数不一致'
        text = (f"最近对账：检查 {checked} 组（核心标的 {core_checked} 组，"
                f"动态注册标的 {dynamic_checked} 组），回补成功 {backfilled} 组"
                f"（{filled_bars} 根）；核心标的失败 {failed_core} 组，"
                f"动态注册标的失败 {failed_dynamic} 组。")
        problems = []
        if failed_core:
            examples = data.get('core_failures') or []
            sample = f"（{'；'.join(str(x) for x in examples[:2])}）" if examples else ''
            problems.append(f'核心标的回补失败 {failed_core} 组{sample}')
        if failed_dynamic:
            examples = data.get('dynamic_failures') or []
            sample = f"（{'；'.join(str(x) for x in examples[:2])}）" if examples else ''
            problems.append(f'动态注册标的回补失败 {failed_dynamic} 组{sample}')
        if failed > 0 or failed_core + failed_dynamic > 0:
            detail = '；'.join(problems) or f'失败 {failed} 组'
            return False, f'{text} {detail}，需人工核对。'
        return True, text
    text = (f"最近对账：检查 {checked} 组，回补成功 {backfilled} 组"
            f"（{filled_bars} 根），失败 {failed} 组。")
    if failed > 0:
        return False, f'{text} 存在 {failed} 组回补失败，需人工核对。'
    return False, 'K 线对账证据不足：缺少核心/动态检查与失败组数分解'


def parse_kline_freshness_output(stdout):
    """解析 psql 输出（JSON 可能跨多行，且可能带有事务控制行）为 payload 字典。"""
    text = stdout or ''
    start = text.find('{')
    end = text.rfind('}')
    if start < 0 or end < start:
        raise ValueError('missing kline freshness json')
    return json.loads(text[start:end + 1])


def kline_freshness():
    """通过只读查询核验核心 K 线新鲜度与缺口对账；查询失败返回明确异常文本。

    新鲜度评估与对账摘要任一不通过，整体 ok 即为 False（对账失败组/缺证不得被核心行情成功掩盖）。
    """
    try:
        cmd = ['docker', 'exec', '-i', 'trading_system-postgres', 'sh', '-c',
               'psql -XqAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"']
        result = subprocess.run(cmd, input=kline_freshness_sql(), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=20, check=True)
        payload = parse_kline_freshness_output(result.stdout)
        fresh_ok, text = assess_kline_freshness(payload['now_ms'], payload['tables'])
        reconcile_ok, reconcile_text = kline_reconcile_summary()
        text = f'{text}\n{reconcile_text}'
        return fresh_ok and reconcile_ok, text
    except Exception as err:  # noqa: BLE001 - 巡检需要转为可读失败项而非中断
        return False, f'K 线行情新鲜度查询失败：{type(err).__name__}'


GRID_CUSTODY_STATE_DIR = Path('/root/trading_system/data/grid/.field122')
GRID_CUSTODY_LOCK_PATH = Path('/root/trading_system/data/grid/grid_execution.lock')
GRID_CUSTODY_RUN_DIR = Path('/run/grid-custody122')
GRID_CUSTODY_CONTAINERS = ('grid-custody-122', 'grid-watch-122')
GRID_CUSTODY_STALE_MS = 120000


def _lock_holder_count(lock_stat, proc_locks):
    """统计 /proc/locks 中与锁文件同设备同 inode 的 FLOCK 条目数。"""
    major, minor, inode = os.major(lock_stat.st_dev), os.minor(lock_stat.st_dev), lock_stat.st_ino
    count = 0
    try:
        lines = Path(proc_locks).read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        parts = line.split()
        if len(parts) < 7 or parts[1] != 'FLOCK':
            continue
        fields = parts[5].split(':')
        if len(fields) != 3:
            continue
        try:
            device_major, device_minor, lock_inode = int(fields[0], 16), int(fields[1], 16), int(fields[2])
        except ValueError:
            continue
        if (device_major, device_minor, lock_inode) == (major, minor, inode):
            count += 1
    return count


LIVE_GRID = Path('/opt/grid-live163')

def _live_grid():
    try:
        result = subprocess.run(
            ['/usr/bin/python3', '-IB', str(LIVE_GRID / 'runtime163.py'), 'report'],
            text=True, capture_output=True, timeout=25)
        text = result.stdout.strip()
        if result.returncode == 0 and text.startswith('网格正式五组件运行') and '\n' not in text:
            return True, text
    except (OSError, subprocess.TimeoutExpired):
        pass
    return False, '网格正式运行证据不完整，核查五组件、锁、用户流、权益、告警和通知投影'

def grid_custody(now=None, *, state_dir=GRID_CUSTODY_STATE_DIR,
                 lock_path=GRID_CUSTODY_LOCK_PATH, run_dir=GRID_CUSTODY_RUN_DIR,
                 proc_locks='/proc/locks'):
    """正式运行由独立宿主联检；保留未切换主机的旧留守检查。"""
    if state_dir == GRID_CUSTODY_STATE_DIR and LIVE_GRID.exists():
        return _live_grid()
    now = now or dt.datetime.now(TZ)
    now_ms = int(now.timestamp() * 1000)
    issues = []
    try:
        pre = json.loads((Path(state_dir) / 'pre.json').read_text())
        if not isinstance(pre, dict):
            raise ValueError('invalid pre')
    except (OSError, ValueError, TypeError):
        return False, '网格留守证据缺失：pre.json 不可读'
    for name in GRID_CUSTODY_CONTAINERS:
        try:
            result = subprocess.run(
                ['docker', 'inspect', '--format', '{{.State.Status}}', name],
                capture_output=True, text=True, timeout=10)
            status = result.stdout.strip() if result.returncode == 0 else 'missing'
        except (OSError, subprocess.SubprocessError):
            status = 'unavailable'
        if status != 'running':
            issues.append(f'{name} 未运行（{status}）')
    lock_path = Path(lock_path)
    try:
        lock_stat = lock_path.stat()
        if [lock_stat.st_dev, lock_stat.st_ino] != pre.get('lock'):
            issues.append('锁文件身份与冻结基线不一致')
        holder = _lock_holder_count(lock_stat, proc_locks)
        if holder != 1:
            issues.append(f'锁持有者数量异常（{holder if holder is not None else "未知"}）')
        with lock_path.open('rb') as stream:
            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
                issues.append('执行锁未被持有')
            except BlockingIOError:
                pass
    except OSError:
        issues.append('执行锁不可读')
    db_file = Path(pre.get('db') or '/root/trading_system/data/grid/grid_execution_classic_89160896.sqlite3')
    try:
        conn = sqlite3.connect(f'file:{db_file}?mode=ro', uri=True, timeout=10)
        try:
            if conn.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                issues.append('网格库完整性检查失败')
            row = conn.execute('SELECT state, lock_reason FROM engine_state WHERE id=1').fetchone()
            if not row or row[0] != 'LOCKED' or not row[1]:
                issues.append('网格引擎非 LOCKED')
            active_epochs = conn.execute(
                "SELECT COUNT(*) FROM grid_epoch WHERE status <> 'CLOSED'").fetchone()[0]
            if active_epochs:
                issues.append(f'存在活动网格轮次 {active_epochs}')
            stop_ms = pre.get('stopped_at_ms') or pre.get('at_ms')
            if type(stop_ms) is not int:
                issues.append('冻结基线缺少停止时间')
            else:
                new_decisions = conn.execute(
                    'SELECT COUNT(*) FROM decisions WHERE created_at_ms > ?', (stop_ms,)).fetchone()[0]
                if new_decisions:
                    issues.append(f'冻结后新增决策 {new_decisions}')
        finally:
            conn.close()
    except (sqlite3.Error, OSError, TypeError, ValueError):
        issues.append('网格库不可读或核验失败')
    try:
        gate = json.loads((Path(run_dir) / 'input/gate.json').read_text())
        beat = json.loads((Path(run_dir) / 'beat/beat.json').read_text())
        alarm = json.loads((Path(run_dir) / 'alarm/state.json').read_text())
        if not isinstance(gate, dict) or not isinstance(beat, dict) or not isinstance(alarm, dict):
            raise ValueError('invalid runtime state')
        if gate.get('session') and beat.get('session') != gate.get('session'):
            issues.append('心跳会话与 gate 不一致')
        beat_ms = beat.get('updated_at_ms')
        if (type(beat_ms) is not int or beat.get('status') != 'LOCKED_ONLY'
                or not -5000 <= now_ms - beat_ms <= GRID_CUSTODY_STALE_MS):
            issues.append('锁心跳过期或状态异常')
        alarm_ms = alarm.get('updated_at_ms')
        if (type(alarm_ms) is not int or alarm.get('status') != 'CUSTODY_OBSERVED'
                or not -5000 <= now_ms - alarm_ms <= GRID_CUSTODY_STALE_MS):
            issues.append('留守告警状态过期或非 CUSTODY_OBSERVED')
    except (OSError, ValueError, TypeError):
        issues.append('心跳/告警/gate 证据不可读')
    if issues:
        return False, '网格留守证据异常：' + '；'.join(issues)
    return True, ('网格留守正常：两容器运行，单锁持有，数据库 LOCKED 且无新增活动轮次/决策，'
                  '心跳与告警新鲜（CUSTODY_OBSERVED）。')


def collect():
    data={}
    for key,fn in [('db',database),('jobs',lambda:jobs_report(dt.datetime.now(TZ))),('facts',lambda:fact_report(int(dt.datetime.now(TZ).timestamp()*1000)))]:
        try:
            data[key]=fn()
        except Exception as err:
            print('read failure',key,type(err).__name__,file=sys.stderr)
    try:
        ok, text = grid_custody()
        data['grid_custody'] = (text, not ok)
    except Exception as err:
        print('read failure', 'grid_custody', type(err).__name__, file=sys.stderr)
    try:
        ok, text = kline_freshness()
        data['kline_freshness'] = (text, not ok)
    except Exception as err:
        print('read failure', 'kline_freshness', type(err).__name__, file=sys.stderr)
    return data

def policy(plan,policies,now):
    entries=plan.get('entries') or {}
    warnings=[]
    extra=set(entries)-set(NAMES)
    legacy_hrs=None
    previous=(now.date().replace(day=1)-dt.timedelta(days=1)).strftime('%Y-%m')
    waiting=(now.day==1 and (now.hour,now.minute)<(9,30)
             and plan.get('month')==previous and plan.get('state')=='active'
             and set(NAMES)<=set(entries) and now.strftime('%Y-%m')>='2027-01'
             and (not extra or (previous=='2026-12' and extra=={'hrs'}
                                 and Decimal(str(entries['hrs']))==Decimal('52.36'))))
    if waiting:
        warnings.append('09:30 首次结算待核验，下列仅为上月历史额度，不作为本月授权。')
        if extra:
            legacy_hrs=entries['hrs']
    if (str(plan.get('month'))==now.strftime('%Y-%m') and set(NAMES)<=set(entries)
            and extra=={'hrs'}):
        try:
            if Decimal(str(entries['hrs']))==Decimal('52.36'):
                legacy_hrs=entries['hrs']
        except (InvalidOperation,ValueError):
            pass
    if (not waiting and str(plan.get('month'))!=now.strftime('%Y-%m') or not set(NAMES)<=set(entries)
            or (extra and legacy_hrs is None)):
        warnings.append('待复核计划月份或策略范围')
    rows=[f"主账户计划 {plan.get('month','缺失')}，网格独立。额度与开仓许可分开核对。"]
    if plan.get('month')==now.strftime('%Y-%m') and plan['month']>='2027-01':
        if (plan.get('receipt_count')!=1 or plan.get('copies')!=1 or plan.get('entry_count')!=3
                or set(entries)!=set(NAMES)):
            warnings.append('结算回执、分配记录或三策略范围异常')
        else:
            try:
                amounts=sorted(Decimal(v) for v in plan['retired'])
                expected=Decimal('52.36') if plan['month']=='2027-01' else Decimal('0')
                if amounts!=[0,0,expected]:
                    raise ValueError()
                rows.append('本期结算回执 1 条。'+('HRS 52.36 USDT 已计入资金池一次。' if expected else '无退役额度重复计入。'))
            except (KeyError,TypeError,ValueError,InvalidOperation):
                warnings.append('退役额度计入次数或金额异常')
    for key,label in NAMES.items():
        item=policies.get(key)
        if not item or entries.get(key) is None:
            warnings.append(label+' 缺授权或额度')
        if not item:
            continue
        end=dt.datetime.fromisoformat(item['expires']).astimezone(TZ)
        if dt.datetime.fromisoformat(item['effective'])>now or end<=now:
            warnings.append(label+' 授权未生效或过期')
        elif end-now<=dt.timedelta(days=7):
            warnings.append(label+' 授权七日内到期')
        rows.append(f"{label} {entries.get(key,'缺失')} USDT，{item['mode']}，开仓上限 {item['cap']}，到期 {end:%m-%d %H:%M}，加仓{'允许' if item['add'] else '禁止'}，分配{'冻结' if item['frozen'] else '未冻结'}。")
    if legacy_hrs is not None:
        rows.append('当前账本含已批准 HRS 过渡旧账 52.36 USDT，禁止按旧规则回写。')
    elif 'hrs' in entries:
        rows.append('当前账本仍含 HRS，禁止按旧规则回写。')
    return '\n'.join(rows+warnings),bool(warnings)

def trading(entries,now,data):
    sections=[]
    def add(label,body,warn=False):
        sections.append((label,body,warn))
    def existing(key):
        row=entries.get(key,{})
        return (row.get('text') or '本日未取得报告',row.get('status')!='ok' and not
                (key=='profit' and row.get('status')=='skip' and row.get('summary')=='未触发'))
    risk,plan,policies,stats=data.get('db',({},{},{},{}))
    unknown=('证据缺失，待核查',True)
    jobs,job_warn=data.get('jobs',('调度证据缺失',True))
    if risk.get('last'):
        age=int(now.timestamp()*1000)-risk['last']
        dd='未知' if risk.get('dd') is None else f"{float(risk['dd']):.2%}"
        reasons='、'.join(risk.get('reasons') or []) or '未列出'
        if risk.get('mismatch') is not False:
            reasons+='，交易所快照与策略持仓币对不一致或无法核对'
        limit='未知' if risk.get('limit') is None else f"{float(risk['limit']):.2%}"
        gap_total,gap_approved,gap_new=risk_gaps(risk)
        add('主账户风险',f"{risk['status']}，采样回撤 {dd}，预算 {limit}。原因 {reasons}。\n24 小时 {risk['n']} 点，最长间隔 {(risk['gap'] or 0)/1000:.1f} 秒，超 5 分钟 {gap_total} 段（已批准历史 {gap_approved} 段，新增/未恢复 {gap_new} 段），最新点距今 {age//1000} 秒。",
            risk.get("mismatch") is not False or not 0<=age<=300000 or gap_new > 0 or not str(risk['status']).startswith('VERIFIED') or risk.get('dd') is None or risk['n']<2)
        add('AI Tuner 任务',f"{jobs}。\n风险轮次归因未就绪 {risk['blocked']}，读取超时 {risk['timeouts']}，请求预算阶段异常 {risk['budget']}（类别可能重叠）。进程资源见 07:30。",
            job_warn or risk['blocked'] or risk['timeouts'] or risk['budget'] or not 0<=age<=300000)
    else:
        add('主账户风险',*unknown)
        add('AI Tuner 任务',jobs+'。风险任务证据缺失',True)
    mt,mt_warn=existing('mtpcs')
    live,sep,shadow=mt.partition('\n\n')
    summary=entries.get('mtpcs',{}).get('summary','')
    if mt_warn and summary and all(x in ('方向影子研究数据有缺口','方向影子研究账含历史回放','影子数据有缺口') or x.startswith('影子账（') for x in summary.split('、')) and sep:
        mt_warn=False
    for label,keys in [('MCTPS 原版与激进版',('btc_eth','btc_eth_aggressive')),('新币做空',('new_coin',))]:
        lines=[]
        warn=False
        for key in keys:
            if key not in stats:
                lines.append(NAMES[key]+' 数据缺失')
                warn=True
                continue
            r=stats[key]
            lines.append(f"{NAMES[key]} 24 小时信号记录 {r['signals']}，FILLED 记录 {r['fills']}，未平仓 {r['positions']}，本地 OPEN 条件单 {r['orders']}。")
            if r['unprotected']:
                warn=True
                lines.append('有持仓但未匹配本地活动止损单，立即核对保护单。')
        if 'btc_eth' in keys:
            lines.append(live)
            warn=warn or mt_warn
            if mt_warn:lines.append(summary or '实盘归因待核实')
        add(label,'\n'.join(lines),warn)
    grid_text,grid_warn=data.get('grid_custody',('网格留守证据缺失，待核查',True))
    add('网格实盘与检查点',('网格交易已停用，当前仅留守监控。\n' if grid_text.startswith('网格留守正常') else '')+grid_text,grid_warn)
    add('K 线行情完整性',*data.get('kline_freshness',('K 线行情新鲜度证据缺失，待核查',True)))
    add('成交与收入采集',*data.get('facts',unknown))
    try:
        capital=policy(plan,policies,now)
    except (KeyError,TypeError,ValueError,InvalidOperation):
        capital=unknown
    add('月度资金与风控授权',*capital)
    profit,profit_warn=existing('profit')
    if 'PM 期末' in profit and '经典期初' in profit and '不计算' in profit:
        profit_warn=True
        profit+='\n核对两端权益原始凭据、审核清单及摘要绑定。缺证时不生成提取建议。'
    add('收益与利润提取',profit,profit_warn)
    alerts='、'.join(k for k,_,w in sections if w)
    msg=[f'【交易系统每日巡检汇总】{now:%Y-%m-%d %H:%M} 北京时间',
         '核心待核查项 '+(alerts or '未发现异常'),'统计来自本地交易账本，保护单覆盖需另行核验。']
    for i,(label,body,warn) in enumerate(sections,1):
        msg.append(f"\n\n━━━━━━━━━━ {i}/{len(sections)} {label} {'⚠' if warn else ''}\n{body}")
    msg.append('\n\n━━━━━━━━━━ 研究附录（不参与实盘放行）')
    msg.append('MCTPS 方向研究\n'+(shadow or '未取得独立影子明细'))
    for key in ('btc_xau','xau'):
        summary=entries.get(key,{}).get('summary','')
        if key=='btc_xau' and summary=='正常':
            summary='采集正常，收益和回撤是否达标见下文'
        body=existing(key)[0]
        if key=='xau' and ('行情注册已失效' in body or '行情注册缺失' in body):
            body+='\nXAUUSDT 按固定标的采集。动态注册状态单列，实时覆盖见核心行情，历史异常仍须核查。'
        msg.append(key.upper()+' '+summary+'\n'+body)
    return '\n'.join(msg)


def infrastructure(now,root=Path('/var/lib/trading-digest/outbox'),
                   receipt=Path('/backups/trading-platform/restored.json'),proc=Path('/proc')):
    """Only read precomputed retention results. Never start backup or send messages."""
    result=[]
    try:
        log=json.loads((root/'logs.json').read_text())
        stamp=dt.datetime.fromisoformat(log['generated_at'])
        if (log['key']!='logs' or stamp.tzinfo is None or stamp.astimezone(TZ).date()!=now.date()
                or not 0<=(now-stamp).total_seconds()<3600 or log['status'] not in ('ok','warn','error')):
            raise ValueError('stale')
        issues=[]
        for line in log['text'].splitlines():
            if line.startswith('- '):
                if line.startswith('- 方向影子研究 mtpcs-direction-shadow '):
                    continue
                issues.append(line[2:])
            if line.startswith(('journal:', '磁盘趋势','根分区')):
                result.append(('OK',line))
        if log['status']!='ok' and '\n- ' not in log['text']:
            raise ValueError('no details')
        result.extend(('ERROR',x) for x in dict.fromkeys(issues))
        if not issues:result.append(('OK','未发现其他日志留存异常'))
    except (OSError,ValueError,KeyError,TypeError,AttributeError):
        result.append(('ERROR','当日日志留存核验缺失或无效'))
    try:
        rec=json.loads(receipt.read_text())
        started=rec['manifest']['started']
        verified=rec['verified']
        age=(now.timestamp()-started)/3600
        if not (0<started<=verified<=now.timestamp() and rec['expired'] is False and age<36):
            raise ValueError('expired')
        today=dt.datetime.fromtimestamp(started,TZ).date()==now.date()
        result.append(('OK' if today else 'WARN',f'异机已验证恢复点距今 {age:.1f} 小时，'+
                       ('今日回执已到' if today else '今日待接收，复查 36 小时期限')))
    except (OSError,ValueError,KeyError,TypeError,OverflowError):
        result.append(('ERROR','异机恢复回执无效或超过 36 小时'))
    try:
        mem={l.split(':')[0]:int(l.split()[1]) for l in (proc/'meminfo').read_text().splitlines()}
        total=mem['SwapTotal']
        used=total-mem['SwapFree']
        pressure=float((proc/'pressure/memory').read_text().split('full avg10=')[1].split()[0])
        result.append(('WARN' if (total and used>=.9*total) or pressure>=1 else 'OK',
                       f"可用 {mem['MemAvailable']//1024} MiB，Swap {used//1024}/{total//1024} MiB，近十秒全部任务内存停顿 {pressure:.2f}%"))
    except (OSError,ValueError,KeyError,IndexError):
        result.append(('WARN','无法完整读取主机内存压力'))
    return result


def routed(line,container):
    """Only identified business events go to 07:35. Unknown errors stay visible."""
    try:
        data=json.loads(line)
    except (ValueError, TypeError):
        return False
    if not isinstance(data,dict):
        return False
    if container=='trading_system-execution-facts':
        return (set(data)=={'account_id','complete','deferred','error_type','observed_at_ms'}
                and data['account_id']=='default' and data['complete'] is False
                and data['deferred'] is True and data['error_type']=='RuntimeError'
                and type(data['observed_at_ms']) is int and data['observed_at_ms']>0)
    if container=='trading_system-mtpcs-direction-shadow':
        return (set(data)=={'error','cutoff_utc'} and isinstance(data['error'],str)
                and re.fullmatch(r'incomplete closed market snapshot at [0-9: -]{19} UTC',
                                 data['error']) is not None)
    return False


if __name__=='__main__':
    if sys.argv[1:]==['trim-cycles'] and os.environ.get('TRADING_PORTFOLIO')=='four-v1':
        sys.stdout.writelines(trim_cycles(sys.stdin))
        raise SystemExit(0)
    if sys.argv[1:2]==['route'] and len(sys.argv)==3 and os.environ.get('TRADING_PORTFOLIO')=='four-v1':
        for line in sys.stdin:
            if not routed(line,sys.argv[2]):
                print(line,end='')
        raise SystemExit(0)
    if sys.argv[1:]==['grid-custody'] and os.environ.get('TRADING_PORTFOLIO')=='four-v1':
        ok,text=grid_custody()
        print('OK' if ok else 'ERROR',text.replace('\t',' ').replace('\n',' '),sep='\t')
        raise SystemExit(0)
    if sys.argv[1:]==['kline-freshness'] and os.environ.get('TRADING_PORTFOLIO')=='four-v1':
        ok,text=kline_freshness()
        print('OK' if ok else 'ERROR',text.replace('\t',' ').replace('\n',' '),sep='\t')
        raise SystemExit(0)
    if sys.argv[1:]!=['host'] or os.environ.get('TRADING_PORTFOLIO')!='four-v1':
        raise SystemExit(2)
    for level,text in infrastructure(dt.datetime.now(TZ)):
        print(level,text.replace('\t',' ').replace('\n',' '),sep='\t')
