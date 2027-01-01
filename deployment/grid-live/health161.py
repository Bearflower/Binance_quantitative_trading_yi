"""Docker probe. Never infer custody from a mismatched observer sample."""
import json
import os
import time


def _valid(s, h, session, t):
    if not session or s.get('session') != session or s.get('grants_trade') is not False:
        return False
    if type(s.get('at')) is not int or not 0 <= t - s['at'] <= 3000:
        return False
    if type(h.get('updated_at_ms')) is not int or not 0 <= t - h['updated_at_ms'] <= 10000:
        return False
    if h['stream_ready'] is not True or any(h.get(k) is not False for k in
                                            ('quota_deferred', 'planning_deferred', 'read_deferred')):
        return False
    if h['state'] == 'LOCKED':
        return (s['status'] == 'OBSERVED_LOCKED_ONLY' and h['risk_status'] == 'EXIT_LOCKED'
                and type(s.get('beat')) is int)
    return s['status'] == 'NATIVE_CHECK_REQUIRED' and h['risk_status'] == 'ALLOW'


def check(s, h, session, t):
    return _valid(s, h, session, t) and (h['state'] != 'LOCKED' or s['beat'] == h['updated_at_ms'])


def read_pair():
    with open(os.environ['GRID_EXECUTION_HEARTBEAT']) as f:
        h = json.load(f)
    with open('/run/observer/status.json') as f:
        return json.load(f), h


def probe(session, read=read_pair):
    end = time.monotonic() + 1.5
    s, h = read()
    original = h
    pid = s.get('pid')
    last_at = last_beat = None
    for attempt in range(15):
        t = time.time_ns() // 1000000
        if time.monotonic() > end or h != original or not _valid(s, h, session, t):
            return False, False
        if attempt and (type(s.get('pid')) is not int or s['pid'] != pid or s['at'] < last_at
                        or s['beat'] < last_beat or s['beat'] > s['at']):
            return False, False
        if check(s, h, session, t):
            return True, h['state'] != 'LOCKED'
        # Wait only for an older, still fresh observer to see this exact locked beat.
        if not (type(pid) is int and pid > 1 and 0 < s['beat'] <= s['at'] < h['updated_at_ms']
                and t - s['beat'] <= 10000 and attempt < 14):
            return False, False
        last_at, last_beat = s['at'], s['beat']
        time.sleep(0.1)
        s, h = read()
    return False, False


if __name__ == '__main__':
    try:
        ok, native = probe(os.environ['GRID_MONITOR_SESSION'])
        if ok and native:
            os.execvp('python', ['python', '-B', '-m', 'strategies.grid.execution.main', '--healthcheck'])
            raise SystemExit(1)
        raise SystemExit(0 if ok else 1)
    except Exception:
        raise SystemExit(1)
