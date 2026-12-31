import datetime as dt
import json
import pytest
from ai_tuner.ops import morning_split as m, daily_digest as digest

now=dt.datetime(2026,12,18,7,35,tzinfo=m.TZ)
stamp=int(now.timestamp()*1000)
defer=dict(account_id='default',complete=False,deferred=True,error_type='RuntimeError',observed_at_ms=stamp-60000)

def test_daily_ownership(monkeypatch):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    rows={k:dict(text=k,status='ok',summary='') for k in ['logs','mtpcs','btc_xau','xau','profit','grid']}
    rows['logs']['text']='server-only'
    rows['mtpcs'].update(text='实盘\n\n影子缺口',status='warn',summary='方向影子研究数据有缺口')
    rows['grid']['text']='旧网格报告不应被采纳'
    rows['profit'].update(status='skip',summary='未触发')
    data=dict(db=({}, {}, {}, {k:dict(signals=0,fills=0,positions=0,orders=0,unprotected=0) for k in m.NAMES}),
              grid_custody=('网格留守正常：两容器运行，单锁持有。',False))
    body=digest.render(rows,now,evidence=data)
    core,appendix=body.split('研究附录')
    assert core.count('/9 ')==9 and 'server-only' not in body
    assert '影子缺口' in appendix and '影子缺口' not in core
    assert '旧网格报告不应被采纳' not in body
    assert 'MCTPS' not in core.splitlines()[1]
    assert '网格' not in core.splitlines()[1] and '利润提取' not in core.splitlines()[1]
    assert '网格留守正常' in core and '网格交易已停用' in core
    assert '证据缺失' in core and '未发现异常' not in core
    data['grid_custody']=('网格留守证据异常：执行锁未被持有',True)
    assert '网格实盘与检查点' in digest.render(rows,now,evidence=data).splitlines()[1]
    rows['xau']['text']='研究'*21000
    msgs=digest.build_messages(rows,now,evidence=data)
    assert len(msgs)>1 and all(digest.payload_bytes(x)<=digest.MAX_PAYLOAD_BYTES for x in msgs)

def test_host_retention_and_backup(tmp_path):
    receipt=tmp_path/'ack'
    logs=tmp_path/'logs.json'
    logs.write_text(json.dumps(dict(key='logs',generated_at=now.isoformat(),status='error',
                                   text='日志\n- 方向影子研究 mtpcs-direction-shadow 未就绪\n- 留存不足')))
    receipt.write_text(json.dumps(dict(manifest=dict(started=now.timestamp()-86400),verified=now.timestamp()-300,expired=False)))
    (tmp_path/'pressure').mkdir()
    (tmp_path/'pressure/memory').write_text('full avg10=0.00 avg60=0.00')
    (tmp_path/'meminfo').write_text('MemAvailable: 1500000 kB\nSwapTotal: 1000 kB\nSwapFree: 10 kB')
    rows=m.infrastructure(now,tmp_path,receipt,tmp_path)
    assert ('ERROR','留存不足') in rows and '方向影子' not in str(rows)
    assert any(k=='WARN' and '待接收' in t for k,t in rows)
    assert any(k=='WARN' and 'Swap' in t for k,t in rows)
    rows=m.infrastructure(now+dt.timedelta(hours=13),tmp_path,receipt,tmp_path)
    assert sum(k=='ERROR' for k,_ in rows)==2

def test_cycle_recovery_and_routing():
    c='trading_system-execution-facts'
    assert m.routed(json.dumps(defer),c)
    assert not m.routed(json.dumps(dict(defer,detail='unknown')),c)
    assert not m.routed(json.dumps(defer),'unrelated')
    assert not m.routed('ERROR unknown',c)
    ok=dict(account_id='default',complete=True,attempts=[],observed_at_ms=stamp-2000,common_covered_until_ms=stamp-3000,target_ms=stamp-3000)
    text,w=m.cycles(map(json.dumps,[defer,dict(defer,observed_at_ms=stamp-30000),ok]),stamp)
    assert w and '最长连续 2' in text and '末尾未恢复 0' in text
    text,w=m.cycles([json.dumps(dict(ok,attempts=[dict(error_count=1)]))],stamp)
    assert w and '末尾未恢复 1' in text
    with pytest.raises(ValueError):
        m.cycles([],stamp)

