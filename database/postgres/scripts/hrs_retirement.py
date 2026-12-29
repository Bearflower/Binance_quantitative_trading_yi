"""Read-only access to the final HRS COPY snapshot. No production connection."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from pathlib import Path
import subprocess as sp
import tempfile

from . import trading_backup as b, trading_backup_client as c
from .hrs_tier import COLUMNS, DEC, EQ, MAX, verify

EXIT = 'hrs-exit-20261214'
FINAL_DAY = '2026-12-14'
SEAL = '9d6840a9f5e680f29843d5098d908c26d8bafc18887bf6dbf9bc7483fbb42788'
BASE = '4440a7bb0933f97ec024388e778c3ca13706dac72498dcc95f62b03614c36a73'
# Only this post-retirement set can replace the old, larger tables. The root
# is SHA256 of sorted full COPY row digests, including PK and all timestamps.
# A different retirement requires a separate review and a new commitment.
RETAINED = {
    DEC: (169387, '10ba75894a1a86b4f9eae3d351ad93db9c29cf915b8f5201d92c832d52d31fea'),
    EQ: (17975, '6288496f1c976506797410e1a7814b6c95a0a0011cc99946d1b0d4e686caf139'),
}
PAIR_SHA = '959540ec869e2f3b3df0f63b553bfeb977d9caf7c79da894083177e7f6a5a306'
MOVED = {
    'equity_gate': (32759, '5529c7256a2be529df5cb9faee59d5cffb6f864b52f1883bb0f0c117296f5a71'),
    'public_market_response': (1181592, 'efce920f2d5afda548f49e031e860e529d7a0a2206eefd6c82cfbfc3c2aded53'),
    EQ: (32759, 'db3a0e4539592f0976b30129a96e09b2327f8e162f8756d880601956e16020f0'),
}


def receipt():
    pin = b.load_json(c.VAULT / (EXIT + '.pin'))
    b.require(b.fingerprint(pin) == SEAL and pin['base']['head'] == BASE,
              'HRS final receipt changed')
    return pin


def verify_exit():
    pin = receipt()
    pairs(c.VAULT/(EXIT+'.pairs'))
    with c.image(c.VAULT / (EXIT + '.sparsebundle'), readonly=True) as folder:
        b.require(b.digest(folder/'tail.zst') == pin['object'], 'HRS final tail missing or corrupt')
    return pin


def lines(path):
    with sp.Popen([c.ZSTD, '-qdc', path], stdout=sp.PIPE) as proc:
        try:
            while line := proc.stdout.readline(MAX + 1):
                b.require(len(line) <= MAX and line.endswith(b'\n'), 'partial HRS COPY row')
                yield line
            b.require(proc.wait() == 0, 'invalid HRS compressed object')
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait()


def checked(rows, table, entry):
    h = hashlib.sha256()
    count = 0
    for row in rows:
        b.require(row.count(b'\t') == len(COLUMNS[table].split())-1, 'HRS row width')
        count += 1
        h.update(row)
        yield row
    b.require((count, h.hexdigest()) == (entry['rows'], entry['sha']), 'HRS content mismatch')


def from_catalog(folder, catalog, table, *, before=None):
    for entry in sorted(catalog['entries'], key=lambda e: e['date']):
        if entry['table'] == table and (not before or entry['date'] < before):
            b.require(entry['columns'] == COLUMNS[table].split(), 'HRS columns changed')
            yield from checked(lines(folder/entry['object']), table, entry)


def last_day(path, table):
    name = b'@' + table.encode() + b'\n'
    selected = found = ended = False
    for row in lines(path):
        if row.startswith(b'@') and b'\t' not in row:
            b.require(not ended and not (row == name and found), 'duplicate HRS section')
            selected = row == name
            found |= selected
            ended = row == b'@end\n'
        elif selected:
            yield row
    b.require(found and ended, 'incomplete HRS sections')


def full_rows(mirror, catalog, tail, pin, table):
    # Replace the entire final day. Appending the tail would double-count
    # all rows already present at the 02:00 backup boundary.
    b.require(table in COLUMNS and b.fingerprint(pin) == SEAL
              and b.fingerprint(catalog) == BASE and b.digest(tail) == pin['object'],
              'wrong HRS source')
    yield from from_catalog(mirror, catalog, table, before=FINAL_DAY)
    yield from checked(last_day(tail, table), table, pin['parts'][table])


def root(rows, count):
    b.require(type(count) is int and 0 < count <= 1_500_000, 'invalid HRS set size')
    hashes = []
    for row in rows:
        b.require(len(hashes) < count, 'extra HRS row')
        hashes.append(hashlib.sha256(row).digest())
    b.require(len(hashes) == count, 'missing HRS row')
    return digest_set(hashes)


def validate_transition(folder, prior, new, pin):
    b.require(b.fingerprint(pin) == SEAL and new['source']['started'] > 1797220743,
              'wrong HRS retirement epoch')
    verify(folder, pin['base'])
    b.require(b.fingerprint(prior) == BASE or prior.get('hrs_retirement') == SEAL,
              'unexpected HRS predecessor')
    b.require(set(RETAINED) == {DEC, EQ}, 'unapproved HRS compaction')
    for table, (count, sha) in RETAINED.items():
        b.require(new['counts'][table] == count, 'unexpected HRS hot count')
        actual = root(from_catalog(folder, new, table), count)
        b.require(actual == sha, 'unexpected HRS hot contents')


@contextmanager
def restored_copy(table, work):
    """Return a verified stream only inside an encrypted recovery volume."""
    b.require(table in COLUMNS, 'unexpected HRS table')
    c.mounted(work)
    pin = receipt()
    with c.image(c.VAULT/(EXIT+'.sparsebundle'), readonly=True) as folder, \
         c.image(c.VAULT/'hrs-daily.sparsebundle', readonly=True, tier=True) as mirror:
        cat = verify(mirror, pin['base'])
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            # Keep compressed, never materialise the full uncompressed table.
            path = Path(tmp)/'table.zst'
            n = 0
            digest = hashlib.sha256()
            with path.open('xb') as out, sp.Popen(
                    [c.ZSTD, '-q', '-1', '--single-thread', '--long=24', '-c'],
                    stdin=sp.PIPE, stdout=out) as proc:
                for row in full_rows(mirror, cat, folder/'tail.zst', pin, table):
                    proc.stdin.write(row)
                    digest.update(row)
                    n += 1
                proc.stdin.close()
                b.require(proc.wait() == 0 and n == pin['total'][table], 'HRS restore count')
            check = hashlib.sha256()
            for row in lines(path):
                check.update(row)
            b.require(check.digest() == digest.digest(), 'HRS restore object corrupt')
            yield path


def pairs(path):
    """Bind each historical gate to one equity digest, never by time alone."""
    b.require(b.regular(path) == MOVED[EQ][0] * 130 and b.digest(path) == PAIR_SHA,
              'unexpected HRS pair index')
    data = {}
    with path.open('rb') as stream:
        for row in stream:
            eq, gate = row.rstrip(b'\n').split(b'\t')
            b.require(len(eq) == len(gate) == 64, 'invalid retirement key')
            data[eq] = gate
    b.require(len(data) == len(set(data.values())) == MOVED[EQ][0], 'ambiguous archive key')
    return data


def partition(rows, table, index):
    """Verify the exact pre-cutover union and the physical hot/cold split."""
    b.require(table in COLUMNS, 'invalid HRS source')
    cold = set(index if table == EQ else index.values())
    hashes = {'hot': [], table if table == EQ else 'equity_gate': []}
    if table == DEC:
        hashes['public_market_response'] = []
    count = 0
    for row in rows:
        key, second, kind, _ = row.split(b'\t', 3)
        if table == EQ:
            b.require(key == b'default', 'non-main equity evidence')
            key = second
        if table == DEC and kind == b'public_market_response':
            part = 'public_market_response'
        elif key in cold:
            b.require(table == EQ or kind == b'equity_gate', 'non-gate pair')
            cold.remove(key)
            part = EQ if table == EQ else 'equity_gate'
        else:
            part = 'hot'
        count += 1
        b.require(count <= 1_500_000, 'unexpected archive growth')
        hashes[part].append(hashlib.sha256(row).digest())
    b.require(not cold, 'missing gate pair')
    for part, values in hashes.items():
        expected = RETAINED[table] if part == 'hot' else MOVED[part]
        b.require((len(values), digest_set(values)) == expected, 'HRS partition changed')
    return count


def digest_set(values):
    values.sort()
    result = hashlib.sha256()
    for value in values:
        result.update(value)
    return result.hexdigest()
