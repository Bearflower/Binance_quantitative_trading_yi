import pytest
from ai_tuner.ops.inspection_log_severity import severity

@pytest.mark.parametrize("line,expected", [
    ('{"level": "warning", "event": "scan_boundary_source_denied", "error": "coverage_missing"}', "warning"),
    ("2026-11-26 [warning  ] 条件单待核实 error='no eligible owner'", "warning"),
    ("2026-11-26 [error    ] 校准失败 error='权益缺失'", "error"),
    ("XAUUSDT funding refresh unavailable for 2026-11-26T00:00:00+00:00: FundingScheduleDataError", "warning"),
    ("2026-11-26 [error] XAUUSDT funding refresh unavailable: FundingScheduleDataError", "error"),
    ("ERROR: funding collection failed", "error"),
    ('INFO: 1.2.3.4 - "GET / HTTP/1.1" 500 Internal Server Error', "error"),
    ("TimeoutError", "error"),
    ('2026-11-25 13:26:12.582 UTC [1836944] user@db [local] ERROR: invalid value "[info]"', 'error'),
    ('{"level":"info","error_code":-2011}', "info"),
])
def test_levels_are_not_exception_name_keywords(line, expected):
    assert severity(line) == expected

@pytest.mark.parametrize('line,expected', [
    ('Funding schedule refresh unavailable for 2026-11-26T04:00:00+00:00: FundingScheduleDataError', 'warning'),
    ('ERROR: Funding schedule refresh unavailable for 2026-11-26T04:00:00+00:00: FundingScheduleDataError', 'error'),
    ('Funding schedule collection failed for 2026-11-26T04:00:00+00:00: FundingScheduleDataError', 'error'),
])
def test_current_funding_refresh_message(line, expected):
    assert severity(line) == expected

@pytest.mark.parametrize('line,expected', [
    ('Funding schedule refresh attempt 1/3 for 2026-12-04T09:00:00+00:00: TimeoutError', 'warning'),
    ('Funding schedule refresh attempt 3/3 for 2026-12-04T09:00:00+00:00: ClientConnectionError', 'warning'),
    ('ERROR: Funding schedule refresh attempt 1/3 for 2026-12-04T09:00:00+00:00: TimeoutError', 'error'),
    ('Funding schedule refresh attempt 4/3 for 2026-12-04T09:00:00+00:00: TimeoutError', 'error'),
    ('Funding schedule refresh attempt 1/3 for 2026-12-04T09:00:00+00:00: TimeoutError extra failure', 'error'),
    ('Funding schedule boundary refresh exhausted for 2026-12-04T09:00:00+00:00; required_fallback=False', 'error'),
    ('2026-12-05 [error] request failed error=TimeoutError error_type=TimeoutError', 'error'),
    ('2026-12-05 [warning] request retry error=TimeoutError error_type=TimeoutError', 'warning'),
])
def test_boundary_retry_is_warning_but_unknown_or_final_failures_remain_errors(line, expected):
    assert severity(line) == expected

@pytest.mark.parametrize('line,expected', [
    # 完整健康周期：complete=true 且无 error_type，attempt 内部 error_count=0 不是顶层 error_type。
    ('{"account_id":"default","attempts":[{"covered_until_ms":1796727000000,"error_count":0}],"common_covered_until_ms":1796727000000,"complete":true,"observed_at_ms":1796727003000}', 'info'),
    # 覆盖滞后：顶层 complete=false，即便结构完整也仍是告警。
    ('{"account_id":"default","attempts":[{"covered_until_ms":1796727000000,"error_count":0}],"common_covered_until_ms":1796727000000,"complete":false,"observed_at_ms":1796727003000}', 'error'),
    # 真实事件：含顶层 error_type，保持 error。
    ('{"account_id":"default","complete":false,"deferred":true,"error_type":"RuntimeError","observed_at_ms":1796727004260}', 'error'),
    # attempt 内部 error_type 触发 complete=false，保持 error。
    ('{"account_id":"default","attempts":[{"covered_until_ms":1796727000000,"error_type":"TimeoutError"}],"common_covered_until_ms":1796727000000,"complete":false,"observed_at_ms":1796727005000}', 'error'),
    # 缺 common_covered_until_ms 的普通 JSON 不得放宽，保持兜底 error。
    ('{"complete":true}', 'error'),
    # 显式 level 优先于健康心跳判定：带 level=error 的同一报告仍是 error。
    ('{"account_id":"default","common_covered_until_ms":1796727000000,"complete":true,"level":"error","observed_at_ms":1796727003000}', 'error'),
])
def test_execution_facts_complete_cycle_is_info_only_when_healthy(line, expected):
    assert severity(line) == expected


@pytest.mark.parametrize('line,expected', [
    ('2026-12-30 03:36:36,184 WARNING services.aggtrade_collector.rest_client: aggTrades 请求失败: ClientOSError', 'warning'),
    ('2026-12-30 03:36:36,184 WARNING aggtrade_collector: aggTrades 请求失败: ClientOSError', 'warning'),
    ('2026-12-30 03:36:36,184 ERROR services.aggtrade_collector.rest_client: 请求失败', 'error'),
])
def test_logging_warning_with_logger_colon_is_not_error(line, expected):
    assert severity(line) == expected


@pytest.mark.parametrize('line,expected', [
    # 管道分隔结构化级别（生产 kline 容器真实格式）：级别只看该位置，消息含「失败/异常」不提升
    ('2026-12-30 23:24:20 | WARNING  | core.collector | K 线缺口对账存在失败：group=xauusdt_1h', 'warning'),
    ('2026-12-30 23:24:20 | WARNING | core.collector | 异常重试中', 'warning'),
    ('2026-12-30 23:24:20 | ERROR   | core.collector | 请求失败', 'error'),
    ('2026-12-30 23:24:20 | CRITICAL | core.collector | 致命错误', 'error'),
    ('2026-12-30 23:24:20 | FATAL | core.collector | 崩溃', 'error'),
    ('2026-12-30 23:24:20 | INFO | core.collector | 处理完成', 'info'),
    ('2026-12-30 23:24:20 | DEBUG | core.collector | 调试', 'debug'),
])
def test_pipe_delimited_severity_is_parsed(line, expected):
    assert severity(line) == expected


@pytest.mark.parametrize("attempts", [
    [{"error_count":1}], [{"error_type":"TimeoutError"}], [{"complete":False}],
    [{"error_count":False}], None, [None],
])
def test_contradictory_execution_facts_report_is_not_healthy(attempts):
    import json
    assert severity(json.dumps(dict(complete=True, common_covered_until_ms=123,
                                    attempts=attempts))) == "error"
