"""备份必须经过独立恢复，不得把空压缩包或旧回执当作成功。"""
import hashlib
import json
from pathlib import Path
import time

import pytest

from database.postgres.scripts import trading_backup as b


@pytest.fixture
def target(tmp_path):
    tmp_path.chmod(0o700)
    return tmp_path


def stage(root, *, bad=False):
    def emit(dst):
        (dst/b.DB).write_bytes(b'archive')
        (dst/b.BULK).write_bytes(b'bulk')
        (dst/b.ROLES).write_bytes(b'roles')
        if bad:
            raise RuntimeError('pg_dump')
        return {'started':int(time.time())-15,'tables':725}
    return b.stage(root,emit)


def test_partial_is_not_ready(target):
    with pytest.raises(RuntimeError):
        stage(target,bad=True)
    assert b.current(target) is None
    assert not list(target.glob('*.partial'))


def test_no_overwrite_and_receipt_retries(target):
    m=stage(target)
    with pytest.raises(RuntimeError):
        stage(target)
    assert b.current(target)==m
    b.confirm(target,m['generation'],b.fingerprint(m))
    assert b.current(target) is None
    b.confirm(target,m['generation'],b.fingerprint(m))
    assert b.last(target)['manifest']==m
    assert not (target/'ready').exists()


@pytest.mark.parametrize('fault',['generation','hash','role','db','future','stale','foreign'])
def test_wrong_generation_or_corruption_preserves_ready(target,fault):
    m=stage(target)
    gen=m['generation']
    digest=b.fingerprint(m)
    if fault=='generation':gen='0'*32
    if fault=='hash':digest='0'*64
    if fault in ('role','db'):
        (target/'ready'/(b.DB if fault=='db' else b.ROLES)).write_bytes(b'invalid')
    if fault in ('future','stale'):
        m['started']=int(time.time())+(10000 if fault=='future' else -200000)
        (target/'ready'/b.META).write_text(json.dumps(m))
        digest=b.fingerprint(m)
    if fault=='foreign':(target/'ready'/'external').touch()
    with pytest.raises((ValueError,RuntimeError)):
        b.confirm(target,gen,digest)
    assert (target/'ready'/b.DB).is_file()
    assert not b.last(target)


def test_fail_before_second_generation_and_reject_old_ack(target,monkeypatch):
    first=stage(target)
    ts=time.time()
    b.confirm(target,first['generation'],b.fingerprint(first))
    monkeypatch.setattr(time,'time',lambda:ts+50)
    second=stage(target)
    with pytest.raises(RuntimeError):
        b.confirm(target,first['generation'],b.fingerprint(first))
    assert b.current(target)==second


def test_after_receipt_before_cleanup_recover(target,monkeypatch):
    m=stage(target)
    with monkeypatch.context() as ctx:
        ctx.setattr(b,'retire',lambda *a: (_ for _ in ()).throw(OSError()))
        with pytest.raises(OSError):
            b.confirm(target,m['generation'],b.fingerprint(m))
    assert b.last(target)['manifest']==m
    b.confirm(target,m['generation'],b.fingerprint(m))
    assert not (target/'ready').exists()


def test_limit_preserves_free_space(target,monkeypatch):
    monkeypatch.setattr(b,'free',lambda p:b.RESERVE+1)
    with pytest.raises(RuntimeError):
        b.room(target,2,0)
    monkeypatch.setattr(b,'free',lambda p:b.RESERVE*10)
    with pytest.raises(RuntimeError):
        b.room(target,1,b.CAP)


def test_failed_exporter_must_not_be_accepted_even_with_valid_bytes(tmp_path):
    with pytest.raises(RuntimeError):
        b.stream(['sh','-c','printf "abc";exit 5'],tmp_path/b.DB,b'abc')


def test_empty_export_must_fail(tmp_path):
    with pytest.raises(RuntimeError):
        b.stream(['true'],tmp_path/b.DB,b'abc')


def test_consistent_source_and_destination_metadata():
    fixture={'started':100,'tables':725,'audit':{'roles':'a'},'rows':{'risk':1},'approval':4,'watermark':55}
    b.compare(fixture,fixture)
    for key in ['tables','audit','rows','approval','watermark']:
        with pytest.raises(RuntimeError):
            b.compare(fixture,{**fixture,key:None})



