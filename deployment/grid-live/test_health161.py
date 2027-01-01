import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import health161 as health


@pytest.fixture
def state(monkeypatch):
    clock = SimpleNamespace(ms=20000, mono=0)
    def sleep(delay):
        clock.ms += round(delay*1000)
        clock.mono += delay
    monkeypatch.setattr(health, 'time', SimpleNamespace(
        time_ns=lambda: clock.ms * 1000000, monotonic=lambda: clock.mono, sleep=sleep))
    s = dict(pid=42, session='sid', grants_trade=False, at=19990, beat=15000,
             status='OBSERVED_LOCKED_ONLY')
    h = dict(updated_at_ms=20000, state='LOCKED', stream_ready=True, risk_status='EXIT_LOCKED',
             quota_deferred=False, planning_deferred=False, read_deferred=False, account_identity='a')
    return s, h, clock


def test_locked(state):
    s,h,c = state
    assert not health.check(s,h,'sid',c.ms)
    assert health.probe('sid', lambda:(dict(s, at=20000, beat=20000),h)) == (True,False)
    assert c.mono == 0


@pytest.mark.parametrize('ticks',[1,5,10,13,14])
def test_observer_catches_up(state,ticks):
    s,h,c = state
    def read():
        return (s if c.ms < 20000 + ticks*100 else dict(s, beat=20000, at=c.ms),h)
    assert health.probe('sid',read) == (True,False)
    assert c.ms == 20000+ticks*100


def test_expired(state):
    s,h,c = state
    assert health.probe('sid',lambda:(s,h)) == (False,False)
    assert 0 < c.mono <= 1.5


@pytest.mark.parametrize('which,key,bad',[
    (0,'session','other'),(0,'at',16000),(0,'at',22000),(0,'grants_trade',True),
    (0,'status','DENY'),(0,'status','WARMUP'),(0,'beat',20001),(0,'beat',9000),
    (0,'beat',None),(0,'pid',2.5),(1,'updated_at_ms',20001),(1,'updated_at_ms',9999),
    (1,'stream_ready',False),(1,'quota_deferred',True),(1,'read_deferred',True),
    (1,'planning_deferred',True),(1,'risk_status','UNKNOWN'),(1,'risk_status','ALLOW')])
def test_no_wait_on_fault(state,which,key,bad):
    s,h,c = state
    state[which][key] = bad
    assert health.probe('sid',lambda:(s,h)) == (False,False)
    assert c.mono == 0


@pytest.mark.parametrize('which,key,bad',[
    (0,'pid',43),(0,'session','other'),(0,'at',19900),(0,'grants_trade',True),
    (0,'status','DENY'),(1,'account_identity','b'),(1,'updated_at_ms',20100),
    (1,'stream_ready',False),(1,'quota_deferred',True),(1,'read_deferred',True),
    (1,'planning_deferred',True),(1,'risk_status','UNKNOWN')])
def test_fault_mid_wait(state,which,key,bad):
    s,h,c = state
    second = dict(s,beat=20000,at=20100),dict(h)
    second[which][key] = bad
    pairs = iter([(s,h),second])
    assert health.probe('sid',lambda:next(pairs)) == (False,False)


def test_deadline(state):
    s,h,c = state
    def read():
        c.mono += 2
        return dict(s,beat=20000,at=20000),h
    assert health.probe('sid',read) == (False,False)


def test_native_required(state):
    s,h,c = state
    native = dict(s,status='NATIVE_CHECK_REQUIRED'), dict(h,state='FLAT',risk_status='ALLOW')
    assert health.probe('sid',lambda:native) == (True,True)
    assert health.probe('sid',iter([(s,h),native]).__next__) == (False,False)
