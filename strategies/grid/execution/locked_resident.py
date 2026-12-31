"""Isolated grid executor entry point. Never import the trading engine.

Run as PID 1 with python -IB, the approved custody runtime and no network.
The only writable mount is custody telemetry. The external observer is
deliberately not in the lock ownership or order submission path.
"""
import hashlib
import os
from pathlib import Path
import runpy
import sys

PIN = 'a5d23efa4d88b3e9c5dced58499ddb4a51fc4ec951591a78fc3985650c129e66'


def guard(env, uid, interfaces, caps):
    if uid == 0 or set(interfaces) != {'lo'} or caps:
        raise PermissionError('unsafe isolation')
    if env.get('GRID_RESIDENT') != 'locked-only':
        raise PermissionError('explicit locked-only mode required')
    if env.get('GRID_AUTO_UNLOCK_RISK_CYCLE') != 'false':
        raise PermissionError('unlock prohibited')
    for name in env:
        if name.startswith(('GRID_', 'BINANCE_', 'POSTGRES_', 'DATABASE_', 'FEISHU_')):
            if name not in ('GRID_RESIDENT', 'GRID_AUTO_UNLOCK_RISK_CYCLE'):
                raise PermissionError('unexpected authority')


def main():
    if not __debug__ or not sys.flags.isolated or os.getpid() != 1 or len(sys.argv) != 1:
        raise PermissionError('invalid launch')
    status = dict(line.split(':', 1) for line in Path('/proc/self/status').read_text().splitlines())
    guard(os.environ, os.geteuid(), os.listdir('/sys/class/net'),
          int(status['CapEff'], 16) | int(status['CapBnd'], 16))
    if int(status['NoNewPrivs']) != 1:
        raise PermissionError('no_new_privileges required')
    for path in ('/', '/opt/custody', '/hold/grid_execution.lock', '/run/custody/input'):
        if not os.statvfs(path).f_flag & os.ST_RDONLY:
            raise PermissionError('unsafe mount')
    runtime = Path('/opt/custody/hold122.py')
    if hashlib.sha256(runtime.read_bytes()).hexdigest() != PIN:
        raise PermissionError('unverified custody runtime')
    # Reuse the audited v6 gate, single-use claim, kernel flock and heartbeat.
    return runpy.run_path(str(runtime))['main']()


if __name__ == '__main__':
    raise SystemExit(main())
