"""macOS 异机接收和真实还原。敏感内容只落在独立的加密映像内。"""
import contextlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess as sp
import sys
import tempfile
import time
import signal

if __package__:
    from . import trading_backup as b
else:
    sys.path.insert(0,str(Path(__file__).resolve().parent))
    import trading_backup as b

VAULT = Path.home()/'.local/share/trading-recovery/pg15'
KEY = Path.home()/'.config/trading-recovery/isolated.key'
PG = Path('/opt/homebrew/opt/postgresql@15/bin')
ZSTD = '/opt/homebrew/bin/zstd'
REMOTE = '/root/database/postgres/scripts/backup-postgres.sh'
HDI = '/usr/bin/hdiutil'
GIB = 2**30


def validate(m):
    b.identity(m,fresh=False)
    b.require(set(m['files'])==set(b.FILES),'缺少归档')
    for item in m['files'].values():
        b.require(type(item['bytes']) is int and 0<item['bytes']<=b.CAP and
                  re.fullmatch('[0-9a-f]{64}',item['sha256']),'归档大小或摘要非法')
    b.require(m['database']=='trading_platform' and m['version'].startswith('15.'),'错误来源')


def remote(*args,out=None):
    host=os.environ['TRADING_BACKUP_HOST']
    b.require(re.fullmatch('root@[a-zA-Z0-9.-]+',host),'备份来源无效')
    b.require(all(re.fullmatch('[a-zA-Z0-9.-]+',a) for a in args),'参数无效')
    result=sp.run(['/usr/bin/ssh','-T','-o','BatchMode=yes','-o','StrictHostKeyChecking=yes',
                   '-o','UpdateHostKeys=no','-o','ConnectTimeout=12','-o','ForwardAgent=no',
                   '-o','ClearAllForwardings=yes','-o','ControlPath=none',
                   '-o','ServerAliveInterval=15','-o','ServerAliveCountMax=3',
                   host,REMOTE,*args],stdin=sp.DEVNULL,stdout=out or sp.PIPE,stderr=sp.DEVNULL,
                  timeout=9000 if out else 300,check=True)
    return result.stdout


def download(folder,m):
    for name in b.FILES:
        path=folder/name
        info=m['files'][name]
        def check(p):
            return b.regular(p)==info['bytes'] and b.digest(p)==info['sha256']
        if path.exists():
            b.require(check(path),'已存在的文件摘要不符')
            continue
        part=folder/(name+'.partial')
        for attempt in range(4):
            offset=b.regular(part) if part.exists() else 0
            b.require(offset<=info['bytes'],'断点超出归档')
            if offset == info['bytes']:
                break
            try:
                with part.open('ab' if part.exists() else 'xb') as out:
                    try:
                        remote('fetch',m['generation'],name,str(offset),out=out)
                    finally:
                        out.flush()
                        os.fsync(out.fileno())
            except (sp.CalledProcessError, sp.TimeoutExpired) as exc:
                if attempt == 3 or (isinstance(exc, sp.CalledProcessError) and exc.returncode != 255):
                    raise
                time.sleep(5 * 2**attempt)
            else:
                break
        if not check(part):
            part.unlink()
            raise RuntimeError('传输不完整或摘要错误')
        part.rename(path)
        b.sync(folder)


def mounted(mount):
    b.require(mount.is_mount() and mount.resolve()==mount and mount.stat().st_uid==os.geteuid(),
              '未挂载到私有映像')
    b.secure_dir(mount)