def test_policy_reminder():
    plan=dict(month='2026-12',entries={k:'21' for k in m.NAMES})
    item=dict(mode='capped',expires=(now+dt.timedelta(days=7)).isoformat(),
              effective=now.isoformat(),cap=5,add=False,frozen=True)
    policies={k:item for k in m.NAMES}
    body,w=m.policy(plan,policies,now)
    assert w and body.count('七日内到期')==3 and '加仓禁止' in body
    item['expires']=now.isoformat()
    assert '过期' in m.policy(plan,policies,now)[0]
    item['expires']=(now+dt.timedelta(days=8)).isoformat()
    assert not m.policy(plan,policies,now)[1]
    plan['entries']['hrs']='52.36'
    body,warn=m.policy(plan,policies,now)
    assert not warn and 'HRS 过渡旧账 52.36' in body
    plan['entries']['hrs']='52.37'
    assert m.policy(plan,policies,now)[1]

def test_scheduler_no_registration_as_success():
    text,w=m.job_status(['Added job "缩量试跑日巡检"', 'Running job "EvidenceJobs.run_allocation_shadow (trigger)'])
    assert w and '缺结束' in text and '缺执行' in text
    assert not m.job_status(['Job "缩量试跑日巡检 (trigger)" executed successfully',
                             'Job "EvidenceJobs.run_allocation_shadow (trigger)" executed successfully'])[1]

def test_journal_receipts_survive_container_recreate(tmp_path):
    target=now-dt.timedelta(days=1)
    slots=[('allocation_shadow',target.replace(hour=10,minute=5).isoformat()),
           ('reduced_trial_daily',target.replace(hour=10,minute=15).isoformat())]
    lines=[]
    for job,slot in slots:
        lines.append(json.dumps(dict(job_id=job,scheduled_utc=slot,observed_utc=slot,
                                     status='submitted',generation='g')))
        lines.append(json.dumps(dict(job_id=job,scheduled_utc=slot,observed_utc=slot,
                                     status='completed',generation='g')))
    path=tmp_path/'ai-tuner-jobs.jsonl'
    path.write_text('\n'.join(lines)+'\n')
    text,warn=m.jobs_report(now,journal=path)
    assert not warn and text.count('调度完成')==2
    lines.append(json.dumps(dict(job_id='allocation_shadow',scheduled_utc=slots[0][1],
                                 observed_utc=slots[0][1],status='error',generation='g')))
    path.write_text('\n'.join(lines)+'\n')
    text,warn=m.jobs_report(now,journal=path)
    assert warn and '调度异常' in text
    assert m.jobs_report(now,journal=tmp_path/'missing.jsonl')[1]

def test_risk_gaps_split_accepted_and_new():
    risk={'gaps':3,'gap_intervals':[
        {'start_ms':1,'end_ms':2},{'start_ms':3,'end_ms':4},{'start_ms':5,'end_ms':6}],
        'accepted_gaps':[{'start_ms':1,'end_ms':2},{'start_ms':3,'end_ms':4}]}
    assert m.risk_gaps(risk)==(3,2,1)
    assert m.risk_gaps({'gaps':2})==(2,0,2)

