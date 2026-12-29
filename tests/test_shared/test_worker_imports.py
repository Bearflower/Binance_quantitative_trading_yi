"""Use clean processes so pytest's own imports cannot hide eager loading."""
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


def isolated(code):
    subprocess.run([sys.executable, '-B', '-c', textwrap.dedent(code)],
                   cwd=Path(__file__).resolve().parents[2], check=True, timeout=30)


@pytest.mark.parametrize('name', [
    'strategies.grid.realtime.main',
    'strategies.grid.execution.notification_worker',
    'strategies.grid.execution.main',
    'strategies.grid.execution.dashboard_snapshot',
    'strategies.grid.execution.pg_projection',
    'scripts.continuous_execution_facts',
    'shared.egress_budget',
])
def test_worker_does_not_load_strategy_analysis(name):
    isolated(f"""
        import importlib, sys
        importlib.import_module({name!r})
        assert 'strategies.grid.strategy' not in sys.modules
        assert 'pandas' not in sys.modules
        assert 'numpy' not in sys.modules
    """)


def test_package_exports_and_entrypoint_are_preserved():
    isolated("""
        import shared
        from shared import *
        import strategies.grid as grid
        from strategies.grid.main import main
        from strategies.grid import GridStrategy
        from strategies.grid.strategy import GridStrategy as implementation
        from shared.indicators import TechnicalIndicators as indicators
        assert GridStrategy is implementation and grid.main is main and callable(main)
        assert TechnicalIndicators is indicators
        assert len(shared.__all__) == 9
        for key in shared.__all__:
            assert getattr(shared, key) is globals()[key]
        assert not hasattr(shared, 'missing_export')
    """)
