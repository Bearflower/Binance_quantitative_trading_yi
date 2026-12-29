"""专用 PostgreSQL 15 只读导出。只有异机恢复确认后才回收同代暂存。"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile
import time

ROOT = Path('/backups/trading-platform')
COMPOSE = Path('/root/trading_system/.deploy_tmp/compose_deploy.lock')
DB, ROLES, META = 'database.dump.zst', 'roles.sql', 'manifest.json'
BULK = 'hrs.dump.zst'
FILES = (DB,ROLES,BULK)
BULK_TABLES = ('hrs.hrs_decision_evidence','trading.hrs_equity_evidence','trading.income_ingestion_attempt',
               'hrs.hrs_public_bodies','trading.hrs_equity_parts')
RESERVE = 6 * 2**30
CAP = 4 * 2**30
TTL = 36 * 3600
BINS = ['docker','exec','-i','-e',
        'PGOPTIONS=-c default_transaction_read_only=on -c lock_timeout=3000 '
        '-c statement_timeout=14400000 -c idle_in_transaction_session_timeout=14800000 '
        '-c max_parallel_workers_per_gather=0',
        'trading_system-postgres','nice','-n','15','ionice','-c','3','timeout','14600']
USER = ['-U','trading_migration_admin','-w']
TABLES = ('trading.historical_risk_acceptance','trading.classic_account_risk_point',
          'trading.strategy_risk_active','trading.entry_risk_reservation',
          'trading.entry_protocol_runtime_event','hrs.hrs_decision_evidence',
          'trading.hrs_equity_evidence','trading.income_ingestion_attempt')
RAW_AUDIT = """SELECT json_build_object(
'owner',pg_get_userbyid(datdba),'db_acl',md5(coalesce((SELECT string_agg(a::text,',' ORDER BY a::text COLLATE "C") FROM unnest(datacl) a),'')),
'roles',(SELECT md5(string_agg(concat_ws('/',rolname,rolsuper,rolinherit,rolcreaterole,rolcreatedb,rolcanlogin,rolreplication,rolbypassrls,rolconnlimit),',' ORDER BY rolname COLLATE "C")) FROM pg_roles WHERE rolname !~ '^pg_' AND rolname<>'restore_sentinel'),
'grants',(SELECT md5(string_agg(concat_ws('/',n.nspname,c.relname,c.relkind,pg_get_userbyid(c.relowner),coalesce((SELECT string_agg(x::text,',' ORDER BY x::text COLLATE "C") FROM unnest(c.relacl) x),'')),E'\\n' ORDER BY n.nspname COLLATE "C",c.relname COLLATE "C")) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relkind in ('r','p','v','S','m','f') AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_%'),
'role_count',(SELECT count(*) FROM pg_roles WHERE rolname !~ '^pg_' AND rolname<>'restore_sentinel'),
'indexes',(SELECT count(*) FROM pg_index i JOIN pg_class c ON c.oid=i.indrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND i.indisvalid),
'acceptance', (select md5(string_agg(receipt_sha256,',' order by receipt_sha256)) from trading.historical_risk_acceptance)
) FROM pg_database WHERE datname=current_database()"""
# PG 会将显式默认所有者权限恢复为 NULL ACL。按对象类型展开后再比较。
AUDIT = RAW_AUDIT.replace("'grants',", "'grant_format',2,'grants',").replace(
    'unnest(c.relacl)', "unnest(coalesce(c.relacl,acldefault(CASE WHEN c.relkind='S' "
    "THEN 's'::\"char\" ELSE 'r'::\"char\" END,c.relowner)))")
INITIAL_ROWS = """SELECT json_build_object('k',n.nspname||'.'||c.relname,'kind',c.relkind,
'owner',pg_get_userbyid(c.relowner),'is_null',c.relacl IS NULL,'raw',coalesce((SELECT string_agg(x::text,',' ORDER BY x::text COLLATE "C")
FROM unnest(c.relacl) x),'')) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
WHERE c.relkind in ('r','p','v','S','m','f') AND n.nspname NOT IN ('pg_catalog','information_schema')
AND n.nspname NOT LIKE 'pg_%' ORDER BY n.nspname COLLATE "C",c.relname COLLATE "C" """


def compare_initial_grants(before,after,source_hash,destination_hash):
    """首份快照使用原始 ACL 摘要。两边先重建各自的原摘要，逐项仅允许显式默认转为隐式。"""
    def keyed(rows,expected):
        lines=[]
        entries={}
        for row in rows:
            key=row['k']
            require(key.count('.')==1 and key not in entries,'旧版权限对象名歧义')
            require(type(row.get('is_null')) is bool and (row['is_null']==(row['raw']=='')),
                    '首份权限证据无法区分空授权和默认权限')
            parts=(key.replace('.','/'),row['kind'],row['owner'],row['raw'])
            entries[key]=parts
            lines.append('/'.join(parts))
        require(hashlib.md5('\n'.join(lines).encode()).hexdigest()==expected,'权限明细与原快照不符')
        return entries
    left=keyed(before,source_hash)
    right=keyed(after,destination_hash)
    require(left.keys()==right.keys() and left,'权限范围变化')
    count=0
    for k,old in left.items():
        new=right[k]
        if old==new:
            continue
        _,kind,owner,acl=old
        default={'r':'arwdDxt','S':'rwU'}.get(kind)
        require(old[:3]==new[:3] and default and re.fullmatch('[a-z_][a-z0-9_]*',owner)
                and acl==f'{owner}={default}/{owner}' and new[3]=='','对象权限发生实质变化')
        count+=1
    return count


TOTAL = """SELECT count(*) FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid
 WHERE c.relkind in ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema')"""


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def summary(query,*,audit=AUDIT):
    # Keep legacy backups comparable. New physical dependency tables must be
    # counted in the same snapshot as their referencing events.
    optional = ('hrs.hrs_public_bodies', 'trading.hrs_equity_parts')
    extra = tuple(t for t in optional if query("SELECT (to_regclass('"+t+"') IS NOT NULL)::int") == '1')
    return dict(tables=int(query(TOTAL)),audit=json.loads(query(audit)),
                rows={name:int(query('SELECT count(*) FROM '+name)) for name in TABLES+extra},
                approval=int(query('SELECT max(revision) FROM trading.historical_risk_acceptance')),
                watermark=int(query('SELECT max(sample_time_ms) FROM trading.classic_account_risk_point')))


def compare(expected, actual):
    for k in ('tables','audit','rows','approval','watermark'):
        require(expected.get(k) and expected[k]==actual.get(k), '恢复核对失败 '+k)


def free(folder):
    v=os.statvfs(folder)
    return v.f_bavail*v.f_frsize


def room(folder, chunk, total):
    require(free(folder)>=RESERVE+chunk and total+chunk<=CAP,'空间不足或达到归档限额')


def regular(path):
    s=path.lstat()
    require(stat.S_ISREG(s.st_mode) and s.st_nlink==1 and s.st_uid==os.geteuid(),
            '不是本任务的独立文件')
    return s.st_size


def secure_dir(folder):
    s=folder.lstat()
    require(folder.resolve()==folder and stat.S_ISDIR(s.st_mode) and s.st_uid==os.geteuid()
            and stat.S_IMODE(s.st_mode)==0o700, '私有目录权限或身份异常')


def digest(path):
    require(regular(path)>0,'文件为空')
    h=hashlib.sha256()
    with path.open('rb') as f:
        for buf in iter(lambda:f.read(1024*1024),b''):
            h.update(buf)
    return h.hexdigest()


def sync(folder):
    fd=os.open(folder,os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def encode(obj):
    return json.dumps(obj,sort_keys=True,separators=(',',':'),allow_nan=False).encode()


def fingerprint(obj):
    return hashlib.sha256(encode(obj)).hexdigest()


def publish(path,obj):
    with NamedTemporaryFile(dir=path.parent,delete=False) as f:
        temp=Path(f.name)
        try:
            f.write(encode(obj))
            f.flush()
            os.fsync(f.fileno())
            os.replace(temp,path)
            sync(path.parent)
        finally:
            temp.unlink(missing_ok=True)


def stream(args,path,magic,minimum=1,prior=0):
    size=0
    with path.open('xb') as out, subprocess.Popen(
            args,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE) as proc:
        try:
            while True:
                block=proc.stdout.read(512*1024)
                if not block:
                    break
                if not size:
                    require(block.startswith(magic),'无效的导出文件头')
                room(path.parent,len(block),prior+size)
                out.write(block)
                size+=len(block)
            require(proc.wait()==0 and size>=minimum,'导出进程失败或写入空文件')
            out.flush()
            os.fsync(out.fileno())
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()


def dump_flags(bulk):
    if bulk:
        return '--data-only ' + ' '.join('--table='+name for name in BULK_TABLES)
    return ' '.join('--exclude-table-data='+name for name in BULK_TABLES)


def emit(folder, *, prior=0):
    room(folder,2 * 2**30,0)  # 开始时至少 8 GiB，写入时每块保留 6 GiB。
    stream(BINS+['pg_dumpall',*USER,'--roles-only','--no-role-passwords'],
           folder/ROLES,b'--',prior=prior)
    require(b'CREATE ROLE ' in (folder/ROLES).read_bytes() and
            b'dump complete' in (folder/ROLES).read_bytes(),'角色不完整')
    cmd=BINS+['psql','-XqAt','-v','ON_ERROR_STOP=1',*USER,'-d','trading_platform']
    with subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as ctl:
        def query(s):
            ctl.stdin.write(s+';\n')
            ctl.stdin.flush()
            result=ctl.stdout.readline().strip()
            require(result,'快照提前关闭')
            return result
        try:
            snap=query('BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY; SELECT pg_export_snapshot()')
            require(re.fullmatch('[a-fA-F0-9-]{8,80}',snap),'快照无效')
            require(query('show transaction_read_only')=='on' and
                    query('select current_database()')=='trading_platform' and
                    query('show server_version').startswith('15.'),'数据库身份或版本变化')
            source=summary(query)
            source.update(started=int(query('select floor(extract(epoch from now()))::bigint')),
                          version=query('show server_version'),database='trading_platform')
            # 同一次快照的 custom 格式由容器内单线程压缩，避免未压缩内容写盘。
            # 慢段只允许三张证据表，不能让长时间的共享锁阻断条件单表的定期检查。
            used=prior+regular(folder/ROLES)
            for name in (DB,BULK):
                flags=dump_flags(name==BULK)
                deadline=180 if name==DB else 14400
                pipe=(f'set -o pipefail; timeout {deadline} pg_dump -Fc -Z0 {flags} '
                      '--lock-wait-timeout=4s --snapshot="$1" -U trading_migration_admin -w '
                      '-d trading_platform | zstd --single-thread -1 --long=24 -q -c')
                stream(BINS+['sh','-ec',pipe,'backup',snap],folder/name,
                       bytes.fromhex('28b52ffd'),minimum=1024,prior=used)
                used+=regular(folder/name)
            require(query('select 1')=='1','快照会话丢失')
        finally:
            ctl.stdin.close()
        require(ctl.wait(timeout=15)==0,'读取清单失败')
    return source


def load_json(path):
    require(0<regular(path)<65536,'回执大小无效')
    return json.loads(path.read_bytes())


def current(root):
    folder=root/'ready'
    if not folder.exists() and not folder.is_symlink():
        return None
    secure_dir(folder)
    return load_json(folder/META)


def last(root):
    path=root/'restored.json'
    return load_json(path) if path.exists() else None


def identity(manifest,*,fresh=True):
    require(re.fullmatch('[a-f0-9]{32}',manifest['generation']),'归档代次无效')
    require(type(manifest['started']) is int and 0<manifest['started']<=time.time() and
            (not fresh or time.time()-manifest['started']<=TTL),
            '源快照过期或时间异常')


def pending(root):
    """Only complete generations count. Directory names never decide the order."""
    rows = []
    for path in [root/'ready', *root.glob('queued-*')]:
        if path.name == 'ready' and not path.exists() and not path.is_symlink():
            continue
        secure_dir(path)
        m = load_json(path/META)
        identity(m, fresh=False)
        require(path.name in ('ready', 'queued-'+m['generation']), '待取目录身份不符')
        require({p.name for p in path.iterdir()} == {*FILES, META}, '待取文件清单异常')
        for name in FILES:
            require(regular(path/name) == m['files'][name]['bytes'] > 0, '待取文件大小异常')
        rows.append((path, m))
    rows.sort(key=lambda pair: pair[1]['started'])
    require(len({m['generation'] for _, m in rows}) == len(rows)
            and len({m['started'] for _, m in rows}) == len(rows), '待取代次重复')
    if rows and (root/'ready').exists():
        require(rows[0][0].name == 'ready', '待取顺序异常')
    return rows


def promote(root):
    if current(root) is not None:
        return
    rows = pending(root)
    if rows:
        path, m = rows[0]
        ack = last(root)
        require(not ack or m['started'] > ack['manifest']['started'], '禁止恢复点倒退')
        verify_files(path, m)
        path.rename(root/'ready')
        sync(root)


def create_daily(root):
    # Called under the original export and backup locks. At most three pending
    # snapshots, sharing the ORIGINAL 4 GiB payload cap and 6 GiB free floor.
    secure_dir(root)
    recover(root)
    rows = pending(root)
    require(len(rows) < 3, '待取备份已达三代，检查异机接收')
    prior = sum(m['files'][f]['bytes'] for _, m in rows for f in FILES)
    if rows:
        previous = rows[-1][1]['started']
        require((time.time()+28800)//86400 > (previous+28800)//86400, '当日已有待取备份')
    return stage(root, lambda folder: emit(folder, prior=prior), backlog=rows)


def recover(root):
    """只在独占锁内按写入意图和最后回执完成中断的收尾。"""
    ack=last(root)
    if ack:
        m=ack['manifest']
        identity(m,fresh=False)
        if (root/('accepted-'+m['generation'])).exists() or current(root)==m:
            retire(root,m)
    intent=root/'writing.json'
    if intent.exists():
        gen=load_json(intent)['generation']
        require(re.fullmatch('[a-f0-9]{32}',gen),'写入意图错误')
        path=root/(gen+'.partial')
        if path.exists() or path.is_symlink():
            secure_dir(path)
            require({p.name for p in path.iterdir()}<={META,*FILES},'暂存目录有未知文件')
            for f in path.iterdir():
                regular(f)
                f.unlink()
            path.rmdir()
        intent.unlink()
        sync(root)
    promote(root)


def stage(root,producer,*,backlog=None):
    secure_dir(root)
    recover(root)
    if backlog is None:
        require(current(root) is None,'有待取归档，拒绝覆盖，须检查异机回执')
    else:
        require(backlog == pending(root) and len(backlog) < 3, '待取队列变化')
    generation=secrets.token_hex(16)
    partial=root/(generation+'.partial')
    require(not partial.exists() and not partial.is_symlink(),'暂存路径冲突')
    publish(root/'writing.json',dict(generation=generation))
    partial.mkdir(mode=0o700)
    try:
        info=producer(partial)
        info.update(generation=generation,files={n:dict(bytes=regular(partial/n),
                    sha256=digest(partial/n)) for n in FILES})
        identity(info)
        prev=last(root)
        require(not prev or info['started']>prev['manifest']['started'],'快照没有前进')
        # 只有目录重命名才可见。未发布前固定文件名，断电后可按写入意图回收。
        with (partial/META).open("xb") as f:
            f.write(encode(info))
            f.flush()
            os.fsync(f.fileno())
        sync(partial)
        destination = root/'ready'
        if backlog:
            require(info['started'] > backlog[-1][1]['started'], '待取快照没有前进')
            require(sum(m['files'][n]['bytes'] for m in [info, *(v for _,v in backlog)]
                        for n in FILES) <= CAP, '待取总量超过限额')
            destination = root/('queued-'+generation)
        require(not destination.exists() and not destination.is_symlink(), '待取路径冲突')
        partial.rename(destination)
        sync(root)
        return info
    finally:
        recover(root)


def verify_files(folder,m):
    require(set(m['files'])==set(FILES),'归档清单不完整')
    for name,entry in m['files'].items():
        require(regular(folder/name)==entry['bytes'] and digest(folder/name)==entry['sha256'],
                '归档大小或摘要不同')


def retire(root,manifest):
    # 回执已经持久化才允许进入这里。崩溃后可仅回收本代还存在且匹配的文件。
    retired=root/('accepted-'+manifest['generation'])
    if not retired.exists():
        if not (root/'ready').exists():
            return
        require(current(root)==manifest,'不能回收其他代次')
        (root/'ready').rename(retired)
        sync(root)
    secure_dir(retired)
    for n in (*FILES,META):
        path=retired/n
        if path.exists():
            if n==META:
                require(load_json(path)==manifest,'清单变化')
            else:
                require(digest(path)==manifest['files'][n]['sha256'],'归档变化')
            path.unlink()
    retired.rmdir()
    sync(root)


def confirm(root,gen,checksum,*,archived=False):
    m=current(root)
    old=last(root)
    if old and old['manifest']['generation']==gen:
        require((not m or m==old['manifest']) and fingerprint(old['manifest'])==checksum,
                '重试回执不一致')
        retire(root,old['manifest'])
        promote(root)
        return
    require(m and m['generation']==gen and fingerprint(m)==checksum,'不是当前代次')
    identity(m,fresh=not archived)
    require(not archived or time.time()-m['started']>TTL,'未过期归档禁止按过期处置')
    require(not old or m['started']>old['manifest']['started'],'回执不能后退')
    folder=root/'ready'
    require({p.name for p in folder.iterdir()}=={*FILES,META},'存在非归档文件')
    verify_files(folder,m)
    publish(root/'restored.json',dict(manifest=m,verified=int(time.time()),expired=archived))
    retire(root,m)
    promote(root)


class BackupBusy(BlockingIOError):
    pass


def exporting(root):
    # Only report contention while the writer owns an unfinished generation.
    marker=root/'writing.json'
    gen=load_json(marker)['generation']
    require(re.fullmatch('[a-f0-9]{32}',gen) and current(root) is None,'导出代次无效')
    secure_dir(root/(gen+'.partial'))
    previous=last(root)
    require(previous,'尚无已恢复副本')
    m=previous['manifest']
    identity(m)
    started=marker.lstat().st_mtime
    require(gen!=m['generation'] and m['started']<started and 0<=time.time()-started<14800,
            '写入意图超时或冲突')
    return dict(exporting=gen,previous=dict(generation=m['generation'],started=m['started'],
                                           fingerprint=fingerprint(m)))


@contextmanager
def exclusive(root):
    secure_dir(root)
    fd=os.open(root/'lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    with os.fdopen(fd,'r+b') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BackupBusy from exc
        yield


def main(args):
    os.umask(0o077)
    action,*rest=args
    if action=='create':
        require(not rest,'无效导出参数')
        with COMPOSE.open('r+b') as lock:
            require(COMPOSE.resolve()==COMPOSE and os.path.samestat(os.fstat(lock.fileno()),COMPOSE.stat()),
                    '发布锁身份异常')
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            with exclusive(ROOT):
                m=create_daily(ROOT)
                print('导出已暂存，等待异机恢复核对',m['generation'],m['files'][DB]['bytes'])
    elif action=='ready':
        try:
            with exclusive(ROOT):
                recover(ROOT)
                m=current(ROOT)
                if not m:
                    ack=last(ROOT)
                    require(ack,'没有可拉取备份或有效回执')
                    verified=ack['manifest']
                    identity(verified)
                    m={'confirmed':dict(generation=verified['generation'],started=verified['started'],
                                        fingerprint=fingerprint(verified))}
                print(encode(m).decode())
        except BackupBusy:
            print(encode(exporting(ROOT)).decode())
    elif action=='fetch':
        gen,name,pos=rest
        with exclusive(ROOT):
            m=current(ROOT)
            require(m and gen==m['generation'] and name in FILES,'拉取代次不匹配')
            path=ROOT/'ready'/name
            require(0<=int(pos)<=regular(path)==m['files'][name]['bytes'],'断点无效')
            with path.open('rb') as src:
                src.seek(int(pos))
                for chunk in iter(lambda:src.read(512*1024),b''):
                    sys.stdout.buffer.write(chunk)
    elif action in ('verified','archived'):
        with exclusive(ROOT):
            confirm(ROOT,*rest,archived=action=='archived')
            print('过期副本完成验证，仍需新备份' if action=='archived' else '异机恢复回执已核对',rest[0])
    else:
        raise ValueError('未知操作')


if __name__=='__main__':
    def stop(*_):
        raise TimeoutError('备份超时或中止')
    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGALRM,stop)
    signal.alarm(14800)
    try:
        main(sys.argv[1:])
    except Exception as exc:
        print(time.strftime('%F %T'),'数据库备份失败',type(exc).__name__,
              str(exc) if type(exc) is RuntimeError else '',file=sys.stderr)
        sys.exit(1)
