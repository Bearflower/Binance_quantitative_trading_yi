"""Crash recovery for one Beijing daily evaluation, never for weekly or money jobs."""
import asyncio
import fcntl
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

CST = timezone(timedelta(hours=8))
SCOPE = ('btc_eth_aggressive',)


def save(path, doc):
    with NamedTemporaryFile('w', dir=path.parent, delete=False) as out:
        json.dump(doc, out, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


async def evaluate(evaluator, *, resume=False, now=None):
    """Retry interrupted collection only. Existing output can mean a send is in flight."""
    from shared.live_portfolio import four_live
    if not four_live() or evaluator.account != 'default' or evaluator.strategies != SCOPE:
        raise ValueError('recovery_scope')
    stamp = now or datetime.now(CST)
    if stamp.tzinfo is None:
        raise ValueError('recovery_clock')
    stamp = stamp.astimezone(CST)
    slot = stamp.replace(hour=10, minute=15, second=0, microsecond=0)
    elapsed = (stamp - slot).total_seconds()
    if not 0 <= elapsed < 3600:
        if resume:
            return
        raise ValueError('daily_outside_slot')
    root = Path(evaluator.state_dir)
    day = slot.date().isoformat()
    end = slot.replace(hour=0, minute=0).astimezone(timezone.utc)
    report = root / 'reports' / end.strftime('daily-%Y%m%dT%H%M%SZ') / (SCOPE[0]+'.json')
    state = root / 'recovery' / (day+'.json')
    state.parent.mkdir(parents=True, exist_ok=True)
    if state.parent.is_symlink() or state.is_symlink():
        raise ValueError('unsafe_recovery_path')
    with (state.parent / 'daily.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if resume:
                return
            raise RuntimeError('daily_busy')
        identity = dict(day=day, account=evaluator.account, strategy=SCOPE[0])
        doc = json.loads(state.read_bytes()) if state.exists() else None
        if doc is not None:
            if not isinstance(doc,dict) or any(doc.get(k)!=v for k,v in identity.items()):
                raise ValueError('daily_identity')
            if doc.get('phase') == 'done':
                if hashlib.sha256(report.read_bytes()).hexdigest()!=doc['report_sha256']:
                    raise ValueError('daily_report_changed')
                return
            if not resume:
                raise RuntimeError('daily_already_started')
            if doc.get('phase') != 'collecting' or type(doc.get('attempt')) is not int:
                raise ValueError('daily_state')
            attempt = doc['attempt'] + 1
            if not 2 <= attempt <= 3:
                raise RuntimeError('daily_attempt_limit')
        elif resume:
            return
        else:
            attempt = 1
        if report.exists() or report.is_symlink():
            raise RuntimeError('daily_output_or_delivery_uncertain')
        save(state, dict(identity, phase='collecting', attempt=attempt))
        # Recovery never invokes run_daily's generic failure sender a second time.
        if resume:
            result = await asyncio.wait_for(evaluator._run('daily', now=stamp), 3600-elapsed)
        else:
            result = await evaluator.run_daily(now=stamp)
        if report.is_symlink():
            raise ValueError('daily_output_link')
        raw = report.read_bytes()
        record = json.loads(raw)
        if (len(result)!=1 or datetime.fromisoformat(record['window_end'])!=end
                or datetime.fromisoformat(record['window_start'])!=end-timedelta(days=1)
                or not record.get('status') or record['status']!=result[0]['status']):
            raise ValueError('daily_report_mismatch')
        save(state, dict(identity, phase='done', attempt=attempt,
                         report_sha256=hashlib.sha256(raw).hexdigest()))
        return result
