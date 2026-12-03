import importlib.util
from pathlib import Path
import json
import pytest


def module():
    path=Path(__file__).parents[2]/'deployment/ai-tuner-risk-alerts/activate.py'
    spec=importlib.util.spec_from_file_location('risk_release',path)
    result=importlib.util.module_from_spec(spec);spec.loader.exec_module(result)
    return result


def test_pinned_manifest_is_resolved_to_its_distinct_config_id(monkeypatch):
    m=module();ref='ghcr.io/bearflower/trading-ai-tuner@sha256:manifest'
    monkeypatch.setattr(m,'run',lambda *a,**k:json.dumps([{'Id':'sha256:config','RepoDigests':[ref]}]))
    m.verify_predecessor({'Image':'sha256:config','State':{'Running':True}}, {'base_image':ref})
    for old in [{'Image':'sha256:other','State':{'Running':True}},
                {'Image':'sha256:config','State':{'Running':False}}]:
        with pytest.raises(RuntimeError):m.verify_predecessor(old, {'base_image':ref})
    monkeypatch.setattr(m,'run',lambda *a,**k:json.dumps([{'Id':'sha256:config','RepoDigests':[]}]))
    with pytest.raises(RuntimeError):m.verify_predecessor({'Image':'sha256:config','State':{'Running':True}}, {'base_image':ref})
