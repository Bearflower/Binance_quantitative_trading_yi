"""Classic-only risk worker. No strategy, allocation or web server startup."""
import asyncio
from shared import evidence_tap as tap
import contextlib
import fcntl
import json
import logging
import os
import signal
import time
from pathlib import Path

LOG=logging.getLogger(__name__)
OWNER="main-account-sampler-v1:default"
ROOT=Path('/app/logs/trial_evidence')
KEY='AI_RISK_OWNER'


# Match the existing bigint advisory lock in this database without trying
# to acquire it again (session locks count recursive acquisitions).
LOCK_SQL = '''SELECT EXISTS (
    SELECT 1 FROM pg_catalog.pg_locks
    WHERE locktype='advisory' AND granted AND mode='ExclusiveLock'
      AND database=(SELECT oid FROM pg_catalog.pg_database WHERE datname=current_database())
      AND objsubid=1 AND pid=$2::int
      AND classid::bigint=((hashtextextended($1,0) >> 32) & 4294967295)
      AND objid::bigint=(hashtextextended($1,0) & 4294967295)
) AS held'''


class LostOwnership(RuntimeError):
    pass


async def verify_writer(guard):
    if not guard.is_closed():
        try:
            pid=guard.get_server_pid()
            held=await asyncio.wait_for(guard.fetchval(LOCK_SQL,OWNER,pid),2)
            if held is True and not guard.is_closed():
                return pid
        except Exception as exc:
            raise LostOwnership('lost exclusive database connection') from exc
    raise LostOwnership('lost exclusive database connection')


def external():
    mode=os.getenv(KEY,'embedded')
    if mode not in ('embedded','worker'):
        raise ValueError('unknown risk owner')
    return mode=='worker'


def validate():
    from shared.live_portfolio import four_live
    from shared import egress_budget as eg
    from shared.accounting.account_cutover import classic_cutover_ms
    from shared.binance_account_mode import configured_pm
    if (not external() or not four_live() or configured_pm()
            or os.getenv('TRADE_ACCOUNT_ID')!='default' or not classic_cutover_ms()
            or os.getenv('BINANCE_TESTNET','false').lower()!='false'
            or not Path(os.environ['BINANCE_EGRESS_BUDGET_DB']).is_file()):
        raise RuntimeError('classic owner or shared budget unavailable')
    with contextlib.closing(eg._open(Path(os.environ[eg.ENV]))) as con:
        con.execute('pragma query_only=on')
        rows=con.execute('select * from policy limit 2').fetchall()
        if (con.execute('pragma journal_mode').fetchone()!=('wal',)
                or len(rows)!=1 or rows[0][:4]!=(3,eg._clock_id(),eg.FOUR_LIMIT,eg.NATIVE_RESERVE)):
            raise RuntimeError('incompatible shared request policy')


def read_stamp(root,limit):
    data=json.loads((root/'sampler-status.json').read_text())
    now=time.time_ns()//1000000
    t=data['sample_ms']
    if not (data['owner']==OWNER and type(t) is int and t>0 and type(limit) is int
            and 0<=now-t<=limit and t<=data['published_ms']<=now):
        raise ValueError('missing or stale committed risk sample')
    return t


async def committed(jobs):
    """The status file is a revocation/freshness fence, never financial proof."""
    from shared.accounting.history_tolerance import read_history_acceptance
    from .classic_account_risk import payload
    limit=jobs.budget.get('max_snapshot_age_ms',120000)
    async def lookup():
        t=read_stamp(jobs.state_dir,limit)
        policy=await read_history_acceptance(jobs.db,'default')
        row=await jobs.db.fetch_one(
            'SELECT sample_time_ms,policy_revision,payload FROM trading.classic_account_risk_point '
            'WHERE account_id=$1 ORDER BY sample_time_ms DESC LIMIT 1','default')
        point=payload(row)
        if not (policy and point and row['sample_time_ms']==t==point['as_of_ms']
                and row['policy_revision']==policy.revision
                and point['account_mode']=='classic' and point['account_id']=='default'
                and point['budget_id']==f'default-classic-{policy.revision}'
                and point['acceptance_sha256']==policy.receipt_sha256
                and point['financial_evidence_verified'] is True
                and read_stamp(jobs.state_dir,limit)==t):
            raise ValueError('mismatched evidence')
        report=json.loads((jobs.state_dir/'account-risk-latest.json').read_text())
        for k in ('account_id','budget_id','as_of_ms','status','known_breach','acceptance_sha256','financial_evidence_verified'):
            if report.get(k)!=point.get(k):
                raise ValueError('report differs from native transaction')
        current=await read_history_acceptance(jobs.db,'default')
        if (not current or current.revision!=policy.revision
                or current.receipt_sha256!=policy.receipt_sha256
                or read_stamp(jobs.state_dir,limit)!=t):
            raise ValueError('policy or evidence moved')
        status=jobs.state_dir/'sampler-status.json'
        receipt=json.loads(status.read_text())
        pid=receipt['writer_pid']
        if type(pid) is not int or pid<=0 or receipt['sample_ms']!=t:
            raise ValueError('missing writer')
        lock=await jobs.db.fetch_one(LOCK_SQL,OWNER,pid)
        if (not lock or lock['held'] is not True or read_stamp(jobs.state_dir,limit)!=t
                or json.loads(status.read_text())!=receipt):
            raise ValueError('writer changed')
        return point
    try:
        return await asyncio.wait_for(lookup(),4)
    except Exception as exc:
        LOG.warning('risk reader blocked: %s',type(exc).__name__)
        return dict(status='BLOCKED_DATA',account_id='default',financial_evidence_verified=False,
                    reasons=['independent_risk_unverified'])


