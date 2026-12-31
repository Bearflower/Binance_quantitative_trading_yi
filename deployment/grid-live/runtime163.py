"""Host-only inspection, rollback audit and gated locked/flat restart."""
import fcntl,hashlib,json,os,sqlite3,sys,time,subprocess as sp,runpy,urllib.request
from contextlib import closing
from pathlib import Path
from decimal import Decimal as D
sys.path.insert(0,str(Path(__file__).resolve().parent))
from ledger163 import need,verify,canonical,fingerprint
base=Path('/var/lib/grid-roles162')
root=Path('/var/lib/grid-locked157')
folder=Path('/opt/grid-live163')
monitor=Path('/opt/grid-wait161')
pin=monitor/'pin.json'
beat=Path('/var/lib/grid-wait161/heartbeat/current.json')
state=Path('/run/grid-wait161/status.json')
def now():return time.time_ns()//1000000
def doc(p):return json.loads(Path(p).read_bytes())
def cmd(*args):return sp.check_output(args,text=True,stderr=sp.PIPE,timeout=12).strip()
def read(p):return sqlite3.connect(p.as_uri()+'?mode=ro',uri=True,timeout=2)
def sql(c,s):return c.execute(s).fetchone()[0]
def info(n):return json.loads(cmd('docker','inspect',n))[0]
def identity(a):
    return [a['Id'],a['Name'],a['Image'],a['HostConfig']['RestartPolicy']['Name'],
            hashlib.sha256(canonical([a['Config'],a['HostConfig'],sorted(a['Mounts'],key=lambda x:x['Destination'])]).encode()).hexdigest()]
def capture():
    ids=doc(base/'window/ids')
    for k in ('notifier','projector'):ids[k]='gridlocked157-'+k+'-1'
    retired=['grid-watch-122','grid-custody-122','grid-observe156-executor','gridlocked157-realtime-1','gridlocked157-signal-1','gridlocked157-notifier-1-prior162','gridlocked157-projector-1-prior162']
    paths=[root/'issue_gate.py',base/'window/journal',base/'window/release-start',base/'window/release.json',base/'window/notice',base/'capacity',monitor/'monitor.py',monitor/'health.py',monitor/'waiting.py',Path('/etc/grid-custody-restore.env')]
    return dict(active={k:identity(info(v)) for k,v in ids.items()},old={n:identity(info(n)) for n in retired},files={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},pin={k:v for k,v in doc(pin).items() if k in ('account','lock','session','id','mode')},boot=boot_id())
def boot_id():return Path('/proc/sys/kernel/random/boot_id').read_text().strip()
def init():
    global m,g,env,db,lock
    need(os.getuid()==0 and __debug__,'identity')
    m=doc(folder/'manifest.json')
    for name,h in m['files'].items():
        need(hashlib.sha256(Path(name).read_bytes()).hexdigest()==h,'release drift')
    env=dict(s.split('=',1) for s in Path('/etc/grid-custody-restore.env').read_text().splitlines() if s.startswith('GRID_'))
    g=runpy.run_path(str(root/'issue_gate.py'))
    db=Path(env['GRID_CUSTODY_DB_PATH']);lock=Path(env['GRID_CUSTODY_LOCK_PATH'])
    need(g['lock_identity'](lock)==m['pin']['lock'],'lock identity')
    need(all(doc(pin)[k]==v for k,v in m['pin'].items()),'monitor binding')
def inventory():
    for name,s in m['old'].items():
        a=info(name)
        need(identity(a)==s and s[3]=='no' and a['State']['Status']=='exited','old owner')
    out={}
    for name,s in m['active'].items():
        a=info(s[0]);need(identity(a)==s,'container drift')
        out[name]=a
    return out
def check_services():
    for s in ['grid-wait161','grid-backup71','grid-sentinel71','grid-witness71','trading-egress-budget']:
        need(cmd('systemctl','is-active',s)=='active','service '+s)
    for s in ['grid-custody-restore.service','grid-locked-stream.service','grid-custody-notify.timer']:
        p=sp.run(['systemctl','is-enabled',s],capture_output=True,text=True)
        need(p.stdout.strip()=='disabled' and cmd('systemctl','show','-p','ActiveState','--value',s)=='inactive','old startup')
