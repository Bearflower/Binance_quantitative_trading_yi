"""Short-lived scheduling hints. No request authorization or quota refund."""
from pathlib import Path
import os,time,json,tempfile

def directory():
    value=os.getenv('TRADING_AUX_QUEUE')
    if not value:return None
    path=Path(value)
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise ValueError("missing scheduling directory")
    return path

def publish(lane,pending):
    if lane not in ('grid','notice','evidence'):raise ValueError('unknown work group')
    root=directory()
    if not root:return
    with tempfile.NamedTemporaryFile(mode='w',dir=root,delete=False) as f:
        json.dump([int(time.monotonic()),bool(pending)],f)
        os.fchmod(f.fileno(),0o640)
    os.replace(f.name,root/(lane+'.json'))

def waiting(lane):
    root=directory()
    if not root:return False
    try:
        stamp,pending=json.loads((root/(lane+'.json')).read_text())
        return type(stamp) is int and pending is True and 0<=time.monotonic()-stamp<75
    except FileNotFoundError:return False
