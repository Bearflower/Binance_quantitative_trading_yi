"""Offline recovery evidence for retired roles only. Never recreate or start them."""
import hashlib
import json
import os
import re
import stat
import subprocess
import tarfile
from pathlib import Path

from ledger163 import need

VAULT = Path('/var/lib/grid-recovery165')
PIN = Path(__file__).resolve().with_name('retired165.json')
UID = 0
CHECKED = {}


def digest(stream):
    h = hashlib.sha256()
    for block in iter(lambda: stream.read(1024*1024), b''):
        h.update(block)
    return h.hexdigest()


def protected(path, directory=False):
    s = path.lstat()
    need(s.st_uid == UID and not s.st_mode & 0o077 and
         (stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode) and s.st_nlink == 1),
         'recovery asset permissions')
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def check_file(path, expected):
    key = protected(path)
    if CHECKED.get(path) != (key, expected):
        with path.open('rb') as f:
            need(digest(f) == expected and protected(path) == key, 'archive drift')
        CHECKED[path] = key, expected


def image_manifest(path, image):
    """Prove the saved OCI graph through the Linux amd64 manifest and every layer."""
    with tarfile.open(path, 'r:') as t:
        need(len(t.getnames()) == len(set(t.getnames())), 'duplicate archive path')
        def blob(desc, parse=True):
            h = desc['digest']
            need(re.fullmatch('sha256:[0-9a-f]{64}',h), 'digest format')
            m = t.getmember('blobs/sha256/'+h[7:])
            need(m.isfile() and m.size == desc['size'], 'blob size')
            with t.extractfile(m) as f:
                need(digest(f) == h[7:], 'blob checksum')
            if parse:
                need(m.size < 4*1024*1024, 'oversize metadata')
                return json.load(t.extractfile(m))
        top, = json.load(t.extractfile('index.json'))['manifests']
        need(top['digest'] == image, 'image identity')
        node = blob(top)
        if 'manifests' in node:
            target, = [a for a in node['manifests'] if a.get('platform',{}).get('os') == 'linux'
                       and a['platform'].get('architecture') == 'amd64']
            node = blob(target)
        config = blob(node['config'])
        need(config['os']=='linux' and config['architecture']=='amd64' and
             len(config['rootfs']['diff_ids']) == len(node['layers']) > 0, 'architecture')
        for layer in node['layers']:
            blob(layer, False)
        return len(node['layers'])


def evidence(r):
    protected(VAULT, True)
    protected(PIN)
    pin = r.doc(PIN)
    check_file(VAULT/'roles.json',pin['roles'])
    records = r.doc(VAULT/'roles.json')
    need(set(records) == set(r.m['old']) and len(records) == 7,'retired set')
    need(set(pin['images']) == {s[2] for s in r.m['old'].values()},'image set')
    for image, expected in pin['images'].items():
        check_file(VAULT/(image[7:]+'.tar'),expected)
    for path, expected in pin['scripts'].items():
        check_file(VAULT/expected,expected)
    for name, record in records.items():
        spec = r.m['old'][name]
        need(r.identity(record) == spec and spec[1]=='/'+name and spec[3]=='no', 'retired binding')
        for m in record['Mounts']:
            need(m['Type']=='bind' and os.path.isabs(m['Source']) and os.path.isabs(m['Destination']),
                 'mount mapping')


def retired_state(old, listing, inspect, confirm_missing):
    by_id, by_name = {}, {}
    for line in listing.splitlines():
        cid, name, state = line.split()
        need(re.fullmatch('[0-9a-f]{64}', cid) and cid not in by_id and name not in by_name, 'docker inventory')
        by_id[cid] = name, state
        by_name[name] = cid
    need(by_id, 'empty engine')
    missing = []
    for name, spec in old.items():
        cid = spec[0]
        if name not in by_name and cid not in by_id:
            missing.extend((name,cid))
            continue
        need(by_name.get(name)==cid and by_id.get(cid)==(name,'exited'), 'retired owner or replacement')
        actual, state = inspect(cid)
        need(actual == spec and spec[3]=='no' and state['Status']=='exited' and
             state['Running'] is False and state['Pid']==0 and not state['Restarting'], 'retired drift')
    if missing:
        confirm_missing(missing)
    return len(missing)//2


def absent(keys):
    proc = subprocess.run(['docker','container','inspect',*keys],capture_output=True,
                          text=True,timeout=8,env=dict(os.environ,LC_ALL='C'))
    errors = ['Error response from daemon: No such container: '+v for v in keys]
    need(proc.returncode == 1 and proc.stdout.strip()=='[]' and
         sorted(proc.stderr.splitlines()) == sorted(errors), 'absence unproven')


def verify(r):
    evidence(r)
    def inspect(cid):
        row = r.info(cid)
        return r.identity(row), row['State']
    rows = r.cmd('docker','ps','-a','--no-trunc','--format','{{.ID}} {{.Names}} {{.State}}')
    return retired_state(r.m['old'],rows,inspect,absent)
