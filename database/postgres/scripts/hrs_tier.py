"""Build a daily HRS mirror from a *verified* PG15 backup. Never connects to a DB.

Run from the checkout with python -m database.postgres.scripts.hrs_tier.
The catalog identifies the hot set. Daily objects are immutable, including late
revisions. Keep the external pin and full backup for schema, roles and recovery.
"""
from collections import OrderedDict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import subprocess as sp
import tempfile

from . import trading_backup as b, trading_backup_client as c

TZ = timezone(timedelta(hours=8))
DEC, EQ, SKIP, BODY, PART = b.BULK_TABLES
MAX = 32 << 20
DAYS = 14
HEADER = re.compile(rb'COPY ([a-z_.]+) \(([a-z0-9_, ]+)\) FROM stdin;\n')
COLUMNS = {
    DEC: 'evidence_id run_id kind symbol event_time available_at payload_sha256 payload recorded_at',
    EQ: 'account_id evidence_sha256 segment_id as_of available_at payload',
}


def day(value):
    stamp = datetime.fromisoformat(value.decode('ascii'))
    b.require(stamp.tzinfo is not None, 'timestamp lacks zone')
    return stamp.astimezone(TZ).date().isoformat()


def records(stream, counts):
    seen = set()
    table = None
    while line := stream.readline(MAX + 1):
        b.require(len(line) <= MAX and line.endswith(b'\n'), 'oversize or partial COPY')
        if table is None:
            if not line.startswith(b'COPY '):
                continue
            match = HEADER.fullmatch(line)
            b.require(match, 'unexpected COPY syntax')
            table = match[1].decode()
            cols = match[2].decode().split(', ')
            b.require(table in b.BULK_TABLES and table not in seen, 'unexpected COPY table')
            if table in COLUMNS:
                base = COLUMNS[table].split()
                extra = 'public_body_sha256' if table == DEC else 'parts_sha256'
                b.require(cols in (base, base+[extra]), 'schema changed')
            seen.add(table)
            counts[table] = 0
        elif line == b'\\.\n':
            table = None
        else:
            counts[table] += 1
            if table == SKIP:
                continue
            b.require(line.count(b'\t') == len(cols)-1, 'invalid COPY width')
            if table == DEC:
                key = max(day(line.split(b'\t', 6)[5]), day(line.rsplit(b'\t', len(cols)-8)[1].strip()))
            elif table == EQ:
                key = day(line.split(b'\t', 5)[4])
            else:
                key = 'shared'
            yield table, key, cols, line
    b.require(not table and {DEC, EQ, SKIP} <= seen, 'incomplete COPY')


@contextmanager
def dump(path):
    with sp.Popen([c.ZSTD, '-qdc', path], stdout=sp.PIPE) as raw:
        with sp.Popen([c.PG/'pg_restore', '-a', '-f', '-'], stdin=raw.stdout, stdout=sp.PIPE) as pg:
            try:
                yield pg.stdout
                b.require(pg.wait() == 0, 'pg_restore failed')
                while raw.stdout.read(1 << 20):
                    pass
                b.require(raw.wait() == 0, 'zstd failed')
            finally:
                for proc in (pg, raw):
                    if proc.poll() is None:
                        proc.terminate()


def close(proc):
    proc.stdin.close()
    b.require(proc.wait() == 0, 'compressor failed')


def split(stream, target, expected, started):
    boundary = (datetime.fromtimestamp(started, TZ).date() - timedelta(days=DAYS)).isoformat()
    files, live, counts = {}, OrderedDict(), {}
    try:
        for table, date, cols, line in records(stream, counts):
            name = table + '.' + date
            if name not in files:
                files[name] = [hashlib.sha256(), dict(table=table, date=date, columns=cols,
                               hot=date >= boundary, rows=0, size=0)]
            digest, entry = files[name]
            if name not in live:
                if len(live) >= 4:
                    close(live.popitem(last=False)[1])
                with (target/name).open('ab') as out:
                    live[name] = sp.Popen([c.ZSTD, '-q', '-1', '--single-thread', '--long=24', '-c'],
                                          stdin=sp.PIPE, stdout=out)
            live.move_to_end(name)
            live[name].stdin.write(line)
            digest.update(line)
            entry['rows'] += 1
            entry['size'] += len(line)
        while live:
            close(live.popitem()[1])
    finally:
        for proc in live.values():
            proc.terminate()
            proc.wait()
    for table in b.BULK_TABLES:
        b.require(counts.get(table, 0) == expected.get(table, 0), 'source count mismatch '+table)
    entries = []
    for name, (digest, entry) in sorted(files.items()):
        path = target/name
        with path.open('rb') as f:
            os.fsync(f.fileno())
        entry.update(sha=digest.hexdigest(), object=b.digest(path), compressed=path.stat().st_size)
        check(path, entry)
        entries.append(entry)
    return dict(version=1, boundary=boundary, entries=entries, counts=counts)


