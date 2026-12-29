"""接收器的断点、校验和恢复前置条件。"""
from pathlib import Path
import hashlib
import time
import pytest
from database.postgres.scripts import trading_backup as b
from database.postgres.scripts import trading_backup_client as c


def manifest(blob):
    meta={'generation':'a'*32,'files':{},'started':int(time.time())}
    for name in b.FILES:
        meta['files'][name]={'bytes':len(blob),'sha256':hashlib.sha256(blob).hexdigest()}
    return meta


def test_resume_only_matching_generation(tmp_path,monkeypatch):
    blob=b'snapshot'
    m=manifest(blob)
    partial=tmp_path/(b.DB+'.partial')
    partial.write_bytes(blob[:3])
    offsets=[]
    def transfer(*args,out):
        offsets.append(int(args[-1]))
        out.write(blob[int(args[-1]):])
    monkeypatch.setattr(c,'remote',transfer)
    c.download(tmp_path,m)
    assert offsets==[3,0,0]
    b.verify_files(tmp_path,m)
    c.download(tmp_path,m)
    assert len(offsets)==3


def test_corrupt_download_never_final(tmp_path,monkeypatch):
    def corrupt(*args,out):
        out.write(b'corrupt')
    monkeypatch.setattr(c,'remote',corrupt)
    with pytest.raises(RuntimeError):
        c.download(tmp_path,manifest(b'correct'))
    assert not (tmp_path/b.DB).exists()


def test_refuse_plain_mountpoint(tmp_path):
    with pytest.raises(RuntimeError):
        c.mounted(tmp_path)


def test_identity_before_network_input():
    m=manifest(b'snapshot')
    m['generation']='../outside'
    with pytest.raises(RuntimeError):
        c.validate(m)


def test_invalid_meta_never_reaches_restore():
    for n in (0,-1,b.CAP+100):
        m=manifest(b'snapshot')
        m['files'][b.DB]['bytes']=n
        with pytest.raises(RuntimeError):
            c.validate(m)



def test_ack_only_after_read_only_remount(monkeypatch,tmp_path):
    from contextlib import contextmanager
    m=manifest(b'fake')
    m.update(database='trading_platform',version='15.20')
    order=[]
    class Stop(Exception):
        pass
    @contextmanager
    def image(path,*,create=False,readonly=False):
        order.append('remount' if readonly else 'write')
        if readonly:
            raise Stop
        yield tmp_path
        order.append('detach')
    monkeypatch.setattr(c,'image',image)
    monkeypatch.setattr(c,'VAULT',tmp_path)
    monkeypatch.setattr(c,'download',lambda *a:None)
    monkeypatch.setattr(c,'isolated',lambda *a:order.append('restore'))
    monkeypatch.setattr(c,'remote',lambda *a:order.append('ack'))
    with pytest.raises(Stop):
        c.receive(m)
    assert order==['write','restore','detach','remount']


def test_private_paths_only(tmp_path):
    bad=tmp_path/'arbitrary'
    bad.mkdir()
    with pytest.raises(RuntimeError):
        c.check_receipt(bad,manifest(b'fake'))


def test_partial_download_is_resumable(tmp_path,monkeypatch):
    m=manifest(b'abcdef')
    def disconnect(*args,out):
        out.write(b'abc')
        raise OSError()
    monkeypatch.setattr(c,'remote',disconnect)
    with pytest.raises(OSError):
        c.download(tmp_path,m)
    assert (tmp_path/(b.DB+'.partial')).read_bytes()==b'abc'


def test_empty_partial_can_resume(tmp_path,monkeypatch):
    (tmp_path/(b.DB+'.partial')).touch()
    monkeypatch.setattr(c,'remote',lambda *a,out:out.write(b'raw'))
    m=manifest(b'raw')
    c.download(tmp_path,m)
    b.verify_files(tmp_path,m)


def test_archive_expired_only_after_real_recovery(tmp_path,monkeypatch):
    m=manifest(b'fake')
    m.update(database='trading_platform',version='15.20',started=int(time.time())-b.TTL-123)
    c.validate(m)
    monkeypatch.setattr(c,'VAULT',tmp_path)
    with pytest.raises(RuntimeError):
        c.check_receipt(tmp_path,m)