def test_cron_entrypoint_uses_only_verified_exporter():
    script=Path('database/postgres/scripts/backup-postgres.sh').read_text()
    assert "pipefail" in script
    assert "trading_backup.py" in script
    assert "postgres-db " not in script and "gzip >" not in script
    assert "find " not in script and "create" in script


def test_expired_copy_requires_explicit_archive_ack_never_counts_as_fresh(target,monkeypatch):
    first=stage(target)
    old=time.time()
    monkeypatch.setattr(time,'time',lambda:old+b.TTL+1)
    auth=(first['generation'],b.fingerprint(first))
    with pytest.raises(RuntimeError):
        b.confirm(target,*auth)
    b.confirm(target,*auth,archived=True)
    assert not b.current(target)
    with pytest.raises(RuntimeError):
        b.identity(b.last(target)['manifest'])
    new=stage(target)
    with pytest.raises(RuntimeError):
        b.confirm(target,new['generation'],b.fingerprint(new),archived=True)
    assert b.current(target)==new


def test_fail_on_future_even_in_archive_mode(target):
    m=stage(target)
    m['started']+=10000
    b.publish(target/'ready'/b.META,m)
    with pytest.raises(RuntimeError):
        b.confirm(target,m['generation'],b.fingerprint(m),archived=True)


def test_zero_exit_invalid_header_and_tiny_stream_rejected(tmp_path):
    with pytest.raises(RuntimeError):
        b.stream(['printf','abc'],tmp_path/b.DB,b'abc',minimum=10)


def test_resume_after_rename_and_before_unlink(target,monkeypatch):
    m=stage(target)
    original=Path.unlink
    def crash(path,*a,**kw):
        if path.name==b.DB:
            raise OSError
        original(path,*a,**kw)
    with monkeypatch.context() as c:
        c.setattr(Path,'unlink',crash)
        with pytest.raises(OSError):
            b.confirm(target,m['generation'],b.fingerprint(m))
    b.recover(target)
    assert not list(target.glob('accepted-*'))


def test_partial_intent_only_own_files(target):
    for key in ('a','b'):
        path=target/(key*32+'.partial')
        path.mkdir(mode=0o700)
        (path/b.DB).write_bytes(b'partial')
    b.publish(target/'writing.json',{'generation':'a'*32})
    b.recover(target)
    assert not (target/('a'*32+'.partial')).exists()
    assert (path/b.DB).read_bytes()==b'partial'


def test_unfinished_private_manifest_has_no_random_name(target,monkeypatch):
    calls=[]
    publish=b.publish
    def track(path,obj):
        calls.append(path.name)
        publish(path,obj)
    monkeypatch.setattr(b,'publish',track)
    m=stage(target)
    assert b.META not in calls
    d=target/(m['generation']+'.partial')
    (target/'ready').rename(d)
    (d/b.META).write_bytes(b'{')
    b.publish(target/'writing.json',{'generation':m['generation']})
    b.recover(target)
    assert not d.exists()


def test_bulk_is_data_only_positive_list_and_normal_dump_excludes_it():
    assert set(b.FILES)=={b.DB,b.ROLES,b.BULK}
    assert b.BULK_TABLES==('hrs.hrs_decision_evidence','trading.hrs_equity_evidence','trading.income_ingestion_attempt',
               'hrs.hrs_public_bodies','trading.hrs_equity_parts')
    core=b.dump_flags(False)
    big=b.dump_flags(True)
    assert big.split()==['--data-only']+['--table='+n for n in b.BULK_TABLES]
    assert core.split()==['--exclude-table-data='+n for n in b.BULK_TABLES]


def test_no_ready_without_both_streams(target):
    def bad(folder):
        (folder/b.ROLES).write_bytes(b'roles')
        (folder/b.DB).write_bytes(b'core')
        return {'started':int(time.time())}
    with pytest.raises((RuntimeError,OSError)):
        b.stage(target,bad)
    assert not b.current(target)


