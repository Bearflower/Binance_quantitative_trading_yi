import json
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from scripts import maintain_monthly_facts_host as host


@pytest.mark.parametrize('code, body, calls, expected', [
    (2, {'start_ms': 10, 'end_ms': 19, 'live_window_complete': False, 'gaps': ['fills']}, 2, 2),
    (2, {'start_ms': 5, 'end_ms': 19, 'live_window_complete': False, 'gaps': ['fills']}, 1, 2),
    (2, None, 1, 2),
    (1, None, 1, 1),
    (0, None, 2, 0),
])
def test_independent_months_preserve_failure(monkeypatch, code, body, calls, expected):
    monkeypatch.setattr(host, 'windows', lambda *a, **kw: [(10, 19), (20, 29)])
    monkeypatch.setattr(host.subprocess, 'check_output', lambda *a, **kw: '[false, 1]')
    run = Mock(side_effect=[CompletedProcess([], code, json.dumps(body), ''),
                            CompletedProcess([], 0, '', '')])
    monkeypatch.setattr(host.subprocess, 'run', run)
    assert host.main() == expected
    assert run.call_count == calls
    for call, start in zip(run.call_args_list, ['10', '20']):
        args = call.args[0]
        assert args[args.index('--start-ms') + 1] == start
        assert args[args.index('--pause-seconds') + 1] == '7'
