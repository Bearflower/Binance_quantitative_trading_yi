"""Boot-only. No stop, no trading endpoints, no unlock or database writes."""
import sys,os,time,hashlib,fcntl,json,subprocess,traceback,urllib.request
from pathlib import Path
from contextlib import closing
from decimal import Decimal as D
sys.path.insert(0,str(Path(__file__).resolve().parent))
import runtime163 as r
from ledger163 import need,verify,fingerprint

def available():
    data=(r.base/'capacity').read_text()
    out=subprocess.run(['docker','exec','-i',r.m['active']['notifier'][0],'python','-B','-'],
        input=data,text=True,capture_output=True,timeout=6)
    return out.returncode==0 and out.stdout.strip()=='OK'

def audit():
    with closing(r.read(r.base/'window/journal')) as old,closing(r.read(r.db)) as c:
        t,eq=old.execute('select created_at_ms,equity from equity_checkpoint order by id desc limit 1').fetchone()
        delta=verify(old,c,int((r.base/'window/release-start').read_text()),r.now(),eq)
        need(delta[0]>0,'no checkpoint')
    p=r.db.with_name(r.db.name.replace('grid_execution_','grid_notifications_'))
    with closing(r.read(p)) as n,closing(r.read(r.base/'window/notice')) as ref:
        n.execute('begin')
        need(fingerprint(n)==fingerprint(ref) and not r.sql(n,'select count(*) from fact where sent_at_ms is null'),'notification mismatch')
    db=r.g['read_db'](r.db,6)
    need(db['epoch']==0 and db['counts']['risk_cycle']==0 and db['state']['state']=='LOCKED' and db['state']['lock_reason']=='risk: drawdown_usdt','not flat locked')
    need(len(db['pending'])==83+delta[1],'queue')
    identity=db['meta']['account_identity']
    need(hashlib.sha256(identity.encode()).hexdigest()==r.m['pin']['account'],'binding')
    print('audited checkpoints, exits, pending',*delta,len(db['pending']),flush=True)
    return t,D(eq),identity,db['pending']

def windows(start,end):
    need(0<start<=end and end-start<21*86400000,'archive range')
    while start<=end:
        last=min(end,start+7*86400000-1)
        yield start,last
        start=last+1

def snapshot(t,eq,identity):
    g=r.g
    cred=g['observer_credentials'](Path(r.env['GRID_OBSERVER_DIR']),identity)
    api=(g['FAPI_BASE_URL_DEFAULT'],cred['api_key'],cred['api_secret'])
    def get(name,**p):return g['_signed_get'](*api,'/fapi/'+name,p)[0]
    start=r.now()
    with urllib.request.urlopen(api[0]+'/fapi/v1/time',timeout=4) as res:
        need(abs(json.load(res)['serverTime']-start)<2000,'clock')
    conf=get('v1/accountConfig')
    need(conf['canTrade'] is True and conf['dualSidePosition'] is False and conf['multiAssetsMargin'] is False,'mode')
    sy,=get('v1/symbolConfig',symbol='ETHUSDT')
    need(sy['symbol']=='ETHUSDT' and int(sy['leverage'])==5 and sy['marginType'].lower()=='crossed','symbol')
    alias,=[v['accountAlias'] for v in get('v3/balance') if v['asset']=='USDT']
    need('classic:'+alias==identity,'alias')
    need(g['verify_flat_once'](*api)[0],'exchange not flat')
    a=get('v3/account');p=get('v3/positionRisk')
    need(isinstance(p,list) and isinstance(a['positions'],list) and all(g['_position_amount'](v)==0 for v in p+a['positions']),'position')
    need(D(a['totalMarginBalance'])==D(a['totalWalletBalance'])==eq and D(a['totalUnrealizedProfit'])==0,'balance')
    for lo,hi in windows(t,r.now()):
        for endpoint in ('income','userTrades','allOrders'):
            params={} if endpoint=='income' else {'symbol':'ETHUSDT'}
            need(get('v1/'+endpoint,startTime=lo,endTime=hi,limit=1000,**params)==[],'history changed')
    need(0<=r.now()-start<8000,'read timeout')
    print('flat ordinary=0 conditional=0 no delta',r.now(),flush=True)
    return r.now()

