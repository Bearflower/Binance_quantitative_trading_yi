"""Four-strategy morning reports. Read-only collectors, no webhook or order client."""
import datetime as dt
import json
import os
import re
from pathlib import Path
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
 'blocked',count(*) FILTER(WHERE p->'income_attribution'->>'ready' IS DISTINCT FROM 'true'),
 'timeouts',count(*) FILTER(WHERE p->'income_attribution'->>'reason'='classic_attribution_read_timeout'),
 'budget',count(*) FILTER(WHERE p->'income_attribution'->>'stage'='request_budget'),
 'status',(SELECT p->>'status' FROM last_point),
 'reasons',(SELECT p->'reasons' FROM last_point),
 'dd',(SELECT p->>'max_drawdown_ratio' FROM last_point),
 'limit',(SELECT p->>'limit_ratio' FROM last_point)) FROM day;
SELECT json_build_object('month',month,'state',status,'entries',
 (SELECT json_object_agg(x->>'strategy_id',x->>'allocated_amount') FROM jsonb_array_elements(entries::jsonb) x))
 FROM public.capital_allocation WHERE status='active' ORDER BY id DESC LIMIT 1;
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
    cmd=['timeout','35','docker','logs','--since',str(now//1000-86400),
         '--until',str(now//1000),'trading_system-execution-facts']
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


def jobs_report(now):
    start=(now-dt.timedelta(days=1)).replace(hour=10,minute=0,second=0,microsecond=0)
    cmd=['timeout','20','docker','logs','--since',str(int(start.timestamp())),
         '--until',str(int(start.timestamp())+5400),'ai-tuner']
    with subprocess.Popen(cmd,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True) as p:
        result=job_status(p.stdout)
        if p.wait()!=0:
            raise ValueError('scheduler query failed')
        return result


def collect():
    data={}
    for key,fn in [('db',database),('jobs',lambda:jobs_report(dt.datetime.now(TZ))),('facts',lambda:fact_report(int(dt.datetime.now(TZ).timestamp()*1000)))]:
        try:
            data[key]=fn()
        except Exception as err:
            print('read failure',key,type(err).__name__,file=sys.stderr)
    return data

def policy(plan,policies,now):
    entries=plan.get('entries') or {}
    warnings=[]
    if str(plan.get('month'))!=now.strftime('%Y-%m') or set(entries)!=set(NAMES):
        warnings.append('待复核计划月份或策略范围')
    rows=[f"主账户计划 {plan.get('month','缺失')}，网格独立。额度与开仓许可分开核对。"]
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
    if 'hrs' in entries:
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
        add('主账户风险',f"{risk['status']}，采样回撤 {dd}，预算 {limit}。原因 {reasons}。\n24 小时 {risk['n']} 点，最长间隔 {(risk['gap'] or 0)/1000:.1f} 秒，超 5 分钟 {risk['gaps']} 段，最新点距今 {age//1000} 秒。",
            risk.get("mismatch") is not False or not 0<=age<=300000 or risk['gaps'] or not str(risk['status']).startswith('VERIFIED') or risk.get('dd') is None or risk['n']<2)
        add('AI Tuner 任务',f"{jobs}。\n风险轮次归因未就绪 {risk['blocked']}，读取超时 {risk['timeouts']}，请求预算阶段异常 {risk['budget']}。进程资源见 07:30。",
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
    grid,gw=existing('grid')
    eligible='72小时队列资格：通过' in grid
    if not eligible:
        grid=grid.replace('异常：无','实时服务异常：无（72 小时连续性未验收）')
    add('网格实盘与检查点',grid,gw or not eligible)
    add('成交与收入采集',*data.get('facts',unknown))
    try:
        capital=policy(plan,policies,now)
    except (KeyError,TypeError,ValueError):
        capital=unknown
    add('月度资金与风控授权',*capital)
    add('收益与利润提取',*existing('profit'))
    alerts='、'.join(k for k,_,w in sections if w)
    msg=[f'【交易系统每日巡检汇总】{now:%Y-%m-%d %H:%M} 北京时间',
         '核心待核查项 '+(alerts or '未发现异常'),'统计来自本地交易账本，保护单覆盖需另行核验。']
    for i,(label,body,warn) in enumerate(sections,1):
        msg.append(f"\n\n━━━━━━━━━━ {i}/8 {label} {'⚠' if warn else ''}\n{body}")
    msg.append('\n\n━━━━━━━━━━ 研究附录（不参与实盘放行）')
    msg.append('MCTPS 方向研究\n'+(shadow or '未取得独立影子明细'))
    for key in ('btc_xau','xau'):
        msg.append(key.upper()+' '+entries.get(key,{}).get('summary','')+'\n'+existing(key)[0])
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
    if sys.argv[1:]!=['host'] or os.environ.get('TRADING_PORTFOLIO')!='four-v1':
        raise SystemExit(2)
    for level,text in infrastructure(dt.datetime.now(TZ)):
        print(level,text.replace('\t',' ').replace('\n',' '),sep='\t')