@contextlib.contextmanager
def image(path,*,create=False,readonly=False,temporary=False,tier=False):
    b.secure_dir(VAULT)
    b.secure_dir(KEY.parent)
    b.require(b.regular(KEY)>40 and KEY.stat().st_mode&0o077==0,'恢复密钥权限异常')
    b.require(not path.is_symlink() and (path.parent==VAULT or (temporary and path.parent.parent==VAULT and path.parent.name.startswith('work-'))),'映像路径无效')
    if create:
        with KEY.open('rb') as key:
            sp.run([HDI,'create','-size','62g' if temporary else '8g','-type','SPARSEBUNDLE','-fs','Case-sensitive APFS',
                    '-volname','TradingPGVerify','-encryption','AES-256','-stdinpass',
                    '-nospotlight',path],stdin=key,stdout=sp.DEVNULL,check=True)
    b.require(path.is_dir() and (path/'Info.plist').is_file(),'映像不存在')
    if tier:
        b.require(path == VAULT/'hrs-daily.sparsebundle','归档挂载目标错误')
    mount=path.parent/('tier-mount' if tier else 'scratch')
    mount.mkdir(exist_ok=True,mode=0o700)
    b.secure_dir(mount)
    b.require(not mount.is_mount() and not any(mount.iterdir()),'挂载位置被占用')
    with KEY.open('rb') as key:
        res=sp.run([HDI,'attach','-nobrowse','-noautoopen','-owners','on','-mountpoint',mount,
                    '-stdinpass','-plist',*(['-readonly'] if readonly else []),path],
                   stdin=key,capture_output=True,check=True)
    try:
        b.require(any(e.get('mount-point')==str(mount)
                      for e in plistlib.loads(res.stdout)['system-entities']),'挂载位置无效')
        if not readonly:
            mount.chmod(0o700)
        mounted(mount)
        yield mount
    finally:
        sp.run([HDI,'detach',mount],check=True,stdout=sp.DEVNULL)


def pg_env(tmp):
    return dict(PATH=str(PG)+':/usr/bin:/bin:/usr/sbin:/sbin',LC_ALL='en_US.UTF-8',
                HOME=str(tmp),TMPDIR=str(tmp),PGCONNECT_TIMEOUT='5',PGAPPNAME='trading_restore_check')


BOOTSTRAP = 'trading_bootstrap_admin'
ADMIN = 'trading_migration_admin'
BOOTSTRAP_CHECK = """SELECT count(*) FROM pg_catalog.pg_authid
    WHERE oid=10 AND rolname='trading_bootstrap_admin' AND rolsuper AND NOT rolcanlogin
    AND rolpassword IS NULL AND NOT EXISTS(
        SELECT 1 FROM pg_catalog.pg_auth_members WHERE roleid=10 OR member=10)
    AND EXISTS(SELECT 1 FROM pg_catalog.pg_roles WHERE rolname='trading_user' AND oid<>10 AND NOT rolsuper)
    AND current_user='trading_migration_admin'"""


def role_sql(raw):
    """initdb 分配 OID 10。只去掉重复创建语句，必须保留原始 NOLOGIN 和全部授权。"""
    create=b'CREATE ROLE trading_bootstrap_admin;'
    lines=raw.splitlines()
    alter=[line for line in lines if line.startswith(b'ALTER ROLE trading_bootstrap_admin WITH ')]
    b.require(lines.count(create)==1 and lines.count(b'CREATE ROLE trading_migration_admin;')==1
              and len(alter)==1 and b'NOLOGIN' in alter[0].rstrip(b';').split()
              and b'SUPERUSER' in alter[0].split(),'角色缺失或初始管理员身份不符')
    return b''.join(line for line in raw.splitlines(keepends=True) if line.rstrip(b'\r\n')!=create)


