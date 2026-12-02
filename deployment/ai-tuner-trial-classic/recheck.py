"""Read-only production recheck of the reported daily window; no notifications."""
import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from decimal import Decimal
import yaml
import asyncpg

from shared.database import DatabaseManager
from shared.utils import resolve_env_var
from scripts.export_execution_facts import _build_client_from_env
from shared.accounting.history_tolerance import read_history_acceptance
from ai_tuner.monitor.evidence_jobs import EvidenceJobs
from ai_tuner.monitor.reduced_trial import (
    collect_snapshot, assess_snapshot, read_activity_evidence, read_protective_exits,
    read_ordinary_executions, read_signal_execution,
)


async def main():
    account, strategy = 'default', 'btc_eth_aggressive'
    config = yaml.safe_load(Path('/app/ai_tuner/config.yaml').read_text())
    original = Path('/app/logs/reduced_trial/reports/daily-20261201T160000Z/btc_eth_aggressive.json')
    original_bytes = original.read_bytes()
    old = json.loads(original_bytes)
    start, end = (datetime.fromisoformat(old[k]) for k in ('window_start', 'window_end'))
    assert old['account_id'] == account and old['strategy_id'] == strategy
    assert start.isoformat() == '2026-11-30T16:00:00+00:00'
    assert end.isoformat() == '2026-12-01T16:00:00+00:00'
    client, code = _build_client_from_env(read_only=True)
    assert code == 0 and client.use_unified_account is False
    client.entry_activity_account_id = account
    db_config = {k: resolve_env_var(str(v)) or v for k, v in config['database'].items()}
    settings = {k: db_config[k] for k in ('host', 'database', 'user', 'password')}
    settings['port'] = int(db_config['port'])
    db = DatabaseManager(**settings, min_pool_size=1, max_pool_size=1)
    try:
        db.pool = await asyncpg.create_pool(**settings, min_size=1, max_size=1,
            server_settings={'default_transaction_read_only': 'on'})
        async with db.pool.acquire() as conn:
            assert await conn.fetchval('SHOW default_transaction_read_only') == 'on'
        evidence = await collect_snapshot(db, client, account, strategy, start, end,
            activity_reader=read_activity_evidence, protective_exit_reader=read_protective_exits,
            ordinary_execution_reader=read_ordinary_executions,
            signal_execution_reader=read_signal_execution)
        evidence['cohort_ceiling'] = Decimal(config['reduced_trial']['cohort_ceiling_usdt'][strategy])
        jobs = EvidenceJobs(db, client, None, None, config, Path('/app/logs/trial_evidence'))
        jobs._classic_policy = await read_history_acceptance(db, account)
        evidence['account_risk'] = jobs.latest_risk()
        assessment = assess_snapshot(evidence, now=datetime.now(timezone.utc), weekly=False)
        assert original.read_bytes() == original_bytes
        print('RECHECK_JSON=' + json.dumps(dict(assessment=assessment,
            original_report_sha256=hashlib.sha256(original_bytes).hexdigest(),
            original_reasons=old['reasons'], account_mode=evidence['account_mode'],
            income_report_id=evidence['income']['report_id'],
            entry_activity=evidence['entry_activity'],
            margin=evidence['exchange']['um_margin'],
            account_risk_status=evidence['account_risk']['status'],
            source_errors=evidence['source_errors'],
            database_read_only=True, original_report_unchanged=True,
            policy_mutated=False, notifications_sent=False), default=str, ensure_ascii=False))
    finally:
        await client.close()
        await db.disconnect()


asyncio.run(main())
