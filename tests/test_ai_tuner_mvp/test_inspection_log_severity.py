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