def restore(folder,m,work=None):
    """只允许全新隔离集群。数据库名、用户、socket 和数据目录都不继承调用环境。"""
    mounted(folder.parent)
    b.secure_dir(folder)
    work=work or folder.parent
    mounted(work)
    validate(m)
    b.verify_files(folder,m)
    b.require(b.free(work)>35*GIB and b.free(VAULT)>40*GIB,'本地演练空间不足')
    start=time.monotonic()
    with tempfile.TemporaryDirectory(dir=work,prefix='drill-') as td, \
         tempfile.TemporaryDirectory(dir='/tmp',prefix='pg-proof-') as sock, \
         (folder/'verify.log').open('ab') as log:
        tmp=Path(td)
        env=pg_env(tmp)
        def call(args,**kw):
            return sp.run(args,env=env,cwd=tmp,stderr=log,check=True,**kw)
        data=tmp/'data'
        owner=BOOTSTRAP
        conn=['-h',str(Path(sock).resolve()),'-p','55483','-U',owner,'-w']
        run=[PG/'psql','-XqAt','-v','ON_ERROR_STOP=1',*conn]
        # 无 TCP，私有套接字，不允许连接网络，关闭归档、逻辑复制及本地自动任务。
        call([PG/'initdb','-D',data,'-U',owner,'--encoding=UTF8','--locale=en_US.UTF-8',
              '--auth-local=trust','--auth-host=reject','--no-sync'],stdout=log,timeout=90)
        opts=(f"-k {Path(sock).resolve()} -p 55483 -c listen_addresses='' -c max_connections=30 "
              "-c unix_socket_permissions=0700 -c max_locks_per_transaction=512 "
              "-c max_wal_senders=0 -c wal_level=minimal -c archive_mode=off "
              "-c max_logical_replication_workers=0 -c jit=off -c autovacuum=off "
              "-c maintenance_work_mem=128MB -c max_wal_size=2GB")
        control=[PG/'pg_ctl','-D',data,'-w']
        try:
            call([*control,'-l',folder/'pg.log','-o',opts,'start'],stdout=log,timeout=90)
            def sql(q,db='trading_platform'):
                return call([*run,'-d',db],input=(q+';\n').encode(),stdout=sp.PIPE,timeout=300).stdout.decode().strip()
            b.require(sql('show data_directory','postgres')==str(data.resolve()),'恢复目标错误')
            b.require(b.regular(folder/b.ROLES)<8*1024**2,'角色脚本过大')
            call([*run,'-d','postgres'],input=role_sql((folder/b.ROLES).read_bytes()),stdout=log,timeout=90)
            # 初始管理员已按原始脚本禁止登录，此后只通过独立迁移角色连接该临时集群。
            conn[conn.index('-U')+1]=ADMIN
            run=[PG/'psql','-XqAt','-v','ON_ERROR_STOP=1',*conn]
            b.require(sql(BOOTSTRAP_CHECK,'postgres')=='1','初始管理员或迁移角色异常')
            # 库、表与普通数据 → 三张大表数据 → 约束和索引。各段都核验解压退出码。
            for name,target,options in (
                (b.DB,'postgres',['--create','--section=pre-data','--section=data']),
                (b.BULK,'trading_platform',['--section=data']),
                (b.DB,'trading_platform',['--section=post-data']),
            ):
                with sp.Popen([ZSTD,'-qdc',folder/name],env=env,cwd=tmp,stdout=sp.PIPE,stderr=log) as proc:
                    try:
                        call([PG/'pg_restore','--exit-on-error',*options,*conn,'-d',target],
                             stdin=proc.stdout,stdout=log,timeout=10800)
                        # pg_restore 可能在压缩帧末尾之前停止消费，继续读到 EOF 以检查帧校验。
                        while proc.stdout.read(1024*1024):
                            pass
                        b.require(proc.wait(timeout=60)==0,'解压不完整')
                    finally:
                        if proc.poll() is None:
                            proc.terminate()
            b.require(sql(BOOTSTRAP_CHECK)=='1','整库恢复后初始管理员身份异常')
            if 'grant_format' not in m['audit']:
                result=b.summary(sql,audit=b.RAW_AUDIT)
                (folder/'grant-dst.jsonl').write_text(sql(b.INITIAL_ROWS))
            else:
                result=b.summary(sql)
            b.publish(folder/'observed.json',result)
            compare_restored(folder,m,result)
            b.require(sql("SELECT count(*) FROM pg_index WHERE NOT indisvalid OR NOT indisready")=='0',
                      '恢复后存在无效索引')
            b.require(sql("SELECT count(*) FROM pg_roles WHERE rolname='trading_user' AND NOT rolsuper")=='1',
                      '运行角色权限异常')
        finally:
            if (data/'postmaster.pid').exists():
                call([*control,'-m','fast','stop'],stdout=log,timeout=120)
    b.publish(folder/'verified.json',dict(fingerprint=b.fingerprint(m),proof_version=2,bootstrap_oid=10,
              seconds=round(time.monotonic()-start,2),
              restored=int(time.time()),tables=result['tables'],indexes=result['audit']['indexes']))



def compare_restored(folder,m,result):
    expected=m['audit']
    actual=result['audit']
    if 'grant_format' not in expected:
        def rows(side):
            p=folder/('grant-'+side+'.jsonl')
            b.require(0<b.regular(p)<4*1024**2,'首份权限证据缺失或过大')
            return [json.loads(line) for line in p.read_bytes().splitlines()]
        count=b.compare_initial_grants(rows('src'),rows('dst'),expected['grants'],actual['grants'])
        b.require(bool(count)==(expected['grants']!=actual['grants']),'权限差异无法核实')
        # 原始结果保留不变，仅从后续严格比较中排除上面已逐项验证的字段。
        def remaining(record):
            return dict(record,audit={k:v for k,v in record['audit'].items() if k!='grants'})
        b.compare(remaining(m),remaining(result))
    else:
        b.compare(m,result)