def test_grid_custody_requires_single_held_lock_and_fresh_evidence(tmp_path,monkeypatch):
    import os, sqlite3, fcntl, subprocess
    state=tmp_path/'state'; state.mkdir()
    run=tmp_path/'run'; (run/'input').mkdir(parents=True); (run/'beat').mkdir(); (run/'alarm').mkdir()
    db=tmp_path/'grid.sqlite3'
    conn=sqlite3.connect(db)
    conn.executescript('CREATE TABLE engine_state(id INTEGER PRIMARY KEY,state TEXT,lock_reason TEXT);'
                       'CREATE TABLE grid_epoch(status TEXT);'
                       'CREATE TABLE decisions(decision_id INTEGER PRIMARY KEY,created_at_ms INTEGER);')
    conn.execute("INSERT INTO engine_state VALUES(1,'LOCKED','field122')")
    conn.execute("INSERT INTO grid_epoch VALUES('CLOSED')")
    conn.execute("INSERT INTO decisions VALUES(1,10)")
    conn.commit(); conn.close()
    lock=tmp_path/'grid.lock'; lock.write_bytes(b'x')
    stat=lock.stat()
    stamp=int(now.timestamp()*1000)
    (state/'pre.json').write_text(json.dumps({'db':str(db),'lock':[stat.st_dev,stat.st_ino],
                                              'stopped_at_ms':100,'at_ms':90}))
    (run/'input/gate.json').write_text(json.dumps({'session':'s1'}))
    (run/'beat/beat.json').write_text(json.dumps({'session':'s1','status':'LOCKED_ONLY',
                                                  'updated_at_ms':stamp-1000}))
    (run/'alarm/state.json').write_text(json.dumps({'status':'CUSTODY_OBSERVED',
                                                    'updated_at_ms':stamp-1000}))
    proc=tmp_path/'locks'
    proc.write_text(f"1: FLOCK  ADVISORY  WRITE 123 {os.major(stat.st_dev):02x}:"
                    f"{os.minor(stat.st_dev):02x}:{stat.st_ino} 0 EOF\n")
    class FakeSubprocess:
        SubprocessError=subprocess.SubprocessError
        @staticmethod
        def run(*a,**k): return subprocess.CompletedProcess(a[0],0,'running\n','')
    monkeypatch.setattr(m,'subprocess',FakeSubprocess)
    held=lock.open('rb'); fcntl.flock(held.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    try:
        ok,text=m.grid_custody(now,state_dir=state,lock_path=lock,run_dir=run,proc_locks=proc)
        assert ok and '网格留守正常' in text
        (run/'alarm/state.json').write_text(json.dumps({'status':'ACTIVE','updated_at_ms':stamp}))
        ok,text=m.grid_custody(now,state_dir=state,lock_path=lock,run_dir=run,proc_locks=proc)
        assert not ok and 'CUSTODY_OBSERVED' in text
    finally:
        fcntl.flock(held.fileno(),fcntl.LOCK_UN); held.close()

def test_only_verified_success_filtered():
    row=dict(account_id='default',account_mode='classic',attempts=[dict(complete=True,error_count=0)],
             collector_recovery_sha256='a',common_covered_until_ms=stamp,complete=True,
             cycle_duration_ms=1,observed_at_ms=stamp,required_symbols=[],
             streams=[dict(covered_until_ms=stamp,lag_ms=0,income_type='fees',symbol='BTCUSDT')],
             target_ms=stamp,uid_sha256='b')
    other=[json.dumps(x) for x in (defer,dict(row,exception='error'),dict(row,complete=False),
                                    dict(row,attempts=[dict(complete=True,error_count=1)]),
                                    dict(row,streams=[dict(error_type='unknown')]))]
    assert list(m.trim_cycles([json.dumps(row),*other]))==other


def test_shadow_only_routes_known_history():
    line=json.dumps(dict(error='incomplete closed market snapshot at 2026-12-10 00:00:00 UTC',
                         cutoff_utc='2026-12-18T01:00:00'))
    assert m.routed(line,'trading_system-mtpcs-direction-shadow')
    assert not m.routed(line,'ai-tuner')
    assert not m.routed('{"error":"unhandled"}','trading_system-mtpcs-direction-shadow')

def test_kline_freshness_assessment(monkeypatch):
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    now_ms=1798622400000  # 2026-12-30 17:20:00 UTC，15m/1h/4h 均落在边界后
    rows=[]
    for symbol in m.KLINE_SYMBOLS:
        for interval,step in m.KLINE_INTERVAL_MS.items():
            expected=now_ms//step*step-step
            rows.append(dict(symbol=symbol,interval=interval,last_open_ms=expected,
                             missing_24h=0,missing_7d=0,longest_gap_bars=0))
    ok,text=m.assess_kline_freshness(now_ms,rows)
    assert ok and '完整' in text and '最近7天缺失 0 根' in text
    stale=[dict(r) for r in rows]
    stale[0]['last_open_ms']-=m.KLINE_INTERVAL_MS[stale[0]['interval']]*100
    ok,text=m.assess_kline_freshness(now_ms,stale)
    assert not ok and '落后100根' in text
    gap=[dict(r) for r in rows]
    gap[0].update(missing_24h=109,missing_7d=110,longest_gap_bars=109)
    ok,text=m.assess_kline_freshness(now_ms,gap)
    assert not ok and '24h缺109根' in text and '7d缺110根' in text and '仍待回补 110 根' in text
    missing=[r for r in rows if r['symbol']!='XRPUSDT']
    ok,text=m.assess_kline_freshness(now_ms,missing)
    assert not ok and '缺失或时间边界异常' in text
    sql=m.kline_freshness_sql()
    assert sql.count('AS symbol,')==18  # 6 标的（含 XAUUSDT）× 3 周期
    assert 'btc_eth.kline_btcusdt_15m' in sql
    assert 'btc_eth.kline_xauusdt_15m' in sql
    assert 'btc_eth.kline_xauusdt_1h' in sql and 'btc_eth.kline_xauusdt_4h' in sql
    assert 'missing_24h' in sql and 'missing_7d' in sql and 'longest_gap_bars' in sql
    multiline = 'BEGIN\n{\n "now_ms": 1,\n "tables": [\n  {"symbol":"BTCUSDT","interval":"15m","last_open_ms":1}\n ]\n}\nROLLBACK\n'
    parsed = m.parse_kline_freshness_output(multiline)
    assert parsed['now_ms'] == 1 and parsed['tables'][0]['symbol'] == 'BTCUSDT'
    # 日报固定展示「K 线行情完整性」章节且过期时为告警
    rows_report={k:dict(text=k,status='ok',summary='') for k in ['logs','mtpcs','btc_xau','xau','profit','grid']}
    rows_report['logs']['text']='server-only'
    data=dict(db=({}, {}, {}, {k:dict(signals=0,fills=0,positions=0,orders=0,unprotected=0) for k in m.NAMES}),
              grid_custody=('网格留守正常：两容器运行，单锁持有。',False),
              kline_freshness=('K 线行情过期或缺失：BTCUSDT 15m 落后 100 根',True))
    body=digest.render(rows_report,now,evidence=data)
    assert 'K 线行情完整性' in body and '落后 100 根' in body


def _full_rows(now_ms):
    """生成全部固定期望（含 XAUUSDT）的健康行。"""
    rows=[]
    for symbol in m.KLINE_SYMBOLS:
        for interval,step in m.KLINE_INTERVAL_MS.items():
            expected=now_ms//step*step-step
            rows.append(dict(symbol=symbol,interval=interval,last_open_ms=expected,
                             missing_24h=0,missing_7d=0,longest_gap_bars=0))
    return rows


def test_kline_freshness_missing_evidence_is_not_zero(monkeypatch):
    """08a：缺口计数字段缺字段/None/非法类型记为证据缺失并失败，不得当 0 通过。"""
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    now_ms=1798622400000
    rows=_full_rows(now_ms)
    ok,text=m.assess_kline_freshness(now_ms,rows)
    assert ok and '完整' in text and '含 XAUUSDT' in text
    # 缺字段 missing_24h
    r=dict(rows[0]); del r['missing_24h']
    ok,text=m.assess_kline_freshness(now_ms,[r,*rows[1:]])
    assert not ok and '证据缺失' in text and '24h缺口计数缺证' in text
    # None
    r=dict(rows[0],missing_24h=None)
    ok,text=m.assess_kline_freshness(now_ms,[r,*rows[1:]])
    assert not ok and '24h缺口计数缺证' in text
    # 非法类型（字符串/布尔）
    r=dict(rows[0],longest_gap_bars='oops')
    ok,text=m.assess_kline_freshness(now_ms,[r,*rows[1:]])
    assert not ok and '最长连续缺口计数缺证' in text
    r=dict(rows[0],missing_7d=True)
    ok,text=m.assess_kline_freshness(now_ms,[r,*rows[1:]])
    assert not ok and '7d缺口计数缺证' in text
    # last_open_ms 缺失仍失败
    r=dict(rows[0]); del r['last_open_ms']
    ok,text=m.assess_kline_freshness(now_ms,[r,*rows[1:]])
    assert not ok and '缺失或时间边界异常' in text
    # 负数视为证据缺失（不得当有效计数通过）
    r=dict(rows[0],missing_24h=-1)
    ok,text=m.assess_kline_freshness(now_ms,[r,*rows[1:]])
    assert not ok and '24h缺口计数缺证' in text
    r=dict(rows[0],missing_7d=-5)
    ok,text=m.assess_kline_freshness(now_ms,[r,*rows[1:]])
    assert not ok and '7d缺口计数缺证' in text
    r=dict(rows[0],longest_gap_bars=-3)
    ok,text=m.assess_kline_freshness(now_ms,[r,*rows[1:]])
    assert not ok and '最长连续缺口计数缺证' in text


def test_kline_reconcile_failed_or_missing_evidence_blocks_success(monkeypatch):
    """08b：对账 failed>0 或缺证/查询失败必须使整体不通过。"""
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')

    def fake_cmd(payload):
        import subprocess
        return subprocess.CompletedProcess(['docker'],0,payload,'')

    now_ms=1798622400000
    rows=_full_rows(now_ms)
    psql_out=json.dumps(dict(now_ms=now_ms,tables=rows))

    # 场景 1：对账失败组 >0，即便新鲜度完整也必须失败
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k: fake_cmd(json.dumps(dict(checked=10,backfilled=7,filled_bars=50,failed=3,evidence_ok=True))) if 'reconcile' in str(a) else fake_cmd(psql_out))
    ok,text=m.kline_freshness()
    assert not ok and '失败 3 组' in text and '回补失败' in text
    # 直接核对 reconcile 返回签名
    rok,rtext=m.kline_reconcile_summary()
    assert not rok and '失败 3 组' in rtext

    # 场景 2：对账查询抛错（缺证），必须失败且明确无法确认
    def boom(*a,**k):
        if 'reconcile' in str(a):
            raise m.subprocess.TimeoutExpired('docker',8)
        return fake_cmd(psql_out)
    monkeypatch.setattr(m.subprocess,'run',boom)
    ok,text=m.kline_freshness()
    assert not ok and '对账查询失败' in text and '无法确认' in text

    # 场景 3：health 缺 reconcile 字段（返回 null/非 dict）
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k: fake_cmd('null') if 'reconcile' in str(a) else fake_cmd(psql_out))
    rok,rtext=m.kline_reconcile_summary()
    assert not rok and '缺少 reconcile' in rtext

    # 场景 4：failed 字段缺证（dict 但无 failed key）
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k: fake_cmd(json.dumps(dict(checked=10,backfilled=7,filled_bars=50,evidence_ok=True))) if 'reconcile' in str(a) else fake_cmd(psql_out))
    rok,rtext=m.kline_reconcile_summary()
    assert not rok and '缺少 failed 字段' in rtext

    # 场景 4b：只返回 failed=0、缺少 checked 总数 → 证据不足必须失败（复审反例）
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k: fake_cmd(json.dumps(dict(failed=0,evidence_ok=True))) if 'reconcile' in str(a) else fake_cmd(psql_out))
    rok,rtext=m.kline_reconcile_summary()
    assert not rok and '缺少或非法 checked 字段' in rtext

    # 场景 4c：注册表读取失败 evidence_ok=False（即使计数全 0）→ 必须失败告警
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k: fake_cmd(json.dumps(dict(checked=10,backfilled=10,filled_bars=80,failed=0,evidence_ok=False,evidence_detail='RuntimeError: db down'))) if 'reconcile' in str(a) else fake_cmd(psql_out))
    rok,rtext=m.kline_reconcile_summary()
    assert not rok and '证据不足' in rtext and 'db down' in rtext

    # 缺少检查和失败分解，不能把 0 当完整成功。
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k: fake_cmd(json.dumps(dict(checked=10,backfilled=10,filled_bars=80,failed=0,evidence_ok=True))) if 'reconcile' in str(a) else fake_cmd(psql_out))
    assert not m.kline_reconcile_summary()[0]
    full = dict(checked=10, backfilled=10, filled_bars=80, failed=0, evidence_ok=True,
                core_checked=8, dynamic_checked=2, failed_core=0, failed_dynamic=0)
    monkeypatch.setattr(m.subprocess,'run',lambda *a,**k: fake_cmd(json.dumps(full)) if 'reconcile' in str(a) else fake_cmd(psql_out))
    ok,text=m.kline_freshness()
    assert ok and '完整' in text and '失败 0 组' in text


def test_kline_freshness_xauusdt_missing_explicit_failure(monkeypatch):
    """09：XAUUSDT 从固定期望中缺失（任一周期）必须显式报失败。"""
    monkeypatch.setenv('TRADING_PORTFOLIO','four-v1')
    now_ms=1798622400000
    rows=[r for r in _full_rows(now_ms) if r['symbol']!='XAUUSDT']
    ok,text=m.assess_kline_freshness(now_ms,rows)
    assert not ok and 'XAUUSDT' in text and '缺失或时间边界异常' in text


def test_live_report_requires_complete_proof(monkeypatch,tmp_path):
    from types import SimpleNamespace
    from ai_tuner.ops import morning_split as m
    monkeypatch.setattr(m,'LIVE_GRID',tmp_path)
    for rc,text,ok in [(0,'网格正式五组件运行，等待合格信号。',True),
                       (0,'网格留守正常',False),(1,'网格正式五组件运行',False),(0,'',False)]:
        monkeypatch.setattr(m.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=rc,stdout=text))
        assert m.grid_custody()[0] is ok
