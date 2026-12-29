"""Supervise the existing Mac receiver without replacing its restore/retention rules."""
import datetime as dt
import os
from pathlib import Path
import re
import subprocess
import sys
import time

if __package__:
    from . import trading_backup_client as client
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import trading_backup_client as client

CST = dt.timezone(dt.timedelta(hours=8))
# In addition to short in-client retries, allow the network to recover after wake.
DELAYS = (45, 120)


def calendar_slots():
    """One hourly calendar event plus morning retries. launchd coalesces missed slots."""
    return [{"Minute": 20}] + [{"Hour": hour, "Minute": 50} for hour in range(2, 14)]


def now():
    return dt.datetime.now(CST)


def log(event, **fields):
    print(now().strftime('%F %T'), event,
          *(f'{key}={value}' for key, value in fields.items()), file=sys.stderr, flush=True)


def classify(exc):
    cmd = getattr(exc, 'cmd', None)
    if not isinstance(cmd, (list, tuple)) or not cmd:
        return 'receiver', False
    if cmd[0] == '/usr/bin/ssh' and client.REMOTE in cmd:
        index = cmd.index(client.REMOTE) + 1
        if index < len(cmd) and cmd[index] in ('ready', 'fetch', 'verified', 'archived'):
            return cmd[index], (isinstance(exc, subprocess.TimeoutExpired)
                                or getattr(exc, 'returncode', None) == 255)
    return {'/usr/bin/sandbox-exec': 'restore', '/usr/bin/hdiutil': 'image'}.get(cmd[0], 'local'), False


def check_latest():
    # client.run() already verifies the server acknowledgement and local image.
    b = client.b
    proof = b.load_json(client.VAULT/'latest.json')
    b.identity(proof)
    gen = proof['generation']
    if not re.fullmatch('[a-f0-9]{64}', proof.get('fingerprint', '')):
        raise ValueError('invalid fingerprint')
    receipt = client.VAULT/(gen+'.receipt')
    if not receipt.exists():
        receipt = client.VAULT/'manual.json'
    if receipt.is_symlink() or b.load_json(receipt) != proof:
        raise ValueError('invalid receipt')
    stamp = dt.datetime.fromtimestamp(proof['started'], CST)
    current = now()
    if current.time() >= dt.time(2, 30) and stamp.date() != current.date():
        log('missing_today', latest=stamp.date())
        return False
    return True


def main():
    for attempt in range(len(DELAYS)+1):
        phase = 'receiver'
        try:
            client.run()
            phase = 'receipt'
            return 0 if check_latest() else 1
        except Exception as exc:
            stage, transient = classify(exc)
            retry = transient and attempt < len(DELAYS)
            log('receive_failed', stage=stage if phase == 'receiver' else phase,
                error=type(exc).__name__, code=getattr(exc, 'returncode', '-'),
                attempt=attempt+1, retry_seconds=DELAYS[attempt] if retry else 0)
            if not retry:
                return 1
            # run() releases the lock and unmounts the image before returning.
            # Re-read the server manifest. Never blindly replay a lost acknowledgement.
            time.sleep(DELAYS[attempt])
    return 1


if __name__ == '__main__':
    os.umask(0o077)
    sys.exit(main())
