"""Stage host-only role files. Run once as root under the approved release directory."""
import json,os,stat,subprocess as sp,runpy
from pathlib import Path
from urllib.parse import urlsplit

def stage():
    os.umask(0o077)
    cwd=Path('/root/trading_system')
    root=Path('/var/lib/grid-locked157')
    os.chdir(root)
    dest=root/'business158'
    if os.getuid()!=0 or not __debug__ or dest.exists():
        raise PermissionError
    env=dict(i.strip().split('=',1) for i in open('/etc/grid-custody-restore.env') if i.startswith('GRID_'))
    p=Path(env['GRID_CUSTODY_DB_PATH'])
    n=p.with_name(p.name.replace('grid_execution_', 'grid_notifications_'))
    assert n!=p and p.parent==cwd/'data/grid'
    gate=runpy.run_path('issue_gate.py')
    db=gate['read_db'](p,6)
    assert db['state']['state']=='LOCKED' and not db['epoch']
    gate['observer_credentials'](Path('/etc/grid-observer55'),db['meta']['account_identity'])
    service=json.loads(sp.check_output(['docker','compose','--profile','maintenance-disabled-97',
        'config','--format','json'],cwd=cwd,stderr=sp.PIPE))['services']
    a=service['grid-notifier']['environment']
    b=service['grid-pg-projector']['environment']
    for e in [a,b]:
        assert Path(e['GRID_EXECUTION_DB']).name==p.name
        assert Path(e['GRID_NOTIFICATION_DB']).name==n.name
        assert e['GRID_SUBACCOUNT_MODE']=='classic'
    assert b['GRID_ACCOUNT_ID']=='grid_pm_ethusdt_01'
    url=urlsplit(a['FEISHU_WEBHOOK_GRID'])
    assert url.scheme=='https' and url.hostname=='open.feishu.cn' and url.path.startswith('/open-apis/bot/v2/hook/')
    assert b['DATABASE_HOST']=='postgres' and b['DATABASE_USER']=='trading_user'
    assert b['DATABASE_NAME']=='trading_platform' and b['DATABASE_PASSWORD']
    settings={'notifier':dict(webhook=a['FEISHU_WEBHOOK_GRID']),
              'projector':dict(host=b['DATABASE_HOST'],port=int(b['DATABASE_PORT']),
              database=b['DATABASE_NAME'],user=b['DATABASE_USER'],password=b['DATABASE_PASSWORD'])}
    dest.mkdir(mode=0o700)
    variables={}
    for k,path in [('EXEC',p),('NOTICE',n)]:
        for suffix in ('','-shm','-wal'):
            x=Path(str(path)+suffix)
            st=x.lstat()
            assert x.resolve()==x and st.st_uid==0 and stat.S_ISREG(st.st_mode)
        variables[k]=str(path)
    (dest/'paths.env').write_text(''.join(f'GRID_{k}_SOURCE={v}\n' for k,v in variables.items()))
    for role,data in settings.items():
        (dest/(role+'.json')).write_text(json.dumps(data))
    print('role files prepared, root only')
if __name__=='__main__':
    stage()
