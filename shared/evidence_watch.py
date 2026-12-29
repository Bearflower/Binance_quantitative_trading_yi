"""Independent non-trading sidecar. Local evidence DB only. No signed API access."""
import asyncio
import fcntl
import hmac
import json
import logging
import os
import re
import socket
import sqlite3
import tempfile
import time
from pathlib import Path
from shared.evidence_tap import MAX,encode,digest,secret,stamp
from shared.evidence_verify import LIMIT,WARN,review,integer
from shared import egress_budget as budget
from ai_tuner.monitor.observation_clock import TIME_URL

LOG=logging.getLogger(__name__)
DAY=86400000
TYPES={'account','activity','coverage','mark','clock','point','invalid'}
MAX_PACKETS=2048
MAX_BYTES=2*1024*1024


def require(ok):
    if not ok:raise ValueError('invalid evidence')


class Archive:
    def __init__(self,path,bindings,keys):
        require(set(bindings)==set(keys)==set(LIMIT) and len(set(bindings.values()))==2
                and len(set(keys.values()))==2 and all(len(k)==32 for k in keys.values())
                and all(re.fullmatch('[0-9a-f]{64}',v) for v in bindings.values()))
        self.ids=bindings
        self.keys=keys
        db=self.db=sqlite3.connect(path,timeout=.2)
        db.execute('pragma journal_mode=DELETE')
        db.execute('pragma synchronous=FULL')
        db.execute('pragma max_page_count=16384')
        db.executescript("""
        CREATE TABLE IF NOT EXISTS packets(id TEXT PRIMARY KEY,lane TEXT,t INTEGER,kind TEXT,msg BLOB);
        CREATE INDEX IF NOT EXISTS by_time ON packets(lane,t);
        CREATE INDEX IF NOT EXISTS by_kind ON packets(lane,kind,t);
        CREATE TABLE IF NOT EXISTS heads(lane TEXT PRIMARY KEY,point BLOB);
        CREATE TABLE IF NOT EXISTS gaps(lane TEXT,l INTEGER,r INTEGER,evidence BLOB,
          PRIMARY KEY(lane,l,r));
        CREATE TABLE IF NOT EXISTS pin(id TEXT PRIMARY KEY);
        """)
        pin=digest({n:[bindings[n],hmac.digest(keys[n],b'archive-v1','sha256').hex()] for n in keys})
        with db:
            db.execute('insert or ignore into pin values(?)',(pin,))
            require(db.execute('select * from pin').fetchall()==[(pin,)])

    def unpack(self,msg):
        require(32<len(msg)<=MAX)
        raw=msg[32:]
        row=json.loads(raw)
        lane=row['lane']
        require(hmac.compare_digest(msg[:32],hmac.digest(self.keys[lane],raw,'sha256'))
                and row['identity']==self.ids[lane] and row['v']==1 and row['kind'] in TYPES
                and encode(row)==raw and type(row['body']) is dict)
        return row

    def trim(self,db):
        if db.execute('pragma page_count').fetchone()[0]-db.execute('pragma freelist_count').fetchone()[0]>13500:
            db.execute('delete from packets where rowid in (select rowid from packets order by t limit (select count(*)/4+1 from packets))')
            db.execute('update gaps set evidence=?',(encode(dict(status='BLOCKED',reason='storage_pressure',
                       trading_allowed=False,writeback=False,approval=False)),))
            db.execute('pragma user_version=1')

    @staticmethod
    def invalidate(db,lane,kind,body,now):
        """Revoke atomically with receipt, including the last poll interval."""
        if kind=='activity':
            t=body.get('time')
            spans=[(t,t)] if integer(t) else [(0,now)]
        else:
            left,right=body.get('left'),body.get('right')
            times,count=body.get('times'),body.get('count')
            if not (integer(left) and integer(right) and left<=right):
                spans=[(0,now)]
            elif (body.get('complete') is True and type(count) is int
                  and isinstance(times,list) and len(times)==count<=256
                  and all(integer(t) and left<=t<=right for t in times)):
                # Exact timestamps must not invalidate unrelated gaps between events.
                spans=[(t,t) for t in set(times)]
            else:
                spans=[(left,right)]
        if not spans:return
        blocked=encode(dict(status='BLOCKED',reason='late_event',approval=False,
                            trading_allowed=False,writeback=False))
        # Coverage checks use (l,r]; activity includes the left endpoint too.
        db.executemany('update gaps set evidence=? where lane=? and l<=? and r>=?',
                       ((blocked,lane,hi-int(kind=='coverage'),lo) for lo,hi in spans))

    def accept(self,msg,now):
        row=self.unpack(msg)
        lane=row['lane'];t=row['arrival'][0];kind=row['kind']
        require(integer(t) and 0<=now-t<=10000)
        with self.db as db:
            # A late event can invalidate a completed review, never authorize recovery.
            self.trim(db)
            if not db.execute('insert or ignore into packets values(?,?,?,?,?)',
                              (digest(row),lane,t,kind,msg)).rowcount:return
            if kind in ('activity','coverage'):
                self.invalidate(db,lane,kind,row['body'],now)
            if kind!='point':return
            b=row['body'];at=b['t']
            require(integer(at) and 0<=now-at<=120000)
            last=self.last(lane)
            if last:
                require(at>last['t'])
                if at-last['t']>LIMIT[lane]:
                    # The two authenticated endpoints survive even if clocks/raw packets expire.
                    db.execute('insert into gaps values(?,?,?,?)',(lane,last['t'],at,
                        encode(dict(status='BLOCKED',reason='pending',trading_allowed=False,
                                    writeback=False,approval=False))))
            db.execute('insert or replace into heads values(?,?)',(lane,msg))

    def last(self,lane):
        rec=self.db.execute('select point from heads where lane=?',(lane,)).fetchone()
        if rec:
            row=self.unpack(rec[0])
            require(row['kind']=='point' and row['lane']==lane)
            return row['body']

    def check(self,lane,l,r,now):
        total=self.db.execute('select sum(length(msg)) from packets where lane=? and t between ? and ?',
                              (lane,l-130000,now)).fetchone()[0]
        require(total and total<=MAX_BYTES)
        records=self.db.execute('select msg from packets where lane=? and t between ? and ? order by t,id limit ?',
           (lane,l-130000,now,MAX_PACKETS+1)).fetchall()
        require(len(records)<=MAX_PACKETS)
        rows=[self.unpack(x[0]) for x in records]
        left,=[z['body'] for z in rows if z['kind']=='point' and z['body']['t']==l]
        right,=[z['body'] for z in rows if z['kind']=='point' and z['body']['t']==r]
        return review(lane,self.ids[lane],left,right,rows)

    def poll(self,now):
        states={}
        for lane in LIMIT:
            last=self.last(lane)
            age=now-last['t'] if last else None
            state=('NO_DATA' if age is None else 'CLOCK_INVALID' if age<0 else
                   'OVERDUE' if age>LIMIT[lane] else 'WARN' if age>=WARN[lane] else 'CURRENT')
            states[lane]=dict(age_ms=age,health=state,point_safe=bool(last and last.get('safe') is True))
        with self.db as db:
            # A subsequent poll must never promote a revoked review.
            pending="""select lane,l,r from gaps
                       where (r>=? or json_extract(cast(evidence as text),'$.reason')='pending')
                       and json_extract(cast(evidence as text),'$.reason') is not 'late_event'
                       order by r limit 32"""
            for lane,l,r in db.execute(pending,(now-900000,)).fetchall():
                try:res=self.check(lane,l,r,now)
                except Exception:res=dict(status='BLOCKED',reason='evidence_incomplete',trading_allowed=False,writeback=False,approval=False)
                db.execute('update gaps set evidence=? where lane=? and l=? and r=?',(encode(res),lane,l,r))
            db.execute('delete from packets where t<?',(now-3*DAY,))
            # Leave space ahead of the hard cap. Never retain a match after forced eviction.
            self.trim(db)
            db.execute('delete from gaps where r<?',(now-30*DAY,))
        for lane in LIMIT:
            for kind in ('clock','account','coverage'):
                t=self.db.execute('select max(t) from packets where kind=? and lane=?',(kind,lane)).fetchone()[0]
                states[lane][kind+'_age_ms']=now-t if t else None
            states[lane]['intervals']=self.db.execute('select count(*) from gaps where lane=?',(lane,)).fetchone()[0]
            states[lane]['storage_loss']=bool(self.db.execute('pragma user_version').fetchone()[0])
            states[lane]['recent']=[dict(json.loads(x[0]),from_ms=x[1],to_ms=x[2]) for x in self.db.execute(
                'select evidence,l,r from gaps where lane=? order by r desc limit 3',(lane,))]
        return states