def business(a):
    for k in ('notifier','projector'):
        pid=a[k]['State']['Pid']
        need(pid>1 and a[k]['State']['Health']['Status']=='healthy','business health')
        pulse=doc(root/k/'pulse')
        need(pulse['release']==162 and pulse['ok'] is True and pulse['business'] is True and 0<=time.time()-pulse['at']<55,'pulse '+k)
        p=root/k/'business.owner'
        need(g['kernel_owner'](g['lock_identity'](p))==pid,'role owner '+k)
        if k=='notifier':need(pulse['pending']==0,'pending notice')
def owner(a):
    p=doc(pin);v=a['grid-executor'];pid=v['State']['Pid']
    need(p['boot']==boot_id() and pid>1 and pid==p['pid']==g['kernel_owner'](p['lock']),'owner')
    need(Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19]==p['start'],'start')
    for src,dst in ((db,'/app/data/'+db.name),(lock,'/app/data/grid_execution.lock'),(state,'/run/observer/status.json'),(beat,'/run/exec161/current.json')):
        need(os.path.samefile(src,f'/proc/{pid}/root'+dst),'mount')
    s=doc(state);b=doc(beat);t=now()
    need(s['session']==p['session'] and s['pid']==pid and s['grants_trade'] is False and 0<=t-s['at']<=3500 and 0<=t-s['beat']<=10000,'observer')
    need(hashlib.sha256(b['account_identity'].encode()).hexdigest()==p['account'] and 0<=t-b['updated_at_ms']<=10000,'heartbeat')
    need(b['stream_ready'] is True and all(b[k] is False for k in ('quota_deferred','planning_deferred','read_deferred')),'stream or deferred')
    locked=b['state']=='LOCKED'
    need((b['risk_status'],s['status'])==(('EXIT_LOCKED','OBSERVED_LOCKED_ONLY') if locked else ('ALLOW','NATIVE_CHECK_REQUIRED')),'risk')
    need(v['State']['Health']['Status']=='healthy','native health')
    sentinel=doc('/run/grid-sentinel71/status')
    need(not sentinel[2] and 0<=time.monotonic_ns()-sentinel[0]<12000000000,'alerts')
    with closing(read(Path('/var/lib/grid-backup71/incidents.db'))) as c:
        need(not sql(c,'select count(*) from open_fault') and not sql(c,"select count(*) from deliveries where state='pending'"),'unacked')
    return b
def report():
    check_services();a=inventory();business(a);b=owner(a)
    need(all(v['State']['Running'] for v in a.values()),'five roles')
    with closing(read(db.with_name('grid_realtime.sqlite3'))) as r:
        label,t=r.execute('select status,updated_at_ms from session order by session_id desc limit 1').fetchone()
        need(label in ('ACTIVE','NO_ACTIVE_REFERENCE') and 0<=now()-t<=15000,'reference')
    with closing(read(db)) as c:
        c.execute('begin')
        state0,reason=c.execute('select state,lock_reason from engine_state where id=1').fetchone()
        need(state0==b['state'],'state')
        count=sql(c,"select count(*) from grid_epoch where status!='CLOSED'")
        t,raw=c.execute('select calculated_at_ms,payload_json from decisions order by rowid desc limit 1').fetchone()
        need(0<=now()-t<=5400000,'stale signal')
        age=now()-sql(c,'select max(created_at_ms) from equity_checkpoint')
        need(0<=age<120000,'checkpoint')
        if state0=='LOCKED':need(count==0 and reason=='risk: drawdown_usdt','unexpected lock')
        print('网格正式五组件运行，执行器独占锁，用户流、告警、通知及投影正常。'+('回撤锁定，等待合格信号。' if state0=='LOCKED' else '执行器状态 '+state0+'。')+'最新信号 '+json.loads(raw)['state']+'，活动轮次 '+str(count)+'，权益检查点距今 '+str(age//1000)+' 秒。')

if __name__=='__main__':
    try:
        need(sys.argv[1:]==['report'],'mode')
        init()
        report()
    except Exception as e:
        print('DENY',type(e).__name__,file=sys.stderr)
        sys.exit(1)