@contextlib.contextmanager
def lease(root):
    root.mkdir(parents=True,exist_ok=True)
    fd=os.open(root/'sampler.lock',os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    try:
        fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def rss():
    try:
        return int(Path('/proc/self/statm').read_text().split()[1])*os.sysconf('SC_PAGE_SIZE')
    except (OSError,ValueError,IndexError):
        return None


async def serve(jobs,stop,guard,period=60):
    from .evidence_jobs import atomic_report
    status=jobs.state_dir/'sampler-status.json'
    def publish(t,pid=None):
        atomic_report(status,dict(owner=OWNER,writer_pid=pid,sample_ms=t,published_ms=time.time_ns()//1000000,rss=rss()))
    async def commit(summary):
        pid=await verify_writer(guard)
        atomic_report(jobs.state_dir/'account-risk-latest.json',summary)
        if guard.is_closed():
            raise LostOwnership('lost exclusive database connection')
        publish(summary.get('as_of_ms') if summary.get('financial_evidence_verified') is True else None,pid)

        tap.main_point(summary)

    jobs._isolated_writer=True
    jobs._commit_hook=commit
    publish(None)
    deadline=time.monotonic()
    try:
        while not stop.is_set():
            if guard.is_closed():
                raise RuntimeError('lost exclusive database connection')
            try:
                await jobs.sample_risk()
            except LostOwnership:
                raise
            except Exception as exc:
                publish(None)
                LOG.error('sample failed: %s',type(exc).__name__)
            if guard.is_closed():
                raise RuntimeError('lost exclusive database connection')
            deadline+=period
            if deadline<time.monotonic():
                deadline=time.monotonic()
            try:
                await asyncio.wait_for(stop.wait(),max(.001,deadline-time.monotonic()))
            except asyncio.TimeoutError:
                pass
    finally:
        jobs._isolated_writer=False
        jobs._commit_hook=None
        publish(None)


async def run():
    import yaml
    from shared.database import DatabaseManager
    from shared.live_portfolio import runtime_config
    from shared.notification import NotificationClient
    from shared.utils import resolve_env_var
    from ai_tuner.notifier.messenger import Messenger
    from ai_tuner.engine.request_budget import BudgetedReadOnlyBinanceClient
    from .evidence_jobs import EvidenceJobs
    validate()
    cfg=runtime_config(yaml.safe_load((Path(__file__).parents[1]/'config.yaml').read_text()))
    if cfg['account_risk']['enabled'] is not True:
        raise RuntimeError('sampling disabled')
    db_cfg=cfg['database']
    params={k:resolve_env_var(str(db_cfg[k])) for k in ('host','port','database','user','password')}
    params['port']=int(params['port'])
    if not all(params.values()):raise ValueError('missing database configuration')
    stop=asyncio.Event()
    for sig in (signal.SIGTERM,signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig,stop.set)
    with lease(ROOT/'classic'):
        async with contextlib.AsyncExitStack() as stack:
            db=DatabaseManager(**params,min_pool_size=1,max_pool_size=5)
            await db.connect()
            stack.push_async_callback(db.disconnect)
            guard=await stack.enter_async_context(db.pool.acquire())
            if not await guard.fetchval('SELECT pg_try_advisory_lock(hashtextextended($1,0))',OWNER):
                raise RuntimeError('risk writer exists')
            key,secret=(os.environ[k] for k in ('BINANCE_API_KEY','BINANCE_API_SECRET'))
            if not key or not secret:raise RuntimeError('missing read credentials')
            api=BudgetedReadOnlyBinanceClient(key,secret,use_unified_account=False,instance_id='ai-tuner-evidence-main')
            stack.push_async_callback(api.close)
            notify=NotificationClient(service_url=os.getenv('NOTIFICATION_SERVICE_URL',''),use_direct_webhook=True)
            stack.push_async_callback(notify.close)
            if os.getenv('FEISHU_WEBHOOK_TUNER'):
                notify.register_webhook('tuner',os.environ['FEISHU_WEBHOOK_TUNER'])
            jobs=EvidenceJobs(db,api,None,Messenger(notify),cfg,ROOT)
            await serve(jobs,stop,guard)


if __name__=='__main__':
    import sys
    if sys.argv[1:]==['health']:
        read_stamp(ROOT/'classic',120000)
    elif not sys.argv[1:]:
        asyncio.run(run())
    else:raise SystemExit(2)