def proven_identity(folder,m):
    """旧演练用户的回执禁止退役备份。首代另有独立的项目全量权限审计。"""
    path=folder/'verified.json'
    if not path.is_file():
        return False
    proof=b.load_json(path)
    if proof.get('fingerprint')!=b.fingerprint(m):
        return False
    if proof.get('proof_version')==2 and proof.get('bootstrap_oid')==10:
        return True
    if 'grant_format' in m['audit'] or not (folder/'permissions.json').is_file():
        return False
    acl=b.load_json(folder/'permissions.json')
    return (acl.get('ok') is True and acl.get('mode')=='audit' and acl.get('issues')==[]
            and acl.get('objects_checked')==1385)


def check_receipt(folder,m):
    b.require((folder/'verified.json').is_file() and (folder/b.META).is_file(),
              '缺少恢复回执')
    b.require(b.load_json(folder/b.META)==m and proven_identity(folder,m),'回执或初始管理员验证不匹配')
    proof=b.load_json(folder/'verified.json')
    b.require(m['started']<=proof['restored']<=time.time() and proof['tables']==m['tables']
              and proof['indexes']==m['audit']['indexes'],'核验回执内容错误')
    compare_restored(folder,m,b.load_json(folder/'observed.json'))
    b.verify_files(folder,m)


def isolated(folder,m):
    # 临时数据不和留存归档混用磁盘映像，避免每天留下一套整库的稀疏块。
    base=Path(tempfile.mkdtemp(dir=VAULT,prefix='work-'))
    scratch=base/'rehearsal.sparsebundle'
    try:
        with image(scratch,create=True,temporary=True) as work:
            script=Path(__file__).resolve()
            profile=script.with_name('trading_restore.sb')
            sp.run(['/usr/bin/sandbox-exec','-f',profile,sys.executable,'-IB',script,
                    '--restore',folder,work],env=dict(pg_env(work),HOME=str(Path.home())),check=True,cwd=work,
                   stdout=sp.DEVNULL,stderr=None)
    finally:
        if not (base/'scratch').is_mount():
            shutil.rmtree(base)
    check_receipt(folder,m)


def receive(m):
    validate(m)
    gen=m['generation']
    path=VAULT/(gen+'.sparsebundle')
    with image(path,create=not path.exists()) as volume:
        folder=volume/'snapshot'
        folder.mkdir(mode=0o700,exist_ok=True)
        b.secure_dir(folder)
        if (folder/b.META).exists():
            b.require(b.load_json(folder/b.META)==m,'远程清单变化')
        else:
            b.publish(folder/b.META,m)
        download(folder,m)
        if not proven_identity(folder,m):
            isolated(folder,m)
    with image(path,readonly=True) as volume:
        check_receipt(volume/'snapshot',m)
    # 先发布本地证据，再回执该代，连接中断可按原清单幂等重试。
    ref=dict(generation=gen,started=m['started'],fingerprint=b.fingerprint(m))
    b.publish(VAULT/(gen+'.receipt'),ref)
    expired=time.time()-m['started']>b.TTL
    remote('archived' if expired else 'verified',gen,ref['fingerprint'])
    if expired:
        raise RuntimeError('过期备份已异机验证，等待下一轮新快照')
    b.publish(VAULT/'latest.json',ref)
    print('异机备份完成，已重新挂载和验证',gen,flush=True)


def month_ends(items):
    """Keep an extra verified restore point for each of the last 12 closed Beijing months."""
    def month(ts):
        d = time.gmtime(ts + 8*3600)
        return d.tm_year*12 + d.tm_mon
    newest = month(items[0][0])
    keep = {}
    for started,gen,*_ in items:
        bucket = month(started)
        if 1 <= newest-bucket <= 12:
            keep.setdefault(bucket,gen)
    return set(keep.values())


