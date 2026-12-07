"""Compatibility entry for the sealed observer collector and read-only report CLI."""
import argparse
import datetime as dt
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import types

LEGACY_SHA256 = '45c03781608b5adc490304fb9c005ea6eb96905cd01ec2c82ba4ad89ce39387c'
REPORT_REVISION = 'fba781ac7bdceae3834801ce0d92e7ad427ce157'
REPORT_FOLDERS = (
    Path('/root/trading_system/.releases/hrs-mode-report')/REPORT_REVISION,
    Path('/root/trading_system/.deploy_tmp')/('hrs-mode-observer-' + REPORT_REVISION),
)
OPS_PATH = Path('/root/trading_system/ai_tuner/ops/hrs_observation.py')


def load_legacy():
    backup = Path(__file__).with_name('activate.legacy-' + LEGACY_SHA256 + '.py')
    if backup.is_symlink() or not backup.is_file():
        raise ValueError('sealed legacy source unavailable')
    source = backup.read_bytes()
    if hashlib.sha256(source).hexdigest() != LEGACY_SHA256:
        raise ValueError('sealed legacy source digest mismatch')
    module = types.ModuleType('_sealed_hrs_observer_collector')
    # The old helper remains the logical source location for functions, help,
    # diagnostics and any relative code. The sidecar stores code bytes only.
    module.__file__ = __file__
    sys.modules[module.__name__] = module
    exec(compile(source, __file__, 'exec'), module.__dict__)
    return module


def load_ops():
    # Keep the host's established standalone import fallback for digest_outbox.
    parent = str(OPS_PATH.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    spec = importlib.util.spec_from_file_location('_sealed_hrs_report_ops', OPS_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def activate(folder, revision, report_start=None, report_end=None):
    legacy = load_legacy()
    if not report_start:
        return legacy.activate(folder, revision, report_start, report_end)
    if revision != REPORT_REVISION or Path(folder).resolve() not in {p.resolve() for p in REPORT_FOLDERS}:
        raise ValueError('unsupported sealed report packet')
    report = load_ops().read_mode_report(dt.datetime.now(dt.timezone.utc), start=report_start, end=report_end)
    # Match the original report's raw JSON stdout; no canonical digest/outbox.
    print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))


def __getattr__(name):
    if name.startswith('__'):
        raise AttributeError(name)
    return getattr(load_legacy(), name)


def main(argv=None):
    legacy = load_legacy()
    # These are the original six parser statements, without an AST/source rewrite.
    parser = argparse.ArgumentParser(description=legacy.__doc__)
    parser.add_argument('release_dir', type=Path)
    parser.add_argument('revision')
    parser.add_argument('--report-start', help='run only the read-only mode report, inclusive ISO timestamp')
    parser.add_argument('--report-end', help='exclusive ISO timestamp')
    arguments = parser.parse_args(argv)
    return activate(arguments.release_dir.resolve(), arguments.revision, arguments.report_start, arguments.report_end)


if __name__ == '__main__':
    main()
