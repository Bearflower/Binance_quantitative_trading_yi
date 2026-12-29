#!/usr/bin/env bash
# K 线服务测试会替换共享模块。三个进程独立运行，避免测试桩串用。
set -euo pipefail
cd "$(dirname "$0")/../.."
python_bin=${PYTHON:-python3}
export PYTHONPATH=.
"$python_bin" -m pytest -q --tb=short tests/test_ai_tuner_mvp/test_{hrs_acceptance,hrs_acceptance_scope,hrs_minimum_policy_inspection,morning_regression,daily_digest,digest_outbox,hrs_daily_observation,daily_reporting_remediation,log_retention_check,inspection_log_severity,mtpcs_order_archive}.py tests/test_grid_dashboard tests/test_strategies/test_mtpcs_{shadow_ledger,overheat_study,shadow_recovery}.py tests/test_ai_tuner_mvp/test_hrs_{mode_report_existing_observer,report_acceptance_runtime}.py tests/test_ai_tuner_mvp/test_{xau_shadow_patrol,xau_runtime,xau_approved_transition,btc_xau_collection_calendar}.py
"$python_bin" -m pytest -q --tb=short tests/test_r01_r08_fixes/test_kline*.py
"$python_bin" -m pytest -q --tb=short tests/test_kline_service
