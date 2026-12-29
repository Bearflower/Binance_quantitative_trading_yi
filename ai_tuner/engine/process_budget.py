"""Optional, single-host admission clock for Budgeted* GET requests.

Provision once with python -m ai_tuner.engine.process_budget /absolute/path.
All participants must share the file, Linux boot and monotonic time namespace.
There is no auto-provisioning, migration or reset on the dispatch path.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import sqlite3
import time
from contextlib import closing
from uuid import UUID


def _clock_id():
    boot = UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip())
    namespace = os.readlink('/proc/self/ns/time')
    return f'{boot}/{namespace}'


def _uri(path):
    if not path.is_absolute() or path.is_symlink():
        raise ValueError('absolute, regular budget database path required')
    return path.as_uri() + '?mode=rw'


def initialize(path: Path):
    uri = _uri(path)
    identity = _clock_id()
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db, db:
        # In rollback mode a concurrent reader can veto even the winning
        # writer's COMMIT when all participants use a zero busy timeout.
        if db.execute('PRAGMA journal_mode=WAL').fetchone() != ('wal',):
            raise ValueError('local WAL support required')
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE budget(version INTEGER, clock_id TEXT, until_ns INTEGER)')
        db.execute('INSERT INTO budget VALUES(1, ?, 0)', (identity,))


def _update(path, deadline_ns):
    if not path.is_file():
        raise ValueError('missing budget database')
    identity = _clock_id()
    with closing(sqlite3.connect(_uri(path), uri=True, timeout=0)) as db, db:
        db.execute('PRAGMA trusted_schema=OFF')
        if db.execute('PRAGMA journal_mode').fetchone() != ('wal',):
            raise ValueError('unexpected budget journal mode')
        db.execute('BEGIN IMMEDIATE')
        rows = db.execute('SELECT version, clock_id, until_ns FROM budget LIMIT 2').fetchall()
        if len(rows) != 1:
            raise ValueError('invalid budget cardinality')
        version, clock_id, until = rows[0]
        if (type(version) is not int or version != 1 or clock_id != identity
                or type(until) is not int or until < 0):
            raise ValueError('invalid budget state or clock domain')
        now = time.monotonic_ns()
        if deadline_ns is None:
            if until > now:
                return (until-now) / 1e9
            until = now + 250_000_000
        else:
            until = max(until, deadline_ns)
        if db.execute('UPDATE budget SET until_ns=?', (until,)).rowcount != 1:
            raise ValueError('budget update failed')
        return 0.0


def reserve(path: Path) -> float:
    """Consume one immediately available slot or return a delay, never queue."""
    return _update(path, None)


def extend(path: Path, deadline: float):
    _update(path, math.ceil(deadline * 1e9))


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', type=Path)
    initialize(parser.parse_args().path)
