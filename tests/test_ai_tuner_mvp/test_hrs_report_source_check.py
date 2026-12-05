"""Host source availability must stay distinct from acceptance/sample readiness."""
from datetime import datetime,timezone,timedelta
import importlib.util
from pathlib import Path
import pytest

PATH=Path(__file__).resolve().parents[2]/'ai_tuner/ops/hrs_report_source_check.py'
NOW=datetime(2026,12,5,9,tzinfo=timezone.utc)

def module():
    assert PATH.exists(), 'source checker must be versioned'
    spec=importlib.util.spec_from_file_location('hrs_source_check',PATH)
    result=importlib.util.module_from_spec(spec);spec.loader.exec_module(result)
    return result

def report(**kwargs):
    return dict(generated_at=NOW.isoformat(),status='PENDING',database_snapshot_coherent=True,**kwargs)

def test_natural_pending_samples_are_available_sources():
    assert module().assess(report(),now=NOW,max_age_seconds=1800)[0]=='OK'

@pytest.mark.parametrize('code,phase',[
    ('reconciled_source_stale_or_noncausal','financial_source'),
    ('equity_archive_parent_hash_mismatch','equity_archive'),
    ('report_source_payload_budget_exceeded','technical_evidence'),
])
def test_source_failures_stay_errors_with_only_fixed_diagnostics(code,phase):
    r=report(source_error_type='ValueError',source_error_code=code,source_error_phase=phase);r['database_snapshot_coherent']=False
    status,message=module().assess(r,now=NOW,max_age_seconds=1800)
    assert status=='ERROR' and code in message and phase in message


def test_unknown_diagnostic_text_is_not_echoed_or_treated_as_healthy():
    r=report(source_error_type='ValueError',source_error_code='private_api_key',source_error_phase='postgresql://private-password@host');r['database_snapshot_coherent']=False
    status,message=module().assess(r,now=NOW,max_age_seconds=1800)
    assert status=='ERROR' and 'private' not in message

@pytest.mark.parametrize('change',['stale','future','naive','status','shape'])
def test_invalid_report_never_becomes_a_success(change):
    r=report()
    if change=='stale':r['generated_at']=(NOW-timedelta(seconds=1801)).isoformat()
    if change=='future':r['generated_at']=(NOW+timedelta(seconds=1)).isoformat()
    if change=='naive':r['generated_at']='2026-12-05T09:00:00'
    if change=='status':r['status']='PASS'
    if change=='shape':r=[]
    assert module().assess(r,now=NOW,max_age_seconds=1800)[0]=='ERROR'


def test_source_diagnostic_allowlists_match_the_report_producer():
    from strategies.hrs.acceptance_report import SOURCE_ERROR_CODES,SOURCE_ERROR_PHASES
    m=module()
    assert m.SOURCE_ERROR_CODES==SOURCE_ERROR_CODES
    assert m.SOURCE_ERROR_PHASES==SOURCE_ERROR_PHASES

@pytest.mark.parametrize('failed',[False,True])
def test_host_cli_reads_persisted_report_and_preserves_failure_exit_status(tmp_path,monkeypatch,capsys,failed):
    import json
    import sys
    m=module();r=report();r['generated_at']=datetime.now(timezone.utc).isoformat()
    if failed:
        r.update(database_snapshot_coherent=False,source_error_type='ValueError',
                 source_error_code='reconciled_source_stale_or_noncausal',source_error_phase='financial_source')
    path=tmp_path/'acceptance.json';path.write_text(json.dumps(r))
    monkeypatch.setattr(sys,'argv',['source-check','--report',str(path)])
    assert m.main()==(1 if failed else 0)
    text=capsys.readouterr().out
    if failed:assert 'reconciled_source_stale_or_noncausal' in text and 'financial_source' in text
    else:assert '读取正常' in text and 'PENDING' in text