async def public_probe():
    """Optional public time only, one shared probe. No key, redirects or retry."""
    import aiohttp
    if not os.getenv(budget.ENV) or os.getenv('TRADING_PORTFOLIO')!='four-v1':
        raise ValueError('budget required')
    await budget.admit(budget.weight('time'),priority=False)
    async with aiohttp.ClientSession(trust_env=False,timeout=aiohttp.ClientTimeout(total=2)) as session:
        start,mono=stamp()
        async with session.get(TIME_URL,allow_redirects=False) as resp:
            budget.observe(resp.status,resp.headers)
            require(resp.status==200 and not resp.history and str(resp.url)==TIME_URL)
            d=await resp.json()
            end,finish=stamp()
            if d.get('code')==-1003:
                budget.observe(resp.status,resp.headers,limited=True)
            require(integer(d.get('serverTime')) and 0<=end-start<=2000)
            return [start,end,mono,finish,d['serverTime']]


def inspect_status(root,now):
    # Status is advisory only, never consumed by execution or approval code.
    try:
        x=json.loads((root/'status.json').read_bytes())
        require(0<=now-x['updated_ms']<=12000 and x['authority']=='review_only'
                and x['trading_allowed'] is False and set(x['accounts'])==set(LIMIT))
        issues=[]
        for lane in LIMIT:
            z=x['accounts'][lane]
            if z['health']!='CURRENT':issues.append(lane+':'+z['health'])
            if z['point_safe'] is not True:issues.append(lane+':risk_unconfirmed_or_locked')
            if z['storage_loss']:issues.append(lane+':storage_loss')
            for k,limit in (('clock',120000),('account',LIMIT[lane]),('coverage',900000)):
                age=z[k+'_age_ms']
                if type(age)!=int or not 0<=age<=limit:issues.append(lane+':'+k+'_missing_or_stale')
        if x['errors']:issues.append('receiver_errors')
        return issues
    except Exception:
        return ['evidence_status_unavailable']


