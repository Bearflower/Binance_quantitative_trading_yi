"""Raw mode reports keep the original acceptance-image financial dependency graph."""
import copy
import ctypes
import io
import json
import os
import sys
from contextlib import redirect_stdout
from types import SimpleNamespace

import pytest
from ai_tuner.ops import hrs_observation as hrs


def test_image_baseline_environment_rejects_duplicates_secrets_and_loader_overrides():
    base=['PATH=/usr/local/bin:/usr/bin:/bin','LANG=C.UTF-8','GPG_KEY='+'A'*40,
          'PYTHON_VERSION=3.11.14','PYTHON_SHA256='+'a'*64,'HRS_IMAGE_REVISION='+'b'*40,'PYTHONPATH=/app']
    assert hrs.report_image_environment(base)['PYTHONPATH']=='/app'
    for change in (['PATH=/other'],['LD_AUDIT=private'],['PYTHONSTARTUP=private'],['BINANCE_API_KEY=secret'],['TOKEN=secret']):
        with pytest.raises(ValueError):hrs.report_image_environment(base+change)


def security_mocks(monkeypatch, *, uid='65532', cap='0', nnp_rc=0):
    real_open=open
    status='\n'.join(['Uid:\t'+'\t'.join([uid]*4),'Gid:\t'+'\t'.join(['65532']*4),
        *[key+':\t'+cap for key in ('CapEff','CapPrm','CapInh','CapAmb')],'NoNewPrivs:\t1'])
    def opened(path,*args,**kwargs):
        if str(path)=='/proc/self/status':return io.StringIO(status)
        return real_open(path,*args,**kwargs)
    import builtins
    monkeypatch.setattr(builtins,'open',opened)
    monkeypatch.setattr(ctypes,'CDLL',lambda *a,**kw:SimpleNamespace(prctl=lambda operation,*unused:nnp_rc if operation==38 else 1))
    monkeypatch.setattr(os,'getgroups',lambda:[65532])
    monkeypatch.setattr(os,'access',lambda *a:False)


@pytest.mark.parametrize('change',[dict(uid='0'),dict(cap='1'),dict(nnp_rc=-1)])
def test_security_failure_occurs_before_any_stdin_read(monkeypatch,change):
    security_mocks(monkeypatch,**change)
    class ForbiddenInput:
        def read(self,*args):raise AssertionError('payload read before sandbox verification')
    monkeypatch.setattr(sys,'stdin',ForbiddenInput())
    with pytest.raises(ValueError):exec(hrs.mode_report_wrapper(),{})


def execute_wrapper(monkeypatch, body):
    security_mocks(monkeypatch)
    monkeypatch.setattr(sys,'stdin',io.StringIO(json.dumps(body)))
    monkeypatch.setattr(os,'environ',dict(SERVICE_ONLY='must disappear'))
    monkeypatch.setattr(sys,'path',sys.path.copy())
    monkeypatch.setattr(sys,'meta_path',sys.meta_path.copy())
    for name in ('__main__','strategies.hrs.mode_report','strategies.hrs.acceptance_report','strategies.hrs.research_liquidity','strategies.hrs.research_export'):
        monkeypatch.delitem(sys.modules,name,raising=False)
    result=io.StringIO()
    with redirect_stdout(result):exec(hrs.mode_report_wrapper(),{})
    return result.getvalue()


def test_all_four_sealed_sources_are_checked_and_imported_lazily(monkeypatch):
    import hashlib
    code='''from strategies.hrs.acceptance_report import Record
import json,os
print(json.dumps(dict(value=Record(7).value,service_env_leaked='SERVICE_ONLY' in os.environ)))
'''
    sources={'mode_report.py':code,'acceptance_report.py':'from dataclasses import dataclass\n@dataclass\nclass Record:\n value:int\n',
             'research_liquidity.py':'raise RuntimeError("unused source must stay lazy")',
             'research_export.py':'raise RuntimeError("unused source must stay lazy")'}
    monkeypatch.setattr(hrs,'REPORT_PACKET_HASHES',{name:hashlib.sha256(source.encode()).hexdigest()for name,source in sources.items()})
    import strategies.hrs as package
    for name in ('mode_report','acceptance_report','research_liquidity','research_export'):
        monkeypatch.setattr(package,name,getattr(package,name,None),raising=False)
    body=dict(sources=sources,image_env={},database_url='test',account='default',start='start',end=None)
    result=json.loads(execute_wrapper(monkeypatch,body))
    assert result==dict(value=7,service_env_leaked=False)
    body['sources']['research_export.py']+='\n'
    with pytest.raises(ValueError):execute_wrapper(monkeypatch,body)