def check(path, entry):
    b.require(b.digest(path) == entry['object'], 'object hash mismatch')
    digest = hashlib.sha256()
    size = rows = 0
    with sp.Popen([c.ZSTD, '-qdc', path], stdout=sp.PIPE) as proc:
        for chunk in iter(lambda: proc.stdout.read(1 << 20), b''):
            digest.update(chunk)
            size += len(chunk)
            rows += chunk.count(b'\n')
        b.require(proc.wait() == 0 and (rows, size, digest.hexdigest()) ==
                  (entry['rows'], entry['size'], entry['sha']), 'COPY roundtrip mismatch')


def archive(folder, root, pin, prior=None):
    b.secure_dir(root)
    m = b.load_json(folder/b.META)
    b.require(pin == dict(generation=m['generation'], started=m['started'],
                         fingerprint=b.fingerprint(m)), 'source pin mismatch')
    c.check_receipt(folder, m)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp)
        with dump(folder/b.BULK) as stream:
            catalog = split(stream, stage, m['rows'], m['started'])
        catalog['source'] = pin
        # Reuse earlier compressed bytes even when COPY scheduling or frame
        # boundaries differ. The raw COPY digest commits to the complete day.
        known = {e['sha']: e for e in (prior or {}).get('entries', [])}
        for row in catalog['entries']:
            cached = known.get(row['sha'])
            if cached:
                row.update(object=cached['object'], compressed=cached['compressed'])
            path = root/row['object']
            if path.exists():
                b.require(b.digest(path) == row['object'], 'existing object corrupt')
            else:
                b.require(not cached, 'prior object vanished')
                (stage/(row['table']+'.'+row['date'])).rename(path)
        b.sync(root)
        head = b.fingerprint(catalog)
        b.publish(root/(head+'.json'), catalog)
        return head


def catalog_at(root, pin):
    import json
    head = pin['head']
    b.require(re.fullmatch('[a-f0-9]{64}', head), 'bad catalog pin')
    path = root/(head+'.json')
    b.require(0 < b.regular(path) <= 16 << 20, 'catalog size')
    catalog = json.loads(path.read_bytes())
    b.require(b.fingerprint(catalog) == head and catalog['source'] == pin['source']
              and catalog['version'] == 1, 'untrusted catalog')
    return catalog


def verify(root, pin):
    catalog = catalog_at(root, pin)
    totals = {}
    for entry in catalog['entries']:
        table = entry['table']
        totals[table] = totals.get(table, 0) + entry['rows']
        b.require(re.fullmatch('[a-f0-9]{64}', entry['object']) and
                  b.digest(root/entry['object']) == entry['object'], 'mirror corrupt')
    for table, count in catalog['counts'].items():
        if table != SKIP:
            b.require(totals.get(table, 0) == count, 'mirror count mismatch')
    return catalog


def cache_day(root, pin, cache, table, date):
    """Produce a verified PG COPY input. Never execute SQL from the archive."""
    b.secure_dir(cache)
    entry, = [r for r in catalog_at(root, pin)['entries']
              if r['table'] == table and r['date'] == date]
    source = root/entry['object']
    b.require(b.digest(source) == entry['object'], 'corrupt day')
    dest = cache/(entry['sha']+'.copy')
    if dest.exists():
        b.require(b.digest(dest) == entry['sha'], 'local cache modified')
        return dest
    b.require(b.free(cache) > entry['size'] + 2*c.GIB, 'insufficient cache space')
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        path = Path(tmp)/'copy'
        with path.open('xb') as out:
            sp.run([c.ZSTD, '-qdc', source], stdout=out, check=True)
            os.fsync(out.fileno())
        b.require(b.digest(path) == entry['sha'], 'corrupt COPY')
        path.rename(dest)
        b.sync(cache)
    return dest


