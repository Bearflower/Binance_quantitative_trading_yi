"""Read-only observations of entry policy validity, independent of allocation."""
import asyncio
from datetime import timedelta
import json

from ai_tuner.monitor.reduced_trial import BEIJING, NotificationState
from shared.live_portfolio import MAIN

SQL = """SELECT a.strategy_id, p.revision, p.effective_at, p.expires_at, statement_timestamp() checked_at
FROM trading.strategy_risk_active a JOIN trading.strategy_risk_policy p
USING(account_id,strategy_id,revision)
WHERE a.account_id=$1 AND a.strategy_id=ANY($2::text[])"""


def stage(row):
    if row is None:
        return '缺少授权'
    now, start, end = (row[k] for k in ('checked_at', 'effective_at', 'expires_at'))
    if start > now or start >= end:
        return '授权尚未生效或时间异常'
    for hours, text in ((0, '已到期'), (24, '将在24小时内到期'),
                        (48, '将在48小时内到期'), (168, '将在7天内到期')):
        if end-now <= timedelta(hours=hours):
            return text
    return None


async def check_expiry(job):
    account = job.budget['account_id']
    try:
        rows = await asyncio.wait_for(job.db.fetch_all(SQL, account, list(MAIN)), 4)
        index = {r['strategy_id']:r for r in rows}
        if len(index) != len(rows) or not set(index).issubset(MAIN):
            raise ValueError('ambiguous active policy')
        states = {key:stage(index.get(key)) for key in MAIN}
    except Exception:
        return {'database':'无法核验授权'}
    return {key:dict(stage=text,revision=index[key]['revision'] if key in index else None,
                     expires_at=index[key]['expires_at'].astimezone(BEIJING).isoformat() if key in index else None)
            for key,text in states.items() if text}


async def notify_expiry(job, findings, now):
    account = job.budget['account_id']
    failed = []
    for key, item in findings.items():
        state = NotificationState(job.state_dir / f'entry-expiry-{key}.json')
        signature = json.dumps([account,key,item], sort_keys=True)
        if not state.changed(signature):
            continue
        if key == 'database':
            text = item
        elif item['expires_at']:
            text = f"{key} 第{item['revision']}版 {item['stage']}，北京时间 {item['expires_at']}"
        else:
            text = f"{key} 缺少授权"
        try:
            sent = await asyncio.wait_for(job.messenger.send_alert(
                '【主账户开仓授权提醒】', f'{account} {text}。请独立复核，月度分配不会自动续期。',
                level='warning'), 10)
            if sent:
                state.mark_delivered(signature, now)
        except Exception:
            failed.append(key)
    if failed:
        raise RuntimeError('entry expiry delivery failed for ' + ','.join(failed))