def test_dont_clean_unverified_or_foreign_bundle(tmp_path,monkeypatch):
    monkeypatch.setattr(c,'VAULT',tmp_path)
    other=tmp_path/('b'*32+'.sparsebundle')
    other.mkdir()
    c.retain()
    assert other.is_dir()


def test_confirmed_requires_matching_local_copy(tmp_path,monkeypatch):
    m=manifest(b'bytes')
    gen=m['generation']
    proof=dict(generation=gen,fingerprint=b.fingerprint(m),started=m['started'])
    monkeypatch.setattr(c,'VAULT',tmp_path)
    with pytest.raises(RuntimeError):
        c.confirm_local(proof)
    b.publish(tmp_path/(gen+'.receipt'),proof)
    with pytest.raises(RuntimeError):
        c.confirm_local(proof)
    (tmp_path/(gen+'.sparsebundle')).mkdir()
    (tmp_path/(gen+'.sparsebundle')/'Info.plist').touch()
    from contextlib import contextmanager
    readonly_mounts=[]
    @contextmanager
    def fake_image(path,*,readonly):
        readonly_mounts.append(readonly)
        yield path
    monkeypatch.setattr(c,'image',fake_image)
    with pytest.raises((OSError,RuntimeError)):
        c.confirm_local(proof)
    assert not (tmp_path/'latest.json').exists()
    f=tmp_path/(gen+'.sparsebundle')/'snapshot'
    f.mkdir()
    b.publish(f/b.META,m)
    with pytest.raises(RuntimeError):
        c.confirm_local(proof)
    monkeypatch.setattr(c,'check_receipt',lambda *a:None)
    c.confirm_local(proof)
    assert readonly_mounts==[True]*3
    assert b.load_json(tmp_path/'latest.json')==proof
    with pytest.raises(RuntimeError):
        c.confirm_local(dict(proof,fingerprint='b'*64))


def test_retention_must_validate_replacement_and_exclude_first(tmp_path,monkeypatch):
    from contextlib import contextmanager
    monkeypatch.setattr(c,'VAULT',tmp_path)
    first=tmp_path/'verify.sparsebundle'
    first.mkdir()
    m=manifest(b'fake')
    proof={}
    for i in range(9):
        m=dict(m,generation=str(i)*32,started=int(time.time())-9+i)
        proof=dict(generation=m['generation'],fingerprint=b.fingerprint(m),started=m['started'])
        b.publish(tmp_path/(m['generation']+'.receipt'),proof)
        f=tmp_path/(m['generation']+'.sparsebundle')/'snapshot'
        f.mkdir(parents=True)
        b.publish(f/b.META,m)
    b.publish(tmp_path/'latest.json',proof)
    @contextmanager
    def fake_image(path,*,readonly):
        assert readonly
        yield path
    monkeypatch.setattr(c,'image',fake_image)
    with pytest.raises(RuntimeError):
        c.retain()
    assert len(list(tmp_path.glob('*.receipt')))==9
    monkeypatch.setattr(c,'check_receipt',lambda *a:None)
    c.retain()
    assert len(list(tmp_path.glob('*.receipt')))==7
    assert first.is_dir()
    assert not (tmp_path/('0'*32+'.sparsebundle')).exists()


def test_pg15_identity_preserves_no_login_bootstrap_and_admin():
    roles=(b'CREATE ROLE trading_bootstrap_admin;\n'
           b'ALTER ROLE trading_bootstrap_admin WITH SUPERUSER NOLOGIN;\n'
           b'CREATE ROLE trading_migration_admin;\n'
           b'ALTER ROLE trading_migration_admin WITH SUPERUSER LOGIN;\n')
    restored=c.role_sql(roles)
    assert restored==roles.split(b'\n',1)[1]
    for bad in (roles+roles,restored,roles.replace(b'NOLOGIN',b'LOGIN'),
                roles.replace(b'CREATE ROLE trading_migration_admin;',b'')):
        with pytest.raises(RuntimeError):
            c.role_sql(bad)


