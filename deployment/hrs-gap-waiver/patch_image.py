"""仅在精确的已审查生产源码上插入临时授权投影。"""
import hashlib
import json
from pathlib import Path

plan = json.loads(Path('/tmp/waiver-plan.json').read_text())
if plan.get('phase') == 'proof':
    for relative, digest in plan['base_source_hashes'].items():
        path = Path('/app')/relative
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        replacement = (Path('/tmp/reviewed')/relative).read_text()
        assert hashlib.sha256(replacement.encode()).hexdigest() == plan['correction_source_hashes'][relative]
        compile(replacement, str(path), 'exec')
        path.write_text(replacement)
    raise SystemExit(0)
path = Path('/app/strategies/hrs/equity_service.py')
assert hashlib.sha256(path.read_bytes()).hexdigest() == plan['base_equity_service_sha256']
source = path.read_text()
before = '    async def _projection(self, connection, revision, result, evidence):\n        saved=evidence'
after = '''    async def _projection(self, connection, revision, result, evidence):
        from .temporary_gap_waiver import apply_temporary_gap_waiver
        result, waiver_expiry = await apply_temporary_gap_waiver(
            connection, self.account, result, evidence, now=self._now())
        saved=evidence'''
assert source.count(before) == 1
source = source.replace(before, after)
before = "        if result['ready']:\n            if result.get('history_status')"
after = """        if waiver_expiry is not None:
            expiry = min(expiry, waiver_expiry)
        if result['ready']:
            if result.get('history_status')"""
assert source.count(before) == 1
source = source.replace(before, after)
compile(source, str(path), 'exec')
path.write_text(source)
