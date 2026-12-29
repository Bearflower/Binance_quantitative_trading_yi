"""冻结周末不应显示成尚未启动，也不得掩盖交易日缺报价。"""
from datetime import datetime,timezone
import json,os,sqlite3
from types import SimpleNamespace
from ai_tuner.ops import btc_xau_inspection as module


def state(tmp_path,monkeypatch,now):
 monkeypatch.setattr(module.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0))
 (tmp_path/'report.json').write_text('{}');os.utime(tmp_path/'report.json',(now,now))
 with sqlite3.connect(tmp_path/'shadow.sqlite')as db:
  db.executescript('CREATE TABLE meta(k TEXT,v TEXT);CREATE TABLE observations(slot INTEGER,observed INTEGER);CREATE TABLE incidents(ts INTEGER)')
  db.execute('INSERT INTO meta VALUES(?,?)',('startup_probe',json.dumps({'ts':datetime(2026,11,18,tzinfo=timezone.utc).timestamp()})))
 return dict(start='2026-11-18T00:00:00+00:00',weeks=8,entry_grace=60,min_spot_coverage=.85)


def test_weekend_without_due_hours_is_explicit_market_closure(tmp_path,monkeypatch):
 now=datetime(2026,12,6,0,18,tzinfo=timezone.utc).timestamp();rules=state(tmp_path,monkeypatch,now)
 label=module.collection(tmp_path,rules,now)
 assert '休市' in label and '等待有效小时'not in label
 assert '0/0'in label


def test_open_market_without_quotes_still_alerts(tmp_path,monkeypatch):
 now=datetime(2026,12,4,12,tzinfo=timezone.utc).timestamp();rules=state(tmp_path,monkeypatch,now)
 assert module.collection(tmp_path,rules,now).startswith('异常，最近一个预期小时缺报价')


def test_execution_window_distinguishes_history_and_unsettled(tmp_path):
    now = 1800000000
    with sqlite3.connect(tmp_path / 'shadow.sqlite') as db:
        db.executescript('CREATE TABLE decisions(slot INTEGER, decided INTEGER, status TEXT);'
                         'CREATE TABLE fills(slot INTEGER, exited INTEGER);')
        db.executemany('INSERT INTO decisions VALUES(?,?,?)', [
            (now-120000, now-119900, 'data_error'), (now-90000, now-1000, 'expired'),
            (now-50000, now-49900, 'ok'), (now-20000, now-19900, 'ok'), (now-500, now-450, 'ok')])
        db.executemany('INSERT INTO fills VALUES(?,?)', [
            (now-120000, now-100000), (now-50000, now-30000),
            (now-20000, now-5600), (now-500, None)])
    assert module.recent_execution(tmp_path, {'hold_hours': 4, 'entry_grace': 240}, now) == (1, 1)


def test_recent_execution_alert_keeps_priority():
    assert module.report_status('采集 正常', (0, 0))[0] == 'ok'
    assert module.report_status('采集 正常', (1, 0))[0] == 'warn'
    assert module.report_status('采集 异常', (1, 1))[0] == 'error'
