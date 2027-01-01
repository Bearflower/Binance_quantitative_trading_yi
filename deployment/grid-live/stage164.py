"""Build an offline host bundle. No live manifests, no activation or daemon reload."""
import hashlib
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from position164 import RISK_SHA


def stage(destination):
    source = BASE.parents[1] / 'strategies/grid/execution/risk.py'
    files = {name: (BASE/name).read_bytes() for name in (
        'recover163.py', 'ledger163.py', 'runtime163.py', 'first163.py',
        'checkpoint163.py', 'position164.py', 'retired165.py', 'grid-live163.service')}
    files['risk164.py'] = source.read_bytes()
    if hashlib.sha256(files['risk164.py']).hexdigest() != RISK_SHA:
        raise ValueError('risk version')
    destination.mkdir(mode=0o700, exist_ok=False)
    with (destination/'code164.sha256').open('x') as manifest:
        for name, data in files.items():
            with (destination/name).open('xb') as target:
                target.write(data)
            manifest.write(f'{hashlib.sha256(data).hexdigest()}  {name}\n')


if __name__ == '__main__':
    stage(Path(sys.argv[1]))
