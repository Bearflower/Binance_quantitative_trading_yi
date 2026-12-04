"""Apply precisely the reviewed terminal-window check; reject unexpected bases."""
from pathlib import Path
import hashlib
import sys

OLD = """        if not _covered(cursors, account_id, symbol, start_ms, end_ms):
            gap('user_trades_coverage_incomplete', (sid,))
        terminal_at = raw.get('updateTime')
        if raw['status'] in _TERMINAL and (
                _ms(row['observed_at']) < start_ms
                or (type(terminal_at) is int and 0 < terminal_at < start_ms)):
            continue
"""
NEW = """        terminal_at = raw.get('updateTime')
        if raw['status'] in _TERMINAL and (
                _ms(row['observed_at']) < start_ms
                or (type(terminal_at) is int and 0 < terminal_at < start_ms)):
            # Authenticated terminal orders ended before this window. Their old
            # symbols do not require fresh fills today; the reviewed protocol's
            # full symbol universe is still checked independently above.
            continue
        if not _covered(cursors, account_id, symbol, start_ms, end_ms):
            gap('user_trades_coverage_incomplete', (sid,))
"""

def patch(source):
    if source.count(OLD) != 1:
        raise ValueError('reviewed terminal-window block changed')
    return source.replace(OLD, NEW)

if __name__ == '__main__':
    path, before, after, output = sys.argv[1:]
    target = Path(path)
    if hashlib.sha256(target.read_bytes()).hexdigest() != before:
        raise ValueError('predecessor source changed')
    result = patch(target.read_text())
    compile(result, path, 'exec')
    if hashlib.sha256(result.encode()).hexdigest() != after:
        raise ValueError('candidate source differs from reviewed patch')
    Path(output).write_text(result)