def test_old_sentinel_result_cannot_retire_a_generation(tmp_path):
    m=manifest(b'backup')
    m['audit']={'grant_format':2}
    proof=dict(fingerprint=b.fingerprint(m))
    b.publish(tmp_path/'verified.json',proof)
    assert not c.proven_identity(tmp_path,m)
    proof.update(bootstrap_oid=10,proof_version=2)
    b.publish(tmp_path/'verified.json',proof)
    assert c.proven_identity(tmp_path,m)
    assert not c.proven_identity(tmp_path,dict(m,started=m['started']-5))


def test_initial_manual_restore_must_pass_full_project_acl_audit(tmp_path):
    m=manifest(b'backup')
    m['audit']={'grants':'example'}
    b.publish(tmp_path/'verified.json',dict(fingerprint=b.fingerprint(m)))
    b.publish(tmp_path/'permissions.json',dict(ok=False,mode='audit',issues=[{'code':'bootstrap_identity_mismatch'}],objects_checked=1385))
    assert not c.proven_identity(tmp_path,m)
    b.publish(tmp_path/'permissions.json',dict(ok=True,mode='audit',issues=[],objects_checked=1385))
    assert c.proven_identity(tmp_path,m)


def test_busy_poll_requires_previous_receipt_and_never_marks_new_generation(tmp_path, monkeypatch, capsys):
    import json
    tmp_path.chmod(0o700)
    monkeypatch.setattr(c, 'VAULT', tmp_path)
    old = dict(generation='a'*32, started=int(time.time())-7200, fingerprint='1'*64)
    new = 'b'*32
    monkeypatch.setattr(c, 'remote', lambda action: json.dumps(dict(exporting=new, previous=old)))
    with pytest.raises((OSError, RuntimeError)):
        c.run()
    b.publish(tmp_path/'latest.json', old)
    with pytest.raises(RuntimeError):
        c.run()
    b.publish(tmp_path/(old['generation']+'.receipt'), old)
    image = tmp_path/(old['generation']+'.sparsebundle')
    image.mkdir()
    (image/'Info.plist').touch()
    c.run()
    assert '导出中' in capsys.readouterr().out
    assert b.load_json(tmp_path/'latest.json') == old
    assert not (tmp_path/(new+'.receipt')).exists()


def test_month_end_uses_beijing_time_latest_per_closed_month():
    from datetime import datetime, timezone
    def item(x):
        return int(datetime.fromisoformat(x).replace(tzinfo=timezone.utc).timestamp()), x
    entries=[item(x) for x in ['2026-12-31T16:00','2026-12-31T15:59','2026-12-29T16:00',
                               '2026-01-01T00:00','2025-12-31T15:59']]
    assert c.month_ends(entries) == {'2026-12-31T15:59','2026-01-01T00:00'}


@pytest.mark.parametrize('timeout',[False,True])
def test_interrupted_ssh_resumes_same_generation_and_verifies(tmp_path, monkeypatch, timeout):
    blob = b'abcdef'
    m = manifest(blob)
    calls = []
    def interrupted(action, gen, name, start, *, out):
        assert action == 'fetch' and gen == m['generation']
        calls.append((name, int(start)))
        if len(calls) == 1:
            out.write(blob[:3])
            if timeout:
                raise c.sp.TimeoutExpired('ssh', 1)
            raise c.sp.CalledProcessError(255, 'ssh')
        out.write(blob[int(start):])
    monkeypatch.setattr(c, 'remote', interrupted)
    monkeypatch.setattr(c.time, 'sleep', lambda _: None)
    c.download(tmp_path, m)
    assert calls[:2] == [(b.FILES[0], 0), (b.FILES[0], 3)]
    b.verify_files(tmp_path,m)


@pytest.mark.parametrize('code,expected', [(255,4), (1,1)])
def test_ssh_retry_is_bounded_and_never_retries_server_rejection(tmp_path,monkeypatch,code,expected):
    attempts=[]
    def broken(*args,out):
        attempts.append(args)
        raise c.sp.CalledProcessError(code,'ssh')
    monkeypatch.setattr(c,'remote',broken)
    monkeypatch.setattr(c.time,'sleep',lambda _:None)
    with pytest.raises(c.sp.CalledProcessError):
        c.download(tmp_path,manifest(b'abcdef'))
    assert len(attempts)==expected
    assert not (tmp_path/b.FILES[0]).exists()
