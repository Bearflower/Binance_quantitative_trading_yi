"""Bounded read-only observation of the existing grid PID. Never write a checkpoint."""
import json
import sqlite3
import subprocess
import time
from pathlib import Path

def snapshot(proc, db):
    stat = (proc/'stat').read_text().split()
    cpu, queue, _ = map(int,(proc/'schedstat').read_text().split())
    pages = dict(line.split() for line in Path('/proc/vmstat').read_text().splitlines()
                 if line.startswith(('pswpin ', 'pswpout ')))
    begin = time.monotonic_ns()
    try:
        last = db.execute('SELECT max(observed_at_ms) FROM queue_audit_checkpoint').fetchone()[0]
    except sqlite3.OperationalError:
        last = None
    end = time.monotonic_ns()
    return dict(pid_start=int(stat[21]), mono=end//1000000, wall=time.time_ns()//1000000,
                latest=last, query_ms=(end-begin)//1000000, cpu=cpu//1000000,
                runqueue=queue//1000000, major=int(stat[11]), si=int(pages['pswpin']),
                so=int(pages['pswpout']), state=stat[2], wait=(proc/'wchan').read_text().strip())

def event(a,b):
    if a['pid_start'] != b['pid_start']:
        raise RuntimeError('grid process changed')
    delta = {k:b[k]-a[k] for k in ('mono','wall','cpu','runqueue','major','si','so')}
    age = None if b['latest'] is None else b['wall']-b['latest']
    gap = None if None in (a['latest'],b['latest']) else b['latest']-a['latest']
    if (age is None or age < 0 or age>2000 or gap is None or gap<0 or gap>2000
            or delta['mono']>1800 or abs(delta['wall']-delta['mono'])>300):
        return dict(at=b['wall'],age_ms=age,advance_ms=gap,delta=delta,
                    query_ms=b['query_ms'],state=b['state'],wait=b['wait'])

def main():
    pid = int(subprocess.check_output(['docker','inspect','-f','{{.State.Pid}}',
                                       'trading_system-grid-realtime']))
    if pid<=1:raise RuntimeError('grid not running')
    db=sqlite3.connect('file:/root/trading_system/data/grid/grid_realtime.sqlite3?mode=ro',
                       uri=True,timeout=.05,isolation_level=None)
    db.execute('pragma query_only=on')
    db.execute('pragma cache_size=-256')
    proc=Path('/proc')/str(pid)
    prev=snapshot(proc,db)
    start=time.monotonic()
    count=0
    print('observer start',pid,prev['latest'],flush=True)
    while time.monotonic()-start<86400:
        time.sleep(1)
        current=snapshot(proc,db)
        record=event(prev,current)
        if record:
            count+=1
            if count<=2000:
                print(json.dumps(record),flush=True)
        if int((current['mono']-prev['mono'])/1000)>60 or current['mono']//900000!=prev['mono']//900000:
            print('observer summary',current['latest'],count,flush=True)
        prev=current
    db.close()

if __name__=='__main__':
    main()