def status_file(root,data):
    with tempfile.NamedTemporaryFile(dir=root,delete=False) as f:
        f.write(encode(data))
    os.replace(f.name,root/'status.json')


async def serve(root,sockpath,stop):
    from shared import work_priority
    require(root.is_absolute() and not root.is_symlink() and root.is_dir() and not root.stat().st_mode&0o077)
    with (root/'writer.lock').open('a+') as lock, socket.socket(socket.AF_UNIX,socket.SOCK_DGRAM) as s:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        a=Archive(root/'events.sqlite',{k:os.environ['EVIDENCE_'+k.upper()+'_ID'] for k in LIMIT},
                  {k:secret(os.environ['EVIDENCE_'+k.upper()+'_KEY']) for k in LIMIT})
        require(sockpath.is_absolute() and not sockpath.is_symlink() and sockpath.name=='evidence.sock')
        if sockpath.exists():
            require(sockpath.is_socket() and sockpath.stat().st_uid==os.geteuid())
            sockpath.unlink()
        s.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,MAX*4)
        s.bind(str(sockpath));sockpath.chmod(0o660);s.setblocking(False)
        errors=0;last_clock=None;next_poll=next_probe=next_hint=0;hint=None
        try:
            while not stop.is_set():
                now=stamp()[0]
                if time.monotonic()>=next_poll:
                    states=a.poll(now)
                    urgent=any(z['health']!='CURRENT' for z in states.values())
                    if urgent!=hint or time.monotonic()>=next_hint:
                        try:
                            work_priority.publish('evidence',urgent)
                            hint=urgent;next_hint=time.monotonic()+30
                        except Exception:errors+=1
                    status_file(root,dict(updated_ms=now,accounts=states,errors=errors,
                        last_clock=last_clock,authority='review_only',trading_allowed=False))
                    next_poll=time.monotonic()+3
                if os.getenv('EVIDENCE_PUBLIC_TIME')=='1' and time.monotonic()>=next_probe:
                    next_probe=time.monotonic()+60
                    try:
                        probe=await asyncio.wait_for(public_probe(),2.5)
                        for lane in LIMIT:
                            raw=encode(dict(v=1,lane=lane,identity=a.ids[lane],kind='clock',
                                body=dict(probe=probe),arrival=stamp(),dropped=0))
                            a.accept(hmac.digest(a.keys[lane],raw,'sha256')+raw,stamp()[0])
                        last_clock=probe[1]
                    except Exception:errors+=1
                for _ in range(32):
                    try:data=s.recv(MAX+1)
                    except BlockingIOError:break
                    try:a.accept(data,stamp()[0])
                    except (ValueError,KeyError,TypeError,IndexError,OverflowError,RecursionError):errors+=1
                await asyncio.sleep(.02)
        finally:
            a.db.close()
            sockpath.unlink(missing_ok=True)


if __name__=='__main__':
    os.umask(0o077)
    import sys
    if sys.argv[1:]==['--health']:
        issues=inspect_status(Path(os.environ['EVIDENCE_ROOT']),stamp()[0])
        print(json.dumps(dict(issues=issues,trading_allowed=False)))
        sys.exit(int(bool(issues)))
    if len(sys.argv)!=1:sys.exit(2)
    asyncio.run(serve(Path(os.environ['EVIDENCE_ROOT']),Path(os.environ['EVIDENCE_SOCKET']),asyncio.Event()))
