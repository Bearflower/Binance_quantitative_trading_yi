#!/usr/bin/env bash
# 仅用临时数据库。STOP_TEST_DSN 的独立安全校验固定使用回环地址和 55432 端口。
# 用 PATH 选择 PostgreSQL，PYTHON 指向 Python 3.11。不要接受外部数据库地址。
set -euo pipefail
umask 077
cd "$(dirname "$0")/../.."
bin=$(pg_config --bindir)
export PATH="$bin:$PATH"
python_bin=${PYTHON:-python3}
"$python_bin" -c 'import socket,sys
assert sys.version_info >= (3,11)
with socket.socket() as s:
    s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
    s.bind(("127.0.0.1",55432))
    s.listen()'
unset PGSERVICE PGSERVICEFILE PGHOST PGHOSTADDR PGDATABASE PGUSER PGPORT PGOPTIONS
port=55432
d=$(mktemp -d /tmp/refactor.XXXXXXXX)
cleanup() {
    if [[ -e "$d/db/postmaster.pid" ]]; then
        "$bin/pg_ctl" -D "$d/db" -m fast -w stop || return 1
    fi
    [[ "$d" == /tmp/refactor.???????? ]] && rm -rf -- "$d"
}
trap cleanup EXIT
openssl rand -hex 24 > "$d/pass"
"$bin/initdb" -D "$d/db" -U tester --auth-local=trust --auth-host=scram-sha-256 --pwfile="$d/pass" --no-sync >/dev/null
"$bin/pg_ctl" -D "$d/db" -l "$d/pg.log" -o "-k $d -p $port -h 127.0.0.1" -w start
PGPASSWORD=$(cat "$d/pass")
export PGPASSWORD
# 入口触发器的目录校验要求 postgres 为安装者，测试库内单独创建此角色。
"$bin/psql" -X -v ON_ERROR_STOP=1 -h "$d" -p "$port" -U tester -d postgres <<'SQL'
\getenv ephemeral_password PGPASSWORD
CREATE ROLE postgres LOGIN SUPERUSER PASSWORD :'ephemeral_password';
SQL
create_test_db() {
    "$bin/createdb" -h "$d" -p "$port" -U tester "$2"
    export "$1=postgresql://tester@127.0.0.1:$port/$2"
}
# 历史故障专项复测。各组独立解释器，避免行情测试替身影响资金与风控模块。
if [[ "${HISTORY_REGRESSION:-0}" = 1 && "${FULL_MATRIX:-0}" != 1 ]]; then
    create_test_db ACCOUNT_RISK_TEST_DSN account_risk_tests
    export PYTHONPATH=.
    "$python_bin" -m pytest -q -rs \
        tests/test_shared/test_{egress_budget,market_egress,egress_four}.py \
        ai_tuner/tests/test_{grid_adapter,grid_execution_evidence,grid_kline_time_window,auto_apply,job_runtime,evidence_jobs,four_portfolio,request_budget,request_budget_process,risk_incidents,risk_incidents_retry,classic_account_risk,account_risk}.py \
        tests/test_accounting/test_{uid_transport_freshness,continuous_execution_facts}.py \
        tests/test_ai_tuner_mvp/test_{grid_execution_check,grid_gap_expiry,grid_market_retry,grid_risk_replay,grid_weekly_evidence,income_cutover_pending}.py
    "$python_bin" -m pytest -q -rs tests/test_allocation_remediation/test_holdings_floor.py \
        tests/test_strategies/test_capital_allocation_enforcement.py
    PYTHON="$python_bin" bash scripts/ops/test_morning_reports.sh
    exit 0
fi
create_test_db ENTRY_ACTIVITY_TEST_DSN entry_activity_tests
export ENTRY_ACTIVITY_TEST_DSN=${ENTRY_ACTIVITY_TEST_DSN/tester@/postgres@}
create_test_db ENTRY_PROTOCOL_TEST_DSN entry_protocol_tests
create_test_db CAPITAL_HISTORY_TEST_DSN capital_history_tests
create_test_db ALLOCATION_TEST_DSN allocation_tests
create_test_db HRS_PUBLISHER_TEST_DSN hrs_publisher_race_tests
create_test_db HRS_STORAGE_TEST_DSN hrs_storage_tests
create_test_db HRS_TEST_POSTGRES_DSN hrs_capture_tests
create_test_db ACCOUNT_RISK_TEST_DSN account_risk_tests
create_test_db STOP_TEST_DSN stop_tests
create_test_db CLASSIC_RUNTIME_TEST_DSN classic_runtime_tests
create_test_db LEDGER_TEST_DSN ledger_tests
create_test_db ATTRIBUTION_TEST_DSN attribution_tests
"$bin/psql" -X -v ON_ERROR_STOP=1 -h "$d" -p "$port" -U tester -d stop_tests \
    -c 'create schema trading; create role trading_user' \
    -f database/postgres/init-scripts/16-aggressive-stop-bindings.sql
# 可选依赖为 K 线服务的 databases 与 SQLAlchemy，隔离于主回归的导入路径。
if [[ -n "${KLINE_TEST_DEPS:-}" || "${FULL_MATRIX:-0}" = 1 ]]; then
    create_test_db KLINE_TEST_DSN kline_repair_tests
    (cd services/kline_service
     TZ=UTC DATABASE_URL="$KLINE_TEST_DSN" PYTHONPATH=.:"${KLINE_TEST_DEPS:-.}" \
        "$python_bin" ../../scripts/ops/check_hourly_gap_local.py)
