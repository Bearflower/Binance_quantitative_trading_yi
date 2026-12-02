"""07:35 日报只读展示 HRS 临时授权和补证进度。"""
import datetime as dt
import json
from pathlib import Path
import subprocess

ROOT = Path('/root/trading_system')


def read_progress(now):
    sql = """BEGIN READ ONLY;
    SELECT json_build_object('payload',payload,'available_at',available_at)
    FROM hrs.hrs_decision_evidence
    WHERE kind='temporary_gap_risk_authorization' AND payload->>'account_id'='default'
    ORDER BY available_at DESC,evidence_id DESC LIMIT 1;
    COMMIT;"""
    raw = subprocess.run(['docker','exec','-i','trading_system-postgres','psql','-X','-qAt',
                          '-v','ON_ERROR_STOP=1','-U','trading_migration_admin','-d','trading_platform'],
                         input=sql,capture_output=True,text=True,check=True,timeout=15).stdout
    document = json.loads(next(line for line in raw.splitlines() if line.startswith('{')))
    p = document['payload']
    end = dt.datetime.fromisoformat(p['expires_at'])
    active = p.get('enabled') is True and dt.datetime.fromisoformat(p['effective_at']) <= now < end
    status = '有效' if active else '已到期或停用'
    folder = ROOT/'.releases'/('hrs-gap-waiver-'+p['release_source'])
    progress = json.loads((folder/'evidence-progress.json').read_text())
    return (f"HRS 七天历史缺口授权 · {status}，截止 {end.astimezone(now.tzinfo):%Y-%m-%d %H:%M:%S}。"
            f"补证核验 {progress['verified_receipts']}/{progress['required_receipts']}，"
            f"{progress['status_text']}。")
