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
    rows['grid']['text']='异常：无\n72小时队列资格：未通过'
    rows['profit'].update(status='skip',summary='未触发')
    data=dict(db=({}, {}, {}, {k:dict(signals=0,fills=0,positions=0,orders=0,unprotected=0) for k in m.NAMES}))
    body=digest.render(rows,now,evidence=data)
    core,appendix=body.split('研究附录')
    assert core.count('/8 ')==8 and 'server-only' not in body
    assert '影子缺口' in appendix and '影子缺口' not in core
    assert 'MCTPS' not in core.splitlines()[1]
    assert '网格' in core.splitlines()[1] and '利润提取' not in core.splitlines()[1]
    assert '证据缺失' in core and '未发现异常' not in core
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
    assert m.policy(plan,policies,now)[1]

def test_scheduler_no_registration_as_success():
    text,w=m.job_status(['Added job "缩量试跑日巡检"', 'Running job "EvidenceJobs.run_allocation_shadow (trigger)'])
    assert w and '缺结束' in text and '缺执行' in text
    assert not m.job_status(['Job "缩量试跑日巡检 (trigger)" executed successfully',
                             'Job "EvidenceJobs.run_allocation_shadow (trigger)" executed successfully'])[1]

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
