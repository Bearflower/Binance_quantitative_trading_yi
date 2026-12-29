"""Offline PG15 cache eviction/restore drill. No DSN or production table accepted."""
from contextlib import contextmanager
import hashlib
from pathlib import Path
import os
import subprocess as sp
import tempfile
import shutil

from .hrs_tier import DEC, EQ, COLUMNS, b, c, catalog_at, cache_day, reclaim


@contextmanager
def cluster(work):
    c.mounted(work)
    with tempfile.TemporaryDirectory(dir=work) as tmp, tempfile.TemporaryDirectory(dir='/tmp') as sock:
        data = Path(tmp)/'pg'
        env = dict(c.pg_env(tmp), PGTZ="UTC", PGDATESTYLE="ISO, MDY")
        socket = Path(sock).resolve()

        def call(cmd, **kwargs):
            return sp.run(cmd, check=True, env=env, cwd=tmp, timeout=600, **kwargs)

        call([c.PG/'initdb', '-U', 'mirror', '-D', data, '--auth-host=reject',
              '--auth-local=trust', '--locale=C', '--encoding=UTF8'], stdout=sp.DEVNULL)
        ctl = [c.PG/'pg_ctl', '-D', data, '-w']
        opts = f"-k {socket} -h '' -c unix_socket_permissions=0700 -c timezone=UTC -c jit=off"
        try:
            call([*ctl, '-o', opts, '-l', Path(tmp)/'log', 'start'], stdout=sp.DEVNULL)

            def sql(query, source=None, target=sp.PIPE):
                result = call([c.PG/'psql', '-XqAtw', '-v', 'ON_ERROR_STOP=1', '-h', socket,
                               '-U', 'mirror', '-d', 'postgres', '-c', query], stdin=source, stdout=target)
                return (result.stdout or b'').decode().strip()

            b.require(sql('show data_directory') == str(data.resolve()) and
                      not sql('show listen_addresses'), 'unexpected database')
            yield sql
        finally:
            if (data/'postmaster.pid').exists():
                call([*ctl, '-m', 'fast', 'stop'], stdout=sp.DEVNULL)


def replay(sql, path, entry, work):
    table = entry['table']
    b.require(not entry['hot'] and table in COLUMNS and
              entry['columns'] == COLUMNS[table].split(), 'requires legacy cold rows')
    key = 'evidence_id' if table == DEC else 'account_id,evidence_sha256'
    types = dict(as_of='timestamptz', available_at='timestamptz', event_time='timestamptz',
                 recorded_at='timestamptz', payload='jsonb')
    fields = ','.join(f"{col} {types.get(col, 'text')}" for col in entry['columns'])
    # COPY batches may reuse a partially filled heap page. ctid does not
    # encode source order. Keep an independent local ordinal for exact replay.
    names = ','.join(entry['columns'])
    sql(f"CREATE TABLE public.day_cache ({fields}, PRIMARY KEY ({key}), "
        "source_order bigint GENERATED ALWAYS AS IDENTITY UNIQUE)")
    with path.open('rb') as f:
        sql(f'COPY public.day_cache ({names}) FROM STDIN', source=f)
    b.require(int(sql('SELECT count(*) FROM public.day_cache')) == entry['rows'], 'row loss')
    with tempfile.TemporaryFile(dir=work) as out:
        sql(f'COPY (SELECT {names} FROM public.day_cache ORDER BY source_order) TO STDOUT', target=out)
        out.seek(0)
        if hashlib.file_digest(out, 'sha256').hexdigest() != entry['sha']:
            out.seek(0)
            with path.open('rb') as src:
                for number, raw in enumerate(src):
                    restored = out.readline()
                    if raw != restored:
                        fields = [idx for idx, (x, y) in enumerate(zip(raw.split(b'\t'), restored.split(b'\t'))) if x != y]
                        raise ValueError(f'COPY mismatch row {number}, fields {fields}, lengths {len(raw)}, {len(restored)}')
            raise ValueError('unexpected trailing data')
    size = int(sql("SELECT pg_total_relation_size('public.day_cache')"))
    sql('DROP TABLE public.day_cache')
    b.require(sql("SELECT to_regclass('public.day_cache') IS NULL") == 't', 'cache not retired')
    return size


def drill(root, pin, work):
    entries = catalog_at(root, pin)['entries']
    cache = work/'cache'
    cache.mkdir(mode=0o700)
    with cluster(work) as sql:
        for table in (DEC, EQ):
            day = min((r for r in entries if r['table'] == table and not r['hot']), key=lambda r:r['size'])
            b.require(b.free(work) > 4*day['size']+2*c.GIB, 'insufficient scratch')
            for cycle in (1, 2):
                path = cache_day(root, pin, cache, table, day['date'])
                size = replay(sql, path, day, work)
                released = reclaim(root, pin, cache)
                b.require(released == day['size'] and not path.exists(), 'cache retained')
                print(table, day['date'], cycle, day['rows'], size, released, flush=True)


if __name__ == '__main__':
    os.umask(0o077)
    with b.exclusive(c.VAULT):
        pin = b.load_json(c.VAULT/'hrs-daily.pin')
        with c.image(c.VAULT/'hrs-daily.sparsebundle', readonly=True, tier=True) as root:
            tmp = Path(tempfile.mkdtemp(dir=c.VAULT, prefix='work-'))
            try:
                with c.image(tmp/'drill.sparsebundle', create=True, temporary=True) as work:
                    drill(root, pin, work)
            finally:
                if not (tmp/'scratch').is_mount():
                    shutil.rmtree(tmp)
