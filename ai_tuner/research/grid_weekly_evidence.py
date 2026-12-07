"""周度报告只消费已有PG巡检，绝不在生产调度内运行风险回放。"""
import json
from datetime import timezone
from zoneinfo import ZoneInfo


async def collect_weekly(db, start, end, accounts):
    def ms(t):
        if t.tzinfo is None:t=t.replace(tzinfo=ZoneInfo('Asia/Shanghai'))
        return int(t.astimezone(timezone.utc).timestamp()*1000)
    try:
        rows=await db.fetch_all('SELECT observed_ms,report FROM trading.grid_shadow_audit WHERE observed_ms >= $1 AND observed_ms < $2 ORDER BY observed_ms DESC LIMIT 8',ms(start),ms(end))
        selected=[]
        for row in rows:
            report=json.loads(row['report']) if isinstance(row['report'],str) else row['report']
            x=report.get('execution',{})
            # 身份是执行器journal_identity，不从账户字符串猜测；仅接受巡检明确记录的账户白名单。
            if x.get('account_id') not in accounts:continue
            selected.append(dict(observed_ms=row['observed_ms'],available=x.get('available',False),
                failures=x.get('failures',[]),events=len(x.get('events',[])),
                missing_events=len(x.get('missing_event_ids',[]))))
        return dict(status='OBSERVATION_ONLY' if selected else 'NO_LINKED_EVIDENCE',
                    audits=selected,auto_promote=False,
                    reason='巡检为运行/证据资格，未执行完整风控对照回放')
    except Exception as exc:
        return dict(status='UNAVAILABLE',audits=[],auto_promote=False,reason='PG巡检读取失败：'+type(exc).__name__)
