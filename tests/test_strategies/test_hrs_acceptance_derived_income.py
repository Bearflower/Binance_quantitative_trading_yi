"""Exercise the actual economic reader through the acceptance consumer."""
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from strategies.hrs import acceptance_report as reporter
from tests.test_strategies.test_hrs_acceptance_report import (
    ACCOUNT, NOW, START, engineering_evidence, lifecycle_sources,
)


@pytest.mark.asyncio
@pytest.mark.parametrize('problem', [None, 'missing', 'amount', 'evidence',
                                     'algorithm', 'conflict', 'coverage'])
async def test_acceptance_consumes_exact_other_strategy_derived_funding_and_keeps_gates(monkeypatch, problem):
    fills, owners, incomes, _ = lifecycle_sources(6)
    inception = START - timedelta(seconds=10)
    extra = dict(account_id=ACCOUNT, symbol='FOREIGNUSDT', trade_id=None, tran_id=900001,
                 income_type='SPECIAL_FUNDING_FEE', income=Decimal('-.49634285'), asset='USDT',
                 event_time_utc=START + timedelta(minutes=30))
    incomes.append(extra)
    derived = dict(extra, strategy='new_coin', method='verified_position_interval',
                   algorithm_version=1, evidence={'reconstruction': 'reverse_from_flat',
                   'fill_orders': [['501', '601'], ['502', '602']]})
    if problem == 'amount':
        derived['income'] = Decimal('-.4')
    elif problem == 'evidence':
        derived['evidence'] = {}
    elif problem == 'algorithm':
        derived['algorithm_version'] = None
    manual = [dict(extra, strategy='grid', evidence={'review': 'exact identity'},
                   reviewed_by='operator')] if problem == 'conflict' else []
    cursors = [dict(source='um/income', account_id=ACCOUNT, income_type=kind, symbol=None,
                    window_start_ms=int(inception.timestamp()*1000),
                    covered_until_ms=int(NOW.timestamp()*1000)+1,
                    page_complete=True, request_status='ok')
               for kind in ('COMMISSION', 'REALIZED_PNL', 'FUNDING_FEE', 'SPECIAL_FUNDING_FEE')]
    cursors += [dict(cursors[0], source='userTrades', income_type=None, symbol=symbol)
                for symbol in ['FOREIGNUSDT'] + [f'S{n}USDT' for n in range(6)]]
    if problem == 'coverage':
        cursors = [c for c in cursors if c['income_type'] != 'SPECIAL_FUNDING_FEE']
    queries, observed = [], {}
    captures = engineering_evidence(6)

    class Connection:
        @asynccontextmanager
        async def transaction(self, **kwargs):
            assert kwargs == dict(isolation='repeatable_read', readonly=True)
            yield

        async def fetchrow(self, sql, *args):
            if 'hrs_equity_segment' in sql:
                return dict(inception=inception, opening_evidence={'account_flat_anchor_certified': True})
            if 'hrs_loss_gate_state' in sql:
                return dict(version=1, ledger_state={'as_of': NOW.isoformat()})
            raise AssertionError(sql)

        async def fetch(self, sql, *args):
            queries.append(sql)
            if 'GROUP BY run_id' in sql:
                return []
            if 'execution_fact_fill' in sql:
                return fills
            if 'execution_fact_income' in sql:
                return incomes
            if 'trade_records' in sql:
                return owners
            if 'execution_fact_cursor' in sql:
                return cursors
            if 'reviewed_income_attribution' in sql:
                return manual
            if 'derived_income_attribution' in sql:
                return [] if problem == 'missing' else [derived]
            raise AssertionError(sql)

        async def cursor(self, sql, *args, **kwargs):
            if 'hrs_decision_evidence' in sql:
                for row in captures:
                    yield row
            else:
                assert 'hrs_equity_evidence' in sql

    connection = Connection()

    @asynccontextmanager
    async def acquire():
        yield connection

    async def integrity(*args):
        return None

    original_reader = reporter.read_monthly_economic_report

    async def read(*args, **kwargs):
        observed['kwargs'] = kwargs
        observed['economic'] = await original_reader(*args, **kwargs)
        return observed['economic']

    monkeypatch.setattr(reporter, 'require_income_integrity', integrity)
    monkeypatch.setattr(reporter, 'read_monthly_economic_report', read)
    report = await reporter.build_report(SimpleNamespace(pool=SimpleNamespace(acquire=acquire)),
                                         account_id=ACCOUNT, as_of=NOW)
    assert report['database_snapshot_coherent'] is True, report.get('source_error_type')
    assert observed['kwargs']['include_reviewed_overrides'] is True
    assert observed['kwargs'].get('include_derived_attribution') is True
    assert any('derived_income_attribution' in sql for sql in queries)
    financial = report['financial']
    # A sixth closed lifecycle must not replace any member of the fixed first five.
    assert financial['observed_closed_lifecycles'] == 6
    assert [s['symbol'] for s in financial['samples']] == [f'S{n}USDT' for n in range(5)]
    if problem is None:
        assert observed['economic']['unattributed'] == []
        assert observed['economic']['by_strategy']['new_coin']['funding_usdt'] == '-0.49634285'
        assert financial['status'] == 'READY'
        assert all(Decimal(s['net_income_usdt']) == Decimal('9.7') for s in financial['samples'])
    else:
        assert financial['status'] == 'PENDING'
        assert all(s['net_income_usdt'] is None for s in financial['samples'])
        if problem == 'conflict':
            assert observed['economic']['attribution_conflicts'][0]['reason'] == 'manual_derived_conflict'
        elif problem == 'coverage':
            assert observed['economic']['coverage_gaps']
        else:
            assert observed['economic']['unattributed'][0]['reason'] in (
                'funding_owner_unproven', 'derived_identity_mismatch')
