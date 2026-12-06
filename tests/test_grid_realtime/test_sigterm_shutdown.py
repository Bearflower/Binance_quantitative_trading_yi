"""真实 SIGTERM 必须关闭队列审计，不能伪造历史停止记录。"""
import asyncio
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import pytest
from strategies.grid.realtime import main as module

@pytest.mark.skipif(sys.platform=='win32',reason='生产使用 Unix 信号')
def test_sigterm_runs_real_queue_audit_finalizer(tmp_path):
 assert hasattr(module,'run_until_stopped')
 path=tmp_path/'audit.sqlite';ready=tmp_path/'ready'
 program='''
import asyncio,sqlite3,sys
from pathlib import Path
from strategies.grid.realtime.main import run_until_stopped
from strategies.grid.realtime.queue_audit import QueueAudit
c=sqlite3.connect(sys.argv[1]);c.execute('CREATE TABLE queue_audit_instance(instance_id TEXT PRIMARY KEY,started_at_ms INTEGER,stopped_at_ms INTEGER)');c.execute('CREATE TABLE queue_overflow_episode(status TEXT,instance_id TEXT)');c.commit()
class Service:
 async def run(self):
  audit=QueueAudit(c,'actual-test-process',1)
  try:
   Path(sys.argv[2]).write_text('ready')
   await asyncio.Event().wait()
  finally:audit.close(2)
asyncio.run(run_until_stopped(Service()))
c.close()
'''
 proc=subprocess.Popen([sys.executable,'-c',program,str(path),str(ready)],cwd=Path(__file__).resolve().parents[2],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
 try:
  deadline=time.monotonic()+10
  while not ready.exists()and proc.poll()is None and time.monotonic()<deadline:time.sleep(.01)
  assert ready.exists()
  proc.send_signal(signal.SIGTERM);stdout,stderr=proc.communicate(timeout=10)
  assert proc.returncode==0,stderr.decode()
  import sqlite3
  with sqlite3.connect(path)as db:assert db.execute('SELECT stopped_at_ms FROM queue_audit_instance').fetchone()==(2,)
 finally:
  if proc.poll()is None:proc.kill();proc.wait()

@pytest.mark.asyncio
async def test_unrequested_cancellation_is_not_reported_as_normal():
 class Service:
  async def run(self):raise asyncio.CancelledError()
 with pytest.raises(asyncio.CancelledError):await module.run_until_stopped(Service())
