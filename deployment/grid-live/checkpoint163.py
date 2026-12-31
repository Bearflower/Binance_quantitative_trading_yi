"""Build an inactive, private rollback set. Never touch the active gate or restore a file."""
import hashlib,json,sys,sqlite3,os,fcntl,traceback
from pathlib import Path
from contextlib import closing
sys.path.insert(0,str(Path(__file__).resolve().parent))
from recover163 import r,dual,need,verify,fingerprint
def capture():
    os.umask(0o077)
    r.init()
    with (r.root/'transition.lock').open('r') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        r.report()
        end=dual()
        dst=r.base/('snapshot163-'+str(end))
        dst.mkdir(mode=0o700)
        hashes={}
        for name,p in [('journal',r.db),('notice',r.db.with_name(r.db.name.replace('grid_execution_','grid_notifications_')))]:
            with closing(r.read(p)) as src,closing(sqlite3.connect(dst/name)) as b:
                src.backup(b)
                need(b.execute('pragma integrity_check').fetchall()==[('ok',)],'integrity')
                with closing(r.read(r.base/'window'/name)) as old:
                    if name=='journal':
                        eq=r.sql(old,'select equity from equity_checkpoint order by id desc limit 1')
                        delta=verify(old,b,int((r.base/'window/release-start').read_text()),r.now(),eq)
                    else:need(fingerprint(old)==fingerprint(b),'notice')
                b.execute('pragma wal_checkpoint(truncate)')
            hashes[name]=hashlib.sha256((dst/name).read_bytes()).hexdigest()
        db=r.g['read_db'](dst/'journal',6)
        need(len(db['pending'])==83+delta[1] and not db['epoch'],'pending')
        previous=r.doc(Path(r.env['GRID_CUSTODY_STATE_DIR'])/r.g['PRE_JSON'])
        need(previous['lock']==r.g['lock_identity'](r.lock) and db['cursor']==previous['stopped']['cursor'] and set(previous['stopped']['pending']).issubset(db['pending']),'history')
        for k,count in previous['stopped']['counts'].items():
            need(db['counts'][k]==count+(delta[1] if k=='decisions' else 0),'counts')
        r.report()
        need(r.now()-end<30000,'expired')
        (dst/'review.json').write_text(json.dumps(dict(authorized=False,proof_at=end,hashes=hashes,delta=delta,pending=len(db['pending']),state=db['state']['state'])))
        print(dst.name,delta,len(db['pending']),hashes)
if __name__=='__main__':
    try:capture()
    except Exception as e:
        print('DENY',type(e).__name__,[(f.name,f.lineno) for f in traceback.extract_tb(e.__traceback__)[-3:]])
        sys.exit(1)
