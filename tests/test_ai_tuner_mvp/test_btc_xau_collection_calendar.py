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