fi
if [[ "${FULL_MATRIX:-0}" = 1 ]]; then
    create_test_db RISK_TEST_DSN risk_tests
    create_test_db INGESTION_TEST_DSN ingestion_tests
    create_test_db HRS_INDEX_TEST_DSN hrs_index_test
    create_test_db AI_TUNER_SNAPSHOT_TEST_DSN snapshot_test
    create_test_db AI_TUNER_FUNDING_TEST_DSN funding_test
    create_test_db XAU_ATTRIBUTION_TEST_DSN xau_attribution_test
    export AI_TUNER_FUNDING_TEST_DB_ACK=disposable AI_TUNER_SNAPSHOT_TEST_DB_ACK=disposable
    export XAU_ATTRIBUTION_TEST_DB_ACK=disposable
    # 按模块另起解释器，避免服务侧测试桩替换全局 shared 包。
    failed=0
    run_group() {
        local label=$1
        shift
        echo "=== $label ==="
        PYTHONPATH=.:"${HTTP_TEST_DEPS:-.}" "$python_bin" -m pytest -q --tb=short -ra "$@" || failed=1
    }
    run_group ai_tuner --import-mode=importlib ai_tuner/tests
    for group in tests/test_*/; do
        if [[ "$group" == tests/test_shared/ ]]; then
            # 此项已在上方真实的回环 HTTP 服务存活期间运行，避免在停服后重复计为跳过。
            run_group "$group" "$group" --deselect tests/test_shared/test_kline_service.py::TestIntegration::test_real_get_klines
        else
            run_group "$group" "$group"
        fi
    done
    if [[ -n "${CHART_PYTHON:-}" ]]; then
        chart=tests/test_full_review_backtests.py::test_new_coin_chart_files_are_created
        echo '=== charts ==='
        PYTHONPATH=.:"${CHART_TEST_DEPS:-.}" "$CHART_PYTHON" -m pytest -q --tb=short "$chart" || failed=1
        run_group root tests/test_*.py --deselect "$chart"
    else
        run_group root tests/test_*.py
    fi
    run_group integration tests/integration/test_{btc_eth_strategy,grid_strategy,new_coin_strategy,v6_16_7_fix}.py
    for group in ai_tuner/{allocation,reconciler}/tests strategies/{btc_eth,btc_eth_aggressive,hrs,new_coin}/tests backtest/grid/tests dashboard/backend/tests; do
        run_group "$group" "$group"
    done
    for group in strategies/btc_eth strategies/new_coin; do
        run_group "$group" "$group"/test_*.py
    done
    exit "$failed"
fi
# 行情服务与其他测试仓使用不同的 services 包，单独加载以免与测试替身冲突。
PYTHONPATH=. "$python_bin" -m pytest -q --tb=short -rs tests/test_shared/test_{egress_budget,market_egress,egress_four}.py
PYTHONPATH=. "$python_bin" -m pytest -q --tb=short -rs \
    tests/test_allocation_remediation \
    tests/test_scripts/test_hrs_entry_protocol_*.py \
    tests/test_scripts/test_hrs_publisher_prefix_races.py \
    tests/test_scripts/test_{audit_classic_sampling_gaps,resource_baseline}.py \
    tests/test_scripts/test_evidence_footprint.py \
    tests/test_ai_tuner_mvp/test_container_inventory.py \
    tests/test_strategies/test_hrs_decision_capture.py \
    tests/test_strategies/test_hrs_compact_public.py \
    tests/test_strategies/test_hrs_public_storage.py \
    tests/test_ai_tuner_mvp/test_hrs_evidence_export.py \
    ai_tuner/tests/test_evidence_jobs.py \
    tests/test_scripts/test_{deploy_capacity,funding_deploy_runtime,render_remote_deploy,execution_facts_deployment,handoff_inventory,observation_check}.py \
    tests/test_strategies/test_xau_calibrated_compose.py \
    tests/test_ai_tuner_mvp/test_funding_schedule_cli.py \
    ai_tuner/tests/test_{request_budget,request_budget_process,observation_wiring,job_runtime,shutdown_lifecycle,classic*,account_risk,reduced_trial,risk_incidents*,history_process,trial_risk_evidence,risk_evidence_observation_report,attribution_window_store}.py \
    tests/test_accounting \
    tests/test_scripts/test_release_{transaction,inputs,reconcile}.py \
    tests/test_grid_execution/test_{exchange,paused_pairs,classic_exchange,request_budget}.py \
    tests/test_shared/test_{unified_execution,classic_futures_api}.py \
    tests/test_shared/test_account_mode_cutover.py \
    tests/test_scoped_release/test_probes.py \
    tests/test_scripts/test_{activity_indexes,mtpcs_slots,mtpcs_analysis,hrs_archive*,release_disk_inventory}.py \
    tests/test_strategies/test_{btc_eth*,mtpcs*,aggressive_signal_order_link,hrs_entry_protocol_registrar,decision_equivalence}.py
