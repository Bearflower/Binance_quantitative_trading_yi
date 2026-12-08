"""巡检读取真实挂载路径；既不访问币安，也不导出容器密钥。"""
import json
from pathlib import Path, PurePosixPath
import sqlite3


def mounted_path(container, path):
    p=PurePosixPath(path)
    if not p.is_absolute() or '..' in p.parts:raise ValueError('invalid runtime path')
    for m in sorted(container['Mounts'],key=lambda m:len(m['Destination']),reverse=True):
        try:relative=p.relative_to(m['Destination'])
        except ValueError:continue
        return Path(m['Source'])/str(relative)
    raise ValueError('runtime path not mounted')


def collect_execution(containers, now_ms):
    try:
        import importlib.util
        import os
        source=Path(os.environ.get('TRADING_ROOT','/root/trading_system'))/'strategies/grid/execution/risk_evidence.py'
        if os.path.isfile(source):
            spec=importlib.util.spec_from_file_location('grid_execution_risk_evidence',source)
            module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
            inspect_execution=module.inspect_execution
        else:
            from strategies.grid.execution.risk_evidence import inspect_execution
        by_name={c['Name'].lstrip('/'):c for c in containers}
        executor=by_name['trading_system-grid-executor'];projector=by_name['trading_system-grid-pg-projector']
        env=dict(x.split('=',1) for x in executor['Config']['Env'])
        pg_env=dict(x.split('=',1) for x in projector['Config']['Env'])
        db=mounted_path(executor,env['GRID_EXECUTION_DB'])
        heartbeat=json.loads(mounted_path(executor,env['GRID_EXECUTION_HEARTBEAT']).read_text())
        pg=json.loads(mounted_path(projector,pg_env.get('GRID_PG_HEARTBEAT','/app/data/grid_pg_heartbeat.json')).read_text())
        conn=sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)
        try:
            conn.execute('BEGIN')
            report=inspect_execution(conn,now_ms,heartbeat,pg)
            # 关联按轮次/时间标记，不把之后成交宣称为预警造成。
            report['related_fills']=[dict(zip(('trade_id','exchange_order_id','client_order_id','epoch_id','side','quantity','price','recorded_ms'),r)) for r in conn.execute(
                'SELECT f.trade_id,f.exchange_order_id,f.client_order_id,o.epoch_id,o.side,f.quantity,f.price,f.created_at_ms FROM fill f JOIN order_intent o USING(client_order_id) WHERE f.created_at_ms>=? ORDER BY f.created_at_ms,f.trade_id',(now_ms-7*86400000,))]
            account=env['GRID_ACCOUNT_ID']
            mode=env.get('GRID_SUBACCOUNT_MODE','pm')
            if mode not in ('pm','classic'):raise ValueError('unknown account mode')
            if pg_env.get('GRID_ACCOUNT_ID')!=account or pg_env.get('GRID_SUBACCOUNT_MODE','pm')!=mode:raise ValueError('projector account mismatch')
            report['account_id']=account+(':classic' if mode=='classic' else '')
            report['available']=True
            return report
        finally:conn.close()
    except Exception as exc:
        return dict(available=False,failures=['execution evidence unavailable: '+type(exc).__name__])


def render_execution(report):
    if not report.get('available'):return '实盘保护：无法核验；'+ '；'.join(report.get('failures',[]))+'\n'
    epoch=report.get('epoch') or {};engine=report['engine']
    labels={'VERIFIED_RECENT':'近期交易所核验快照有效','NOT_REQUIRED':'空仓无需止损','UNVERIFIED':'无法核验'}
    return ('实盘轮次：'+str(epoch.get('id','无'))+'；状态：'+engine['state']+'\n'
            +'暂停/锁定原因：'+str(engine.get('lock_reason') or '无')+'\n'
            +'账本净仓：'+report['position']+' ETH；配对剩余量：'+report['paired_quantity']+' ETH\n'
            +'配对核验：账本数量；交易所reduceOnly现场需独立核验，不足覆盖可能为暂不可挂单\n'
            +'止损保护：'+labels[report['protection_status']]+'\n'
            +'PG投影：'+str(report['projector'].get('status','未知'))+'（心跳检查，非逐笔对账）\n'
            +'近7日预警执行证据：'+str(len(report['events']))+' 条；缺少现场：'+str(len(report.get('missing_event_ids',[])))+' 条\n')