def fresh_pair():
    # Discard both samples on a budget deferral. Do not retry evidence failures.
    for attempt in range(3):
        ready(available,60)
        try:
            return dual()
        except ValueError as exc:
            if str(exc)!='budget' or attempt==2:
                raise
            time.sleep(60-time.time()%60+5)

def dual():
    need(available(),'budget')
    v=audit()
    first=snapshot(*v[:3])
    time.sleep(20.1)
    need(available(),'budget')
    second=snapshot(*v[:3])
    need(v==audit() and 20000<=second-first and 0<=r.now()-first<30000,'unstable')
    need(available(),'budget')
    return second

def ready(f,seconds):
    until=time.monotonic()+seconds
    while time.monotonic()<until:
        try:
            if f():return
        except (ValueError,FileNotFoundError,KeyError,subprocess.SubprocessError):
            pass
        time.sleep(2)
    raise TimeoutError('not ready')

def arm():
    r.check_services()
    a=r.inventory();r.business(a)
    for k in r.m['active']:
        if k.startswith('grid-'):
            need(a[k]['State']['Status']=='exited' and a[k]['HostConfig']['RestartPolicy']['Name']=='no','not stopped')
    need(r.g['lock_is_free'](r.lock),'competing owner')
    return True

def healthy():
    a=r.inventory();r.business(a)
    return r.owner(a)['state']=='LOCKED'

def start(k):
    cid=r.m['active'][k][0]
    need(r.info(cid)['State']['Status']=='exited','not stopped')
    r.cmd('docker','start',cid)
    a=r.info(cid)
    need(a['State']['Running'] and a['State']['Pid']>1,'start')
    print('started',k,flush=True)
    return a['State']['Pid']

def rebind(pid,since):
    p=dict(r.m['pin'])
    need(p['mode']=='executor' and p['id']==r.m['active']['grid-executor'][0],'executor ID')
    need(r.g['kernel_owner'](p['lock'])==pid,'lock')
    p.update(pid=pid,boot=boot_id(),since=since,start=Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19])
    temp=r.pin.with_name('pin.boot.'+str(os.getpid()))
    with temp.open('x') as f:
        json.dump(p,f);f.flush();os.fsync(f.fileno())
    temp.chmod(0o644);temp.replace(r.pin)
def boot_id():return r.boot_id()
def acquired(pid):
    try:return r.g['kernel_owner'](r.m['pin']['lock'])==pid
    except Exception:return False

def boot():
    need(boot_id()!=r.m['boot'] and r.doc(r.pin)['boot']!=boot_id(),'not a new boot')
    need(0<float(Path('/proc/uptime').read_text().split()[0])<900,'expired boot')
    ready(arm,240)
    import position164
    if position164.has_epoch(r):
        return position164.resume(sys.modules[__name__])
    end=fresh_pair()
    arm()
    need(0<=r.now()-end<30000,'expired')
    since=r.now()
    pid=start('grid-executor')
    ready(lambda:acquired(pid),15)
    rebind(pid,since)
    ready(healthy,120)
    end=fresh_pair()
    for k in ['grid-realtime','grid-strategy']:
        need(healthy() and available() and 0<=r.now()-end<30000,'start gate')
        need(r.info(r.m['active'][k][0])['HostConfig']['RestartPolicy']['Name']=='no','restart policy')
        if k=='grid-strategy':need(r.info(r.m['active']['grid-realtime'][0])['State']['Running'],'feed')
        start(k);time.sleep(5)
    ready(lambda:r.report() is None,60)

def main(mode):
    need(mode in ('audit','dual','boot'),'mode')
    r.init()
    with (r.root/'transition.lock').open('r') as guard:
        fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if mode=='boot':boot()
        else:
            r.report()
            if mode=='dual':
                dual();r.report()
            else:audit()

if __name__=='__main__':
    try:main(sys.argv[1])
    except Exception as e:
        print('DENY',type(e).__name__,[(t.name,t.lineno) for t in traceback.extract_tb(e.__traceback__)[-4:]],flush=True)
        sys.exit(1)