def retain():
    """只管理本程序创建、有回执、可复核的完整每日映像。首次人工副本不参与轮转。"""
    items=[]
    for receipt in VAULT.glob('*.receipt'):
        gen=receipt.stem
        if not re.fullmatch('[a-f0-9]{32}',gen):
            continue
        ref=b.load_json(receipt)
        path=VAULT/(gen+'.sparsebundle')
        if ref['generation']==gen and path.is_dir() and not path.is_symlink():
            items.append((ref['started'],gen,path,receipt,ref))
    items.sort(reverse=True)
    if len(items)<=7:
        return
    newest=b.load_json(VAULT/'latest.json')
    b.require(newest==items[0][-1] and time.time()-newest['started']<=b.TTL,'没有新鲜的替代副本')
    protected = month_ends(items)
    # 先重新挂载近期两份，旧代也要确认身份和可读性才允许轮转。
    for _,gen,path,receipt,ref in [r for i,r in enumerate(items) if i < 2 or i >= 7 or r[1] in protected]:
        # A replacement for the same closed month must be readable before
        # rotating any older daily generation from it.
        with image(path,readonly=True) as volume:
            folder=volume/'snapshot'
            m=b.load_json(folder/b.META)
            b.require(m['generation']==gen and m['started']==ref['started'] and
                      b.fingerprint(m)==ref['fingerprint'],'旧代身份变化')
            check_receipt(folder,m)
        if ref['started']<items[6][0] and gen not in protected:
            b.require(b.load_json(receipt)==ref,'回执变化')
            shutil.rmtree(path)
            receipt.unlink()
            b.sync(VAULT)


def confirm_local(proof):
    """处理服务端已收到回执但 SSH 返回途中丢失的情况。"""
    b.identity(proof)
    gen=proof['generation']
    receipt=VAULT/(gen+'.receipt')
    path=VAULT/(gen+'.sparsebundle')
    manual=VAULT/'manual.json'
    if manual.exists() and b.load_json(manual)==proof:
        path=VAULT/'verify.sparsebundle'
        receipt=manual
    b.require(receipt.is_file() and b.load_json(receipt)==proof and
              not path.is_symlink() and (path/'Info.plist').is_file(),'本机缺少同代回执或副本')
    latest=VAULT/'latest.json'
    if not latest.exists() or b.load_json(latest)!=proof:
        b.require(not latest.exists() or b.load_json(latest)['started']<proof['started'],'恢复点不能后退')
        with image(path,readonly=True) as volume:
            folder=volume/('first' if receipt==manual else 'snapshot')
            m=b.load_json(folder/b.META)
            b.require(m['generation']==gen and m['started']==proof['started'] and
                      b.fingerprint(m)==proof['fingerprint'],'补录回执身份错误')
            check_receipt(folder,m)
        b.publish(latest,proof)


def run():
    b.secure_dir(VAULT)
    with b.exclusive(VAULT):
        for attempt in range(3):
            try:
                manifest=json.loads(remote('ready'))
                break
            except sp.CalledProcessError as exc:
                if exc.returncode!=255 or attempt==2:
                    raise
                time.sleep(5*(attempt+1))
        if isinstance(manifest,dict) and set(manifest)=={'exporting','previous'}:
            previous=manifest['previous']
            b.require(re.fullmatch('[a-f0-9]{32}',manifest['exporting'])
                      and manifest['exporting']!=previous['generation']
                      and b.load_json(VAULT/'latest.json')==previous,'导出期间恢复点不符')
            confirm_local(previous)
            print(time.strftime('%F %T'),'服务器导出中，本轮未产生新恢复点')
        elif isinstance(manifest,dict) and set(manifest)=={'confirmed'}:
            confirm_local(manifest['confirmed'])
        else:
            receive(manifest)
            retain()


if __name__=='__main__':
    os.umask(0o077)
    try:
        if len(sys.argv)==4 and sys.argv[1]=='--restore':
            folder,work=map(Path,sys.argv[2:])
            mounted(work)
            restore(folder,b.load_json(folder/b.META),work)
        elif len(sys.argv)==1:
            run()
        else:
            raise ValueError('未知命令')
    except Exception as exc:
        print(time.strftime('%F %T'),'异机接收或验证失败',type(exc).__name__,
              str(exc) if type(exc) is RuntimeError else '',file=sys.stderr)
        sys.exit(1)
