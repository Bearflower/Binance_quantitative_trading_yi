"""The historical CLI delegates reports without creating an HRS-looking producer."""
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

ROOT=Path(__file__).resolve().parents[2]
SOURCE=ROOT/'deployment/daily-dec7-observation-fix/legacy_report_entry.py'
REVISION='fba781ac7bdceae3834801ce0d92e7ad427ce157'


def load():
    spec=importlib.util.spec_from_file_location('legacy_hrs_entry',SOURCE)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def setup_entry(tmp_path,monkeypatch):
    entry=load();path=tmp_path/'activate.py';monkeypatch.setattr(entry,'__file__',str(path))
    source='''"""Original collector help."""
import json,sys
from pathlib import Path
SERVICE='legacy-service'
def activate(folder,revision,report_start=None,report_end=None):
    assert not report_start, 'legacy report producer must never run'
    print(json.dumps(dict(folder=str(folder),revision=revision,report_end=report_end,file=__file__,argv=sys.argv)))
'''
    digest=hashlib.sha256(source.encode()).hexdigest()
    monkeypatch.setattr(entry,'LEGACY_SHA256',digest)
    (tmp_path/('activate.legacy-'+digest+'.py')).write_text(source)
    folder=tmp_path/'packet';folder.mkdir()
    monkeypatch.setattr(entry,'REPORT_FOLDERS',(folder,))
    calls=[]
    def read(now,*,start=None,end=None):
        calls.append(dict(now=now,start=start,end=end))
        return dict(report_version='exact-source',start_inclusive=start,end_exclusive=end,value='0.01')
    monkeypatch.setattr(entry,'load_ops',lambda:SimpleNamespace(read_mode_report=read))
    return entry,folder,calls


def test_official_report_cli_preserves_explicit_window_and_raw_json_without_legacy_run(tmp_path,monkeypatch,capsys):
    entry,folder,calls=setup_entry(tmp_path,monkeypatch)
    entry.main([str(folder),REVISION,'--report-start','2026-10-01T00:00:00Z','--report-end','2026-11-01T00:00:00Z'])
    row=json.loads(capsys.readouterr().out)
    assert row['start_inclusive']=='2026-10-01T00:00:00Z'and row['end_exclusive']=='2026-11-01T00:00:00Z'
    assert len(calls)==1 and row['value']=='0.01'


def test_activate_api_preserves_omitted_end(tmp_path,monkeypatch,capsys):
    entry,folder,calls=setup_entry(tmp_path,monkeypatch)
    entry.activate(folder,REVISION,report_start='2026-10-01T00:00:00+08:00')
    assert json.loads(capsys.readouterr().out)['end_exclusive']is None
    assert calls[0]['end']is None


def test_nonreport_api_and_cli_delegate_original_source_with_original_file_and_argv(tmp_path,monkeypatch,capsys):
    entry,folder,calls=setup_entry(tmp_path,monkeypatch)
    original_argv=[str(tmp_path/'activate.py'),str(folder),REVISION]
    monkeypatch.setattr(sys,'argv',original_argv)
    entry.main()
    result=json.loads(capsys.readouterr().out)
    assert result['file']==str(tmp_path/'activate.py')and result['argv']==original_argv
    assert result['folder']==str(folder.resolve())and not calls
    assert entry.SERVICE=='legacy-service'
    entry.activate(folder,REVISION,report_end='ignored-without-start')
    assert json.loads(capsys.readouterr().out)['report_end']=='ignored-without-start'


def test_help_keeps_original_description_and_options(tmp_path,monkeypatch,capsys):
    entry,_,_=setup_entry(tmp_path,monkeypatch)
    with pytest.raises(SystemExit)as error:entry.main(['--help'])
    assert error.value.code==0
    text=capsys.readouterr().out
    assert 'Original collector help.'in text and '--report-start'in text and '--report-end'in text


def test_report_failure_never_becomes_success_or_prints_credentials(tmp_path,monkeypatch,capsys):
    entry,folder,_=setup_entry(tmp_path,monkeypatch)
    def fail(*args,**kwargs):raise subprocess.CalledProcessError(17,['docker','exec','fixed-observer'])
    monkeypatch.setattr(entry,'load_ops',lambda:SimpleNamespace(read_mode_report=fail))
    with pytest.raises(subprocess.CalledProcessError)as error:entry.main([str(folder),REVISION,'--report-start','start'])
    assert error.value.returncode==17 and not capsys.readouterr().out


def test_backup_digest_drift_blocks_all_paths_before_ops_or_original_code(tmp_path,monkeypatch,capsys):
    entry,folder,calls=setup_entry(tmp_path,monkeypatch)
    (tmp_path/('activate.legacy-'+entry.LEGACY_SHA256+'.py')).write_text('raise RuntimeError("private payload")')
    for args in ([str(folder),REVISION],[str(folder),REVISION,'--report-start','start']):
        with pytest.raises(ValueError,match='sealed legacy source digest mismatch'):entry.main(args)
    assert not calls and not capsys.readouterr().out


def test_actual_cli_stdout_and_error_exit_without_docker(tmp_path):
    entry=load()
    collector='''"""Collector help."""
def activate(folder,revision,report_start=None,report_end=None):
    raise SystemExit(9)
'''
    digest=hashlib.sha256(collector.encode()).hexdigest()
    sidecar=tmp_path/('activate.legacy-'+digest+'.py');sidecar.write_text(collector)
    ops=tmp_path/'report_ops.py'
    ops.write_text('''def read_mode_report(now, *, start=None, end=None):
    if start=='fail':raise RuntimeError('report unavailable')
    return dict(start=start,end=end,report_version='sealed-fixture')
''')
    script=tmp_path/'activate.py'
    source=SOURCE.read_text().replace(entry.LEGACY_SHA256,digest)
    source=source.replace("OPS_PATH = Path('/root/trading_system/ai_tuner/ops/hrs_observation.py')",'OPS_PATH = Path('+repr(str(ops))+')')
    script.write_text(source)
    folder=str(entry.REPORT_FOLDERS[0])
    done=subprocess.run([sys.executable,str(script),folder,REVISION,'--report-start','start','--report-end','end'],capture_output=True,text=True)
    assert done.returncode==0 and json.loads(done.stdout)==dict(start='start',end='end',report_version='sealed-fixture')
    failed=subprocess.run([sys.executable,str(script),folder,REVISION,'--report-start','fail'],capture_output=True,text=True)
    assert failed.returncode==1 and not failed.stdout
    collector_done=subprocess.run([sys.executable,str(script),folder,REVISION],capture_output=True,text=True)
    assert collector_done.returncode==9 and not collector_done.stdout


def test_report_rejects_unreviewed_folder_or_revision_without_execution(tmp_path,monkeypatch,capsys):
    entry,folder,calls=setup_entry(tmp_path,monkeypatch)
    for path,revision in ((folder,'a'*40),(tmp_path/'unreviewed',REVISION)):
        with pytest.raises(ValueError,match='unsupported sealed report packet'):
            entry.activate(path,revision,report_start='start')
    assert not calls and not capsys.readouterr().out
