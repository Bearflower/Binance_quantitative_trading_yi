"""在原账户锁内核对修正后的完整风险来源并记录受控解除。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import asyncpg

from strategies.hrs.equity_evidence import canonical
from strategies.hrs.equity_history_gap import apply_conservative_bounds
from strategies.hrs.equity_reconciliation import effective_checkpoints
from strategies.hrs.loss_gate_repository import LossGateRepository, ledger_to_dict
from strategies.hrs.temporary_gap_waiver import instant


async def main(plan):
    parts=urlsplit(os.environ['DATABASE_URL'])
    url=urlunsplit(parts._replace(query=urlencode([(k,v) for k,v in parse_qsl(parts.query) if k!='schema'])))
    pool=await asyncpg.create_pool(url,min_size=1,max_size=1)
    try:
        repo=LossGateRepository(SimpleNamespace(pool=pool))
        async with repo.locked(plan['account_id'],plan['segment_id']) as session:
            current=await session.load()
            c=session.connection
            from shared.accounting.income_integrity import require_income_integrity
            await require_income_integrity(c,plan['account_id'])
            now=await c.fetchval('SELECT clock_timestamp()')
            row=await c.fetchrow("""SELECT g.*,e.payload FROM trading.strategy_equity_gate g
                JOIN trading.hrs_equity_evidence e ON e.account_id=g.account_id
                    AND e.evidence_sha256=g.evidence_sha256
                WHERE g.account_id=$1 AND g.strategy_id='hrs'""",plan['account_id'])
            assert row['ready'] and row['allowed'] and row['as_of']<=now<row['valid_until']
            assert current.gate.rolling_latched and not current.gate.daily_latched
            raw=json.loads(row['payload']) if isinstance(row['payload'],str) else row['payload']
            assert canonical(raw)[1]==row['evidence_sha256']
            assert raw['result']['ledger_version']==current.version
            assert instant(raw['as_of'])==current.ledger.as_of==row['as_of']
            assert timedelta(0)<=now-current.ledger.as_of<timedelta(seconds=120)
            assert raw['source_collection']['complete'] is True and raw['source_collection']['gaps']==[]
            assert raw['current_income_report']['id_match_and_coverage_complete'] is True
            assert raw['current_income_report']['coverage_gaps']==[]
            assert raw.get('temporary_gap_waiver',{}).get('status')=='active'
            source=raw['history_gap_bounds']
            expected=set(plan['receipt_sha256'])
            refs={r['receipt_sha256']:r for r in source['receipts']}
            assert expected<=refs.keys()
            for key in expected:
                assert canonical(refs[key]['receipt'])[1]==key
                actual=await c.fetchval('SELECT receipt FROM trading.hrs_equity_reconciliation WHERE account_id=$1 AND receipt_sha256=$2',
                                       plan['account_id'],key)
                actual=json.loads(actual) if isinstance(actual,str) else actual
                assert canonical(actual)[1]==key
                values=[b for b in source['bounds'] if b.get('receipt_sha256')==key]
                assert values and all(b.get('valuation_method')=='matched_trade_cash_states_v2' for b in values)
            samples=await effective_checkpoints(c,plan['account_id'],plan['segment_id'])
            checked=apply_conservative_bounds(replace(current.gate,rolling_latched=False,rolling_latch_scope=None),
                                             current.ledger,samples,source['bounds'])
            assert not checked.rolling_latched and not checked.daily_latched
            # 全部实际检查点和全部已验证边界都参与最终复算。
            cutoff=max(current.ledger.inception,current.ledger.as_of-timedelta(days=30))
            events=[(p.as_of,p.nav,p.nav) for p in samples if cutoff<=p.as_of<=current.ledger.as_of]
            events.extend((instant(b['as_of']),Decimal(b['low_nav']),Decimal(b['high_nav']))
                          for b in source['bounds'] if cutoff<=instant(b['as_of'])<=current.ledger.as_of)
            peak=Decimal(0)
            worst=Decimal(0)
            for at,low,high in sorted(events):
                peak=max(peak,high)
                worst=max(worst,1-low/peak)
            method_hash=hashlib.sha256(Path('/app/strategies/hrs/accepted_live_gap.py').read_bytes()).hexdigest()
            assert method_hash==plan['correction_source_sha256']
            proof=dict(kind='hrs_matched_trade_cash_gap_correction_v2',account_id=plan['account_id'],
                segment_id=plan['segment_id'],source_equity_sha256=row['evidence_sha256'],
                source_ledger_version=current.version,original_receipts=sorted(expected),
                conservative_max_drawdown=str(worst),source_code_sha256=method_hash,
                bound_count=len(source['bounds']),checkpoint_count=len(samples),
                evaluated_at=now.isoformat(),approval_ref=plan['approval_ref'])
            encoded,digest=canonical(proof)
            updated=await session.reset_rolling(expected_version=current.version,
                reason='已核实两段平仓中损益重复计入，修正边界并复算全部风险来源后未触线',
                evidence=encoded,at=now)
            print(json.dumps(dict(proof=proof,proof_sha256=digest,reset_version=updated.version,
                                  rolling_latched=updated.gate.rolling_latched),ensure_ascii=False),flush=True)
    finally:
        await pool.close()


asyncio.run(main(json.loads(os.environ['HRS_GAP_REVIEW_PLAN'])))
