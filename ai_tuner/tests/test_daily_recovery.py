import asyncio
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from ai_tuner.monitor.daily_recovery import CST, SCOPE, evaluate
from ai_tuner.ops.morning_split import recovered_trial

SLOT = datetime(2027,1,1,10,15,tzinfo=CST)


@pytest.fixture
def job(tmp_path,monkeypatch):
    monkeypatch.setenv("TRADING_PORTFOLIO","four-v1")
    f=tmp_path/'reports/daily-20261231T160000Z/btc_eth_aggressive.json'
    def finish(*args,**kw):
        f.parent.mkdir(parents=True,exist_ok=True)
        f.write_text(json.dumps(dict(window_start='2026-12-30T16:00:00+00:00',
            window_end='2026-12-31T16:00:00+00:00',status='KEEP_REDUCED')))
        return [dict(status='KEEP_REDUCED')]
    return SimpleNamespace(state_dir=tmp_path,strategies=SCOPE,account='default',report=f,
        run_daily=AsyncMock(side_effect=asyncio.CancelledError),_run=AsyncMock(side_effect=finish))


@pytest.mark.asyncio
async def test_interruption_then_resume_once(job):
    await evaluate(job,now=SLOT,resume=True)
    job._run.assert_not_called()
    with pytest.raises(asyncio.CancelledError):
        await evaluate(job,now=SLOT)
    await evaluate(job,now=SLOT+timedelta(days=1),resume=True)
    job._run.assert_not_called()
    for _ in range(2):
        await evaluate(job,now=SLOT+timedelta(minutes=5),resume=True)
    assert job._run.await_count==1
    assert recovered_trial(job.state_dir,SLOT+timedelta(days=1))=='KEEP_REDUCED'
    job.report.write_text('{}')
    assert recovered_trial(job.state_dir,SLOT+timedelta(days=1)) is None
    with pytest.raises(ValueError):
        await evaluate(job,now=SLOT,resume=True)


@pytest.mark.asyncio
async def test_unknown_send_not_replayed(job):
    with pytest.raises(asyncio.CancelledError):
        await evaluate(job,now=SLOT)
    job.report.parent.mkdir(parents=True)
    job.report.write_text('{}')
    with pytest.raises(RuntimeError,match='uncertain'):
        await evaluate(job,now=SLOT,resume=True)
    job._run.assert_not_called()


@pytest.mark.asyncio
async def test_lock_and_retry_limit(job):
    async def busy(**kw):
        await evaluate(job,now=SLOT,resume=True)
        job._run.assert_not_called()
        raise asyncio.CancelledError()
    job.run_daily.side_effect=busy
    with pytest.raises(asyncio.CancelledError):
        await evaluate(job,now=SLOT)
    job._run.side_effect=TimeoutError
    for _ in range(2):
        with pytest.raises(TimeoutError):
            await evaluate(job,now=SLOT,resume=True)
    with pytest.raises(RuntimeError,match='attempt_limit'):
        await evaluate(job,now=SLOT,resume=True)
    assert job._run.await_count==2


@pytest.mark.asyncio
async def test_normal_and_wrong_identity(job):
    job.run_daily.side_effect=job._run.side_effect
    await evaluate(job,now=SLOT)
    await evaluate(job,now=SLOT,resume=True)
    job._run.assert_not_called()
    job.account='other'
    with pytest.raises(ValueError):
        await evaluate(job,now=SLOT,resume=True)


@pytest.mark.asyncio
async def test_calendar_registers_real_recovery(job):
    from ai_tuner.monitor.reduced_trial import register_reduced_trial_jobs
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    scheduler=AsyncIOScheduler()
    job.run_weekly=AsyncMock()
    register_reduced_trial_jobs(scheduler,job,dict(enabled=True))
    assert {j.id for j in scheduler.get_jobs()}=={'reduced_trial_daily','reduced_trial_resume','reduced_trial_weekly'}
    trigger=scheduler.get_job('reduced_trial_resume').trigger
    assert trigger.get_next_fire_time(None,SLOT)==SLOT+timedelta(minutes=3)
    job.run_weekly.assert_not_called()


def test_proof_binding():
    from pathlib import Path
    import yaml
    root=Path(__file__).resolve().parents[2]
    plan=json.loads((root/'deployment/profit-reconstruction/plan.json').read_text())
    services=yaml.safe_load((root/'docker-compose.yml').read_text())['services']
    tuner=services['ai-tuner']
    assert 'PROFIT_RECONSTRUCTION_SHA256='+plan['receipt_sha256'] in tuner['environment']
    mount,=[v for v in tuner['volumes'] if isinstance(v,dict) and v['target']=='/app/profit_reconstruction']
    assert mount['read_only'] and not mount['bind']['create_host_path']
    assert mount['source']==plan['receipt_source']
    assert all('PROFIT_RECONSTRUCTION_' not in str(v) for k,v in services.items() if k!='ai-tuner')
