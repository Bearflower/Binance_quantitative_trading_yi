"""Read-only host source health; waiting for natural samples is not a read failure."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re

# Keep these fixed allowlists aligned with strategies.hrs.acceptance_report.
# This host script deliberately imports no trading application dependencies.
SOURCE_ERROR_CODES = frozenset({
    'account_or_database_pool_unavailable', 'reconciled_source_stale_or_noncausal',
    'reconciled_source_stale', 'reconciled_source_noncausal',
    'equity_archive_parent_hash_mismatch', 'report_source_budget_configuration_invalid',
    'report_source_payload_budget_exceeded', 'report_source_row_budget_exceeded',
    'report_retained_evidence_budget_exceeded', 'report_parent_payload_budget_exceeded',
    'report_source_structure_budget_exceeded',
})
SOURCE_ERROR_PHASES = frozenset({
    'configuration', 'income_integrity', 'technical_evidence', 'financial_source',
    'lifecycle_evidence', 'economic_report', 'equity_archive', 'funding_reference',
    'financial_reconciliation', 'budget_sources',
})


def assess(report, *, now, max_age_seconds):
    try:
        stamp = datetime.fromisoformat(report['generated_at'])
        if stamp.tzinfo is None or not 0 <= (now-stamp).total_seconds() <= max_age_seconds:
            return 'ERROR', 'HRS 验收报告过期或时间无效'
        if report.get('status') not in ('PENDING', 'OBSERVATION_READY'):
            return 'ERROR', 'HRS 验收报告状态无效'
        if (report.get('database_snapshot_coherent') is not True or report.get('source_error_type')
                or report.get('source_error_code') or report.get('source_error_phase')):
            safe = []
            value = report.get('source_error_type')
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z_]{1,100}', value):
                safe.append(value)
            for key, allowed in (('source_error_code', SOURCE_ERROR_CODES),
                                 ('source_error_phase', SOURCE_ERROR_PHASES)):
                value = report.get(key)
                if isinstance(value, str) and value in allowed:
                    safe.append(value)
            return 'ERROR', 'HRS 验收来源读取失败' + ('：' + ', '.join(safe) if safe else '')
        return 'OK', 'HRS 验收来源读取正常，业务验收状态：' + report['status']
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return 'ERROR', 'HRS 验收报告格式无效'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report', type=Path,
                        default=Path('/root/trading_system/logs/hrs-acceptance/hrs-acceptance.json'))
    parser.add_argument('--max-age-seconds', type=int, default=1800)
    args = parser.parse_args()
    if args.max_age_seconds <= 0:
        parser.error('--max-age-seconds 必须为正整数')
    try:
        if args.report.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('报告文件超过读取上限')
        report = json.loads(args.report.read_text())
        status, message = assess(report, now=datetime.now(timezone.utc),
                                 max_age_seconds=args.max_age_seconds)
    except (OSError, ValueError):
        status, message = 'ERROR', 'HRS 验收报告无法读取'
    print(message)
    return 0 if status == 'OK' else 1


if __name__ == '__main__':
    raise SystemExit(main())
