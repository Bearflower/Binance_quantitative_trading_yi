import json
import pytest
from scripts.ops.grid_paging_report import report, COUNTERS
from scripts.ops.grid_paging_watch import fields


def point(ms, n, facts=None, guard='0'):
    return json.dumps(dict(**dict.fromkeys(COUNTERS, n), at_ms=ms, facts=facts, guard=guard,
                           grid=12, tuner=42, postgres=21, swap_kib=123, available_kib=1200,
                           grid_swap=10))


def test_boundary_and_missing_container():
    a, b = report(['Started service', point(59000, 11), point(61000, 12, 25, 'max'),
                   point(63000, 17, 12)])
    assert a['pgmajfault'] == 0 and 'facts_peak_bytes' not in a
    assert b['pgmajfault'] == 6 and b['max_interval_ms'] == 2000
    assert b['facts_peak_bytes'] == 25 and not b['guard_ok']


@pytest.mark.parametrize('rows', [[], [point(1, 2), point(2, 1)], [point(2, 1), point(1, 2)]])
def test_fail_on_missing_or_reset(rows):
    with pytest.raises(ValueError):
        list(report(rows))


def test_kernel_units(tmp_path):
    f = tmp_path/'stats'
    f.write_text('SwapFree: 123 kB\npgmajfault 8\n')
    assert fields(f) == {'SwapFree': 123, 'pgmajfault': 8}
