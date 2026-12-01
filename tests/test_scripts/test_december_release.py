import copy,json
from pathlib import Path
import pytest
from scripts import server_inspection_release as release


def test_december_hrs_compiles_unused_ai_files_without_importing_scheduler(monkeypatch):
    for name in ('TARGETS','PLAN_PATH','BUNDLE_FILES'):
        monkeypatch.setattr(release,name,getattr(release,name))
    release.use_december_allocation_plan()
    doc=json.loads((release.ROOT/release.PLAN_PATH).read_text())
    hrs=next(r for r in doc['targets'] if r['name']=='trading_system-hrs')
    assert hrs['modules'] and all(x.startswith('strategies.hrs.') for x in hrs['modules'])
    release.validate_plan(doc)
    ai=next(r for r in doc['targets'] if r['name']=='ai-tuner')
    ai['modules']=[]
    with pytest.raises(release.ReleaseError,match='import scope'):
        release.validate_plan(doc)


def test_offline_source_check_compiles_every_hashed_python_file():
    receipt=dict(hashes={'ai_tuner/monitor/sampling_gap_acceptance.py':'a'*64},source='f'*40,deploy_id='00000101',modules=[])
    code=release.code_check(receipt)
    assert 'compile(' in code
    compile(code,'source_check','exec')