def reclaim(root, pin, cache):
    """Evict only byte-identical, recoverable cold COPY files. Never touch PG."""
    b.secure_dir(cache)
    manifest = catalog_at(root, pin)
    objects = {e['sha']: e for e in manifest['entries'] if not e['hot']}
    for e in manifest['entries']:
        if e['hot']:
            objects.pop(e['sha'], None)
    candidates = []
    for sha, entry in objects.items():
        path = cache/(sha+'.copy')
        if path.exists():
            b.require(b.digest(path) == sha, 'cache modified')
            check(root/entry['object'], entry)
            candidates.append((path, entry['size']))
    for path, size in candidates:
        path.unlink()
    b.sync(cache)
    return sum(size for _, size in candidates)


def source_size(src):
    return b.regular(src/'snapshot'/b.BULK)


def transition(root, prior, new, exit_pin):
    """Reject shrinkage unless the exact offline migration is proven."""
    shrink = any(new['counts'][t] < prior['counts'][t] for t in (DEC, EQ))
    if not shrink and 'hrs_retirement' not in prior:
        return None
    b.require(exit_pin is not None, 'unexpected source shrink')
    from .hrs_retirement import validate_transition, SEAL
    validate_transition(root, prior, new, exit_pin)
    sealed = dict(new, hrs_retirement=SEAL)
    head = b.fingerprint(sealed)
    b.publish(root/(head+'.json'), sealed)
    return head


def run():
    v = c.VAULT
    with b.exclusive(v):
        source = b.load_json(v/'latest.json')
        b.require(re.fullmatch('[a-f0-9]{32}', source['generation']), 'bad generation')
        volume = v/'hrs-daily.sparsebundle'
        receipt = v/'hrs-daily.pin'
        old = b.load_json(receipt) if receipt.exists() else None
        if old:
            b.require(source == old['source'] or source['started'] > old['source']['started'],
                      'source rollback')
        exit_pin = None
        if (v/'hrs-exit-20261214.pin').exists():
            from .hrs_retirement import verify_exit
            exit_pin = verify_exit()
            b.require(old is not None, 'missing pre-retirement archive pin')
        if old and source == old['source']:
            pin = old
        else:
            b.require(b.free(v) > 40*c.GIB, 'host space below recovery reserve')
            with c.image(v/(source['generation']+'.sparsebundle'), readonly=True) as src:
                with c.image(volume, create=not volume.exists(), temporary=True, tier=True) as root:
                    prior = verify(root, old) if old else None
                    b.require(b.free(root) > 2 * source_size(src), 'mirror space insufficient')
                    head = archive(src/'snapshot', root, source, prior)
                    pin = dict(head=head, source=source)
                    if prior:
                        new = catalog_at(root, pin)
                        sealed = transition(root, prior, new, exit_pin)
                        if sealed:
                            pin = dict(head=sealed, source=source)
        with c.image(volume, readonly=True, tier=True) as root:
            current = verify(root, pin)
            if 'hrs_retirement' in current:
                from .hrs_retirement import SEAL
                b.require(exit_pin and current['hrs_retirement'] == SEAL, 'missing HRS exit proof')
                verify(root, exit_pin['base'])
        ref = v/('hrs-'+source['generation']+'.pin')
        if ref.exists():
            b.require(b.load_json(ref) == pin, 'generation already pinned differently')
        else:
            b.publish(ref, pin)
        if pin != old:
            b.publish(receipt, pin)
        with c.image(volume, tier=True) as root:
            cache = root/'cache'
            cache.mkdir(mode=0o700, exist_ok=True)
            released = reclaim(root, pin, cache)
        return pin['head'], released


if __name__ == '__main__':
    os.umask(0o077)
    print(run())
