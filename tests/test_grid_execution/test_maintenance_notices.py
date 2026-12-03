import json,time
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from strategies.grid.execution.main import ExecutorService
from strategies.grid.execution.store import DecisionStore,migrate
from strategies.grid.execution.risk import RiskAssessment,RiskStatus

REASON='operator: shared-IP quota acceptance failed; maintenance pause'

def service(store):
 s=ExecutorService.__new__(ExecutorService);s.store=store;s.alert_sender=AsyncMock(return_value=True)
 s._last_alert_token=None;s._last_alert_at=0
 s.stream=SimpleNamespace(ready=True)
 s._risk_result=RiskAssessment(RiskStatus.ALLOW,())
 return s

@pytest.fixture
def journal(tmp_path):
 p=tmp_path/'notices';migrate(p);s=DecisionStore(p)
 yield s
 s.close()

@pytest.mark.asyncio
async def test_verified_flat_maintenance_is_informational_and_durable(journal,caplog):
 journal.set_engine_state('LOCKED',REASON)
 journal.conn.execute("INSERT INTO schema_meta VALUES('grid_operator_pause',?)",(json.dumps(dict(verified_flat=True,automatic_resume=False,reason=REASON,lock_at_ms=journal.engine_state()['updated_at_ms'])),))
 first=service(journal);await first._alert_if_needed()
 assert '部署维护暂停' in first.alert_sender.call_args.args[0]
 assert 'ERROR' not in caplog.text
 again=service(journal);await again._alert_if_needed();again.alert_sender.assert_not_awaited()

@pytest.mark.asyncio
async def test_unverified_operator_lock_remains_an_error(journal,caplog):
 journal.set_engine_state('LOCKED',REASON)
 s=service(journal);await s._alert_if_needed()
 assert '已锁定' in s.alert_sender.call_args.args[0]
 assert 'grid executor locked' in caplog.text

@pytest.mark.asyncio
async def test_maintenance_recovery_notice_requires_fresh_ready_allow_and_is_durable(journal):
 now=int(time.time()*1000)
 journal.conn.execute("UPDATE engine_state SET state='FLAT',lock_reason=NULL,updated_at_ms=? WHERE id=1",(now,))
 audit=dict(recovered_ms=now,prior_state=dict(state='LOCKED',lock_reason=REASON),signed_checks=2,risk='ALLOW',signal_cutoff_ms=now,journal_digest=journal.recovery_journal_digest())
 journal.conn.execute('INSERT INTO schema_meta VALUES(?,?)',('grid_operator_recovery:'+str(now),json.dumps(audit)))
 s=service(journal);s.stream.ready=False
 await s._alert_if_needed();s.alert_sender.assert_not_awaited()
 s.stream.ready=True;await s._alert_if_needed()
 assert '维护结束' in s.alert_sender.call_args.args[0] and '等待新信号' in s.alert_sender.call_args.args[0]
 again=service(journal);await again._alert_if_needed();again.alert_sender.assert_not_awaited()

@pytest.mark.asyncio
async def test_stale_or_nonflat_maintenance_marker_never_hides_fault(journal,caplog):
 journal.set_engine_state('LOCKED',REASON)
 marker=dict(verified_flat=True,automatic_resume=False,reason=REASON,lock_at_ms=journal.engine_state()['updated_at_ms']-1)
 journal.conn.execute("INSERT INTO schema_meta VALUES('grid_operator_pause',?)",(json.dumps(marker),))
 s=service(journal);await s._alert_if_needed()
 assert '已锁定' in s.alert_sender.call_args.args[0] and 'grid executor locked' in caplog.text

@pytest.mark.asyncio
async def test_failed_maintenance_delivery_is_not_persisted_as_sent(journal):
 journal.set_engine_state('LOCKED',REASON)
 marker=dict(verified_flat=True,automatic_resume=False,reason=REASON,lock_at_ms=journal.engine_state()['updated_at_ms'])
 journal.conn.execute("INSERT INTO schema_meta VALUES('grid_operator_pause',?)",(json.dumps(marker),))
 s=service(journal);s.alert_sender.return_value=False;await s._alert_if_needed()
 assert not journal.conn.execute("SELECT 1 FROM schema_meta WHERE key LIKE 'grid_maintenance_notice:%'").fetchone()
 retry=service(journal);await retry._alert_if_needed();retry.alert_sender.assert_awaited_once()

@pytest.mark.asyncio
async def test_install_does_not_replay_yesterdays_recovery(journal):
 recovered=int(time.time()*1000)-86400000
 journal.conn.execute("UPDATE engine_state SET state='FLAT',lock_reason=NULL,updated_at_ms=? WHERE id=1",(recovered,))
 audit=dict(recovered_ms=recovered,prior_state=dict(state='LOCKED',lock_reason=REASON),signed_checks=2,risk='ALLOW',signal_cutoff_ms=recovered,journal_digest=journal.recovery_journal_digest())
 journal.conn.execute('INSERT INTO schema_meta VALUES(?,?)',('grid_operator_recovery:'+str(recovered),json.dumps(audit)))
 s=service(journal);await s._alert_if_needed();s.alert_sender.assert_not_awaited()
