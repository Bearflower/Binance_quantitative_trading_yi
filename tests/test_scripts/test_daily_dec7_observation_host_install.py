"""原子宿主诊断安装必须保留已上线 contract 并拒绝漂移。"""
import hashlib
import importlib.util
import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ('scripts/hrs_entry_protocol_host.py',)


def load():
    path = ROOT/'deployment/daily-dec7-observation-fix/install_host.py'
    assert path.exists(), 'immutable host diagnostic installer is missing'
    spec = importlib.util.spec_from_file_location('followup_host_installer', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def fixture(tmp_path):
    module = load()
    old = tmp_path/'old-bundle'; bundle = tmp_path/'release'; state = tmp_path/'state'
    old.mkdir(); bundle.mkdir(); state.mkdir()
    for path in SCRIPTS:
        for folder, content in ((old, 'OLD = True\n'), (bundle, 'NEW = True\n')):
            target = folder/path; target.parent.mkdir(exist_ok=True); target.write_text(content); target.chmod(0o644)
    contract = old/'strategies/hrs/entry_protocol_contract.py'
    contract.parent.mkdir(parents=True); contract.write_text('PRODUCTION_EXCLUSIVE = True\n')
    contract.chmod(0o640)
    (old/'documentation-link').symlink_to('../external-reference')
    (old/'internal-link').symlink_to('strategies/hrs/entry_protocol_contract.py')
    current = tmp_path/'current'; current.symlink_to(old)
    plan = dict(current=str(current), expected_target=str(old), destination_parent=str(tmp_path),
                tree_sha256=module.tree_digest(module.snapshot(old)),
                files={p:hashlib.sha256((old/p).read_bytes()).hexdigest() for p in SCRIPTS})
    ops = tmp_path/'root/ai_tuner/ops/hrs_observation.py'
    ops.parent.mkdir(parents=True); ops.write_text('OLD_OPS = True\n'); ops.chmod(0o640)
    new_ops = bundle/'ai_tuner/ops/hrs_observation.py'
    new_ops.parent.mkdir(parents=True); new_ops.write_text('NEW_OPS = True\n')
    plan['observation'] = dict(path=str(ops), sha256=hashlib.sha256(ops.read_bytes()).hexdigest(), mode=0o640, uid=os.getuid(), gid=ops.stat().st_gid)
    return module, old, bundle, state, current, plan


def test_stage_preserves_every_other_byte_mode_and_symlink_then_switches(tmp_path):
    module, old, bundle, state, current, plan = fixture(tmp_path)
    before = module.snapshot(old)
    receipt = module.stage(bundle, plan, 'a'*40, state)
    assert os.readlink(current) == str(old)
    candidate = Path(receipt['new_target'])
    for path, row in before.items():
        if path not in SCRIPTS:
            assert module.snapshot(candidate)[path] == row
    assert (candidate/'documentation-link').resolve() == (old/'documentation-link').resolve()
    assert (candidate/'internal-link').resolve() == candidate/'strategies/hrs/entry_protocol_contract.py'
    assert all((candidate/p).read_bytes() == (bundle/p).read_bytes() for p in SCRIPTS)
    module.activate(receipt)
    assert Path(plan['observation']['path']).read_text() == 'NEW_OPS = True\n'
    assert Path(plan['observation']['path']).stat().st_mode & 0o777 == 0o640
    assert os.readlink(current) == str(candidate)
    assert module.snapshot(old) == before
    module.rollback(receipt)
    assert os.readlink(current) == str(old)
    assert Path(plan['observation']['path']).read_text() == 'OLD_OPS = True\n'


@pytest.mark.parametrize('change', ['script', 'contract', 'mode', 'link'])
def test_stage_rejects_any_source_drift_without_switch(tmp_path, change):
    module, old, bundle, state, current, plan = fixture(tmp_path)
    if change == 'script': (old/SCRIPTS[0]).write_text('DRIFT = True\n')
    elif change == 'contract': (old/'strategies/hrs/entry_protocol_contract.py').write_text('DRIFT = True\n')
    elif change == 'mode': (old/SCRIPTS[0]).chmod(0o600)
    else: current.unlink(); current.symlink_to(bundle)
    target = os.readlink(current)
    with pytest.raises(RuntimeError): module.stage(bundle, plan, 'a'*40, state)
    assert os.readlink(current) == target


def test_activate_rechecks_source_candidate_and_current_before_atomic_switch(tmp_path):
    module, old, bundle, state, current, plan = fixture(tmp_path)
    receipt = module.stage(bundle, plan, 'a'*40, state)
    (Path(receipt['new_target'])/SCRIPTS[0]).write_text('DRIFT = True\n')
    with pytest.raises(RuntimeError): module.activate(receipt)
    assert os.readlink(current) == str(old)


def test_rollback_cas_never_overwrites_another_release_or_drifted_old_tree(tmp_path):
    module, old, bundle, state, current, plan = fixture(tmp_path)
    receipt = module.stage(bundle, plan, 'a'*40, state)
    module.activate(receipt)
    current.unlink(); current.symlink_to(bundle)
    with pytest.raises(RuntimeError): module.rollback(receipt)
    assert os.readlink(current) == str(bundle)
    current.unlink(); current.symlink_to(receipt['new_target'])
    (old/SCRIPTS[0]).write_text('DRIFT = True\n')
    with pytest.raises(RuntimeError): module.rollback(receipt)
    assert os.readlink(current) == receipt['new_target']


def test_syntax_failure_cannot_change_current_or_leave_reusable_candidate(tmp_path):
    module, old, bundle, state, current, plan = fixture(tmp_path)
    (bundle/SCRIPTS[0]).write_text('invalid syntax !\n')
    with pytest.raises(SyntaxError): module.stage(bundle, plan, 'a'*40, state)
    assert os.readlink(current) == str(old)
    assert not (Path(plan['destination_parent'])/('diagnostics-'+'a'*40)).exists()


def test_two_path_activation_failure_restores_first_path(tmp_path, monkeypatch):
    module, old, bundle, state, current, plan = fixture(tmp_path)
    receipt = module.stage(bundle, plan, 'a'*40, state)
    original = module.swap
    def fail_switch(*args):
        raise OSError('injected atomic symlink failure')
    monkeypatch.setattr(module, 'swap', fail_switch)
    with pytest.raises(OSError): module.activate(receipt)
    assert Path(plan['observation']['path']).read_text() == 'OLD_OPS = True\n'
    assert os.readlink(current) == str(old)


def test_ops_cas_drift_before_activation_or_rollback_never_overwritten(tmp_path):
    module, old, bundle, state, current, plan = fixture(tmp_path)
    receipt = module.stage(bundle, plan, 'a'*40, state)
    ops = Path(plan['observation']['path']); ops.write_text('OTHER_RELEASE = True\n')
    with pytest.raises(RuntimeError): module.activate(receipt)
    assert os.readlink(current) == str(old) and ops.read_text() == 'OTHER_RELEASE = True\n'
    ops.write_text('OLD_OPS = True\n')
    module.activate(receipt)
    ops.write_text('OTHER_RELEASE = True\n')
    with pytest.raises(RuntimeError): module.rollback(receipt)
    assert ops.read_text() == 'OTHER_RELEASE = True\n'


def test_legacy_helper_and_sidecar_are_third_owned_cas_target(tmp_path):
    module,old,bundle,state,current,plan=fixture(tmp_path)
    helper=tmp_path/'legacy/activate.py';helper.parent.mkdir();helper.write_text('ORIGINAL_HELPER = True\n');helper.chmod(0o644)
    digest=hashlib.sha256(helper.read_bytes()).hexdigest();sidecar=helper.with_name('activate.legacy-'+digest+'.py')
    template=bundle/'deployment/daily-dec7-observation-fix/legacy_report_entry.py';template.parent.mkdir(parents=True);template.write_text('SHIM = True\n')
    plan['legacy_report']=dict(path=str(helper),sha256=digest,sidecar=str(sidecar),mode=0o644,uid=os.getuid(),gid=helper.stat().st_gid)
    receipt=module.stage(bundle,plan,'a'*40,state)
    module.activate(receipt)
    assert helper.read_text()=='SHIM = True\n' and sidecar.read_text()=='ORIGINAL_HELPER = True\n'
    assert receipt['legacy_report']['sidecar_created'] is True
    module.rollback(receipt)
    assert helper.read_text()=='ORIGINAL_HELPER = True\n' and not sidecar.exists()


def test_preexisting_matching_sidecar_is_reused_and_never_removed(tmp_path):
    module,old,bundle,state,current,plan=fixture(tmp_path)
    helper=tmp_path/'legacy/activate.py';helper.parent.mkdir();helper.write_text('ORIGINAL_HELPER = True\n');helper.chmod(0o644)
    digest=hashlib.sha256(helper.read_bytes()).hexdigest();sidecar=helper.with_name('activate.legacy-'+digest+'.py');sidecar.write_bytes(helper.read_bytes())
    template=bundle/'deployment/daily-dec7-observation-fix/legacy_report_entry.py';template.parent.mkdir(parents=True);template.write_text('SHIM = True\n')
    plan['legacy_report']=dict(path=str(helper),sha256=digest,sidecar=str(sidecar),mode=0o644,uid=os.getuid(),gid=helper.stat().st_gid)
    receipt=module.stage(bundle,plan,'a'*40,state);module.activate(receipt);module.rollback(receipt)
    assert sidecar.exists() and receipt['legacy_report']['sidecar_created'] is False


def test_matching_readonly_sidecar_does_not_need_same_mode_as_original_helper(tmp_path):
    module,old,bundle,state,current,plan=fixture(tmp_path)
    helper=tmp_path/'legacy/activate.py';helper.parent.mkdir();helper.write_text('ORIGINAL_HELPER = True\n');helper.chmod(0o644)
    digest=hashlib.sha256(helper.read_bytes()).hexdigest();sidecar=helper.with_name('activate.legacy-'+digest+'.py');sidecar.write_bytes(helper.read_bytes());sidecar.chmod(0o600)
    template=bundle/'deployment/daily-dec7-observation-fix/legacy_report_entry.py';template.parent.mkdir(parents=True);template.write_text('SHIM = True\n')
    plan['legacy_report']=dict(path=str(helper),sha256=digest,sidecar=str(sidecar),mode=0o644,uid=os.getuid(),gid=helper.stat().st_gid)
    receipt=module.stage(bundle,plan,'a'*40,state);module.activate(receipt);module.rollback(receipt)
    assert sidecar.exists() and (sidecar.stat().st_mode & 0o777)==0o600


def test_failed_activation_then_outer_driver_rollback_is_idempotent_with_owned_sidecar(tmp_path,monkeypatch):
    module,old,bundle,state,current,plan=fixture(tmp_path)
    helper=tmp_path/'legacy/activate.py';helper.parent.mkdir();helper.write_text('ORIGINAL_HELPER = True\n');helper.chmod(0o644)
    digest=hashlib.sha256(helper.read_bytes()).hexdigest();sidecar=helper.with_name('activate.legacy-'+digest+'.py')
    template=bundle/'deployment/daily-dec7-observation-fix/legacy_report_entry.py';template.parent.mkdir(parents=True);template.write_text('SHIM = True\n')
    plan['legacy_report']=dict(path=str(helper),sha256=digest,sidecar=str(sidecar),mode=0o644,uid=os.getuid(),gid=helper.stat().st_gid)
    receipt=module.stage(bundle,plan,'a'*40,state)
    monkeypatch.setattr(module,'swap',lambda *a:(_ for _ in ()).throw(OSError('switch failed')))
    with pytest.raises(OSError):module.activate(receipt)
    module.rollback(receipt)
    assert helper.read_text()=='ORIGINAL_HELPER = True\n' and not sidecar.exists() and os.readlink(current)==str(old)