def test_effective_audit_normalizes_postgres_defaults_without_hiding_extra_grants():
    assert 'acldefault' in b.AUDIT and 'grant_format' in b.AUDIT
    assert 'acldefault' not in b.RAW_AUDIT
    def source(k,kind,raw):
        return dict(k=k,kind=kind,owner='owner',raw=raw,is_null=False)
    def digest(rows):
        return hashlib.md5(('\n'.join(r['k'].replace('.','/')+'/'+r['kind']+'/owner/'+r['raw'] for r in rows)).encode()).hexdigest()
    old=[source('trading.e','r','owner=arwdDxt/owner'),source('trading.seq','S','owner=rwU/owner')]
    new=[dict(row,raw='',is_null=True) for row in old]
    assert b.compare_initial_grants(old,new,digest(old),digest(new))==2
    for flags in ({'is_null':False},{'is_null':None},{}):
        empty=[{**{k:v for k,v in new[0].items() if k!='is_null'},**flags},new[1]]
        with pytest.raises(RuntimeError):
            b.compare_initial_grants(old,empty,digest(old),digest(empty))
    for acl in ('other=r/owner','owner=r/owner','owner=arwdDxt/owner,other=r/owner'):
        wrong=[dict(old[0],raw=acl),old[1]]
        with pytest.raises(RuntimeError):
            b.compare_initial_grants(wrong,new,digest(wrong),digest(new))
    with pytest.raises(RuntimeError):
        b.compare_initial_grants(old,new,digest(new),digest(new))


def test_busy_ready_only_during_fresh_export(target, monkeypatch, capsys):
    monkeypatch.setattr(b, 'ROOT', target)
    m = stage(target)
    b.confirm(target, m['generation'], b.fingerprint(m))
    gen = 'a'*32
    with b.exclusive(target):
        with pytest.raises((OSError, RuntimeError)):
            b.main(['ready'])
        b.publish(target/'writing.json', dict(generation=gen))
        (target/(gen+'.partial')).mkdir(mode=0o700)
        b.main(['ready'])
        pending = json.loads(capsys.readouterr().out)
        assert set(pending) == {'exporting', 'previous'}
        assert pending['previous']['fingerprint'] == b.fingerprint(m)
        assert pending['exporting'] == gen
        now = time.time()
        monkeypatch.setattr(b.time, 'time', lambda: now+15000)
        with pytest.raises(RuntimeError):
            b.main(['ready'])
        monkeypatch.setattr(b.time, 'time', lambda: now+37*3600)
        with pytest.raises(RuntimeError):
            b.main(['ready'])


def queued(target, monkeypatch, days):
    stamp = 1700000000 + days * 86400
    monkeypatch.setattr(time, 'time', lambda: stamp)

    def produce(folder, *, prior):
        assert prior == sum((target / name / f).stat().st_size
                            for name in ['ready', *(p.name for p in target.glob('queued-*'))]
                            if (target / name).exists() for f in b.FILES)
        for f in b.FILES:
            (folder / f).write_bytes(str(stamp).encode())
        return dict(started=stamp, tables=725)

    monkeypatch.setattr(b, 'emit', produce)
    return b.create_daily(target)


def test_offline_mac_fifo_with_expired_head_and_no_overwrite(target, monkeypatch):
    first, second, third = [queued(target, monkeypatch, i) for i in range(3)]
    assert b.current(target) == first and b.last(target) is None
    with pytest.raises(RuntimeError):
        queued(target, monkeypatch, 3)
    with pytest.raises(RuntimeError):
        b.confirm(target, third['generation'], b.fingerprint(third))
    with pytest.raises(RuntimeError):
        b.confirm(target, first['generation'], b.fingerprint(first))
    for m in (first, second, third):
        assert b.current(target) == m
        b.verify_files(target/'ready', m)
        b.confirm(target, m['generation'], b.fingerprint(m), archived=m is not third)
        assert b.last(target)['expired'] == (m is not third)
    assert not b.current(target) and not list(target.glob('queued-*'))


def test_offline_recovery_after_queue_promotion_interrupted(target, monkeypatch):
    first, second = [queued(target, monkeypatch, i) for i in range(2)]
    with monkeypatch.context() as c:
        original = Path.rename
        def crash(path, other):
            if path.name.startswith('queued-'):
                raise OSError('interrupted')
            return original(path, other)
        c.setattr(Path,'rename',crash)
        with pytest.raises(OSError):
            b.confirm(target, first['generation'], b.fingerprint(first))
    b.recover(target)
    assert b.current(target) == second and b.last(target)['manifest'] == first
    b.verify_files(target/'ready', second)


def test_queue_rejects_duplicate_day_and_aggregate_overflow(target, monkeypatch):
    first = queued(target, monkeypatch, 0)
    with pytest.raises(RuntimeError):
        queued(target, monkeypatch, 0)
    monkeypatch.setattr(b, 'CAP', 50)
    with pytest.raises(RuntimeError):
        queued(target, monkeypatch, 1)
    assert b.current(target) == first and not list(target.glob('queued-*'))
