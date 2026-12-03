"""验证 Docker 默认值等价处理，同时保留其他配置漂移阻断。"""
import copy
import importlib.util
from pathlib import Path
import pytest

@pytest.fixture(params=['patrol-errors', 'market-cap-identities', 'ai-tuner-risk-notifications', 'ai-tuner-trial-classic', 'ai-tuner-risk-alerts'])
def module(request):
    path=Path(__file__).resolve().parents[2]/'deployment'/request.param/'activate.py'
    spec=importlib.util.spec_from_file_location('release_activate',path)
    result=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


@pytest.mark.parametrize('value',[False,None])
def test_default_oom_killer_representation_is_equivalent(value,module):
    body={'Image':'sha256:test','HostConfig':{'OomKillDisable':False},
          'NetworkingConfig':{'EndpointsConfig':{}}}
    current={'Config':{'Image':'sha256:test'},'HostConfig':{'OomKillDisable':value},
             'NetworkSettings':{'Networks':{}}}
    before=copy.deepcopy(current)
    module.validate_runtime(current,body)
    assert current==before


@pytest.mark.parametrize('change',['oom_disabled','memory','config'])
def test_runtime_security_and_config_drift_still_blocks(change,module):
    body={'Image':'sha256:test','HostConfig':{'OomKillDisable':False},
          'NetworkingConfig':{'EndpointsConfig':{}}}
    current={'Config':{'Image':'sha256:test'},'HostConfig':{'OomKillDisable':False},
             'NetworkSettings':{'Networks':{}}}
    if change=='oom_disabled':current['HostConfig']['OomKillDisable']=True
    if change=='memory':current['HostConfig']['Memory']=1024
    if change=='config':current['Config']['User']='different'
    with pytest.raises(RuntimeError):
        module.validate_runtime(current,body)
