"""只有精确已验收发布身份和两个真实 run 对得上时才能标为计划切换。"""
from datetime import datetime,timedelta,timezone
import copy,json
import pytest
from ai_tuner.monitor import xau_runtime as module
NOW=datetime(2026,12,6,tzinfo=timezone.utc)
NAME='trading_system-mtcps-xau-calibrated-shadow'


def fixture(tmp_path,monkeypatch):
 old=dict(id='a'*64,image='sha256:'+'b'*64,git_sha='c'*40,started_at=(NOW-timedelta(days=1)).isoformat())
 new=dict(id='d'*64,image='sha256:'+'e'*64,git_sha='f'*40,started_at=(NOW-timedelta(hours=1)).isoformat(),status='running',health='healthy',restart_count=0)
 evidence=dict(sampled_at=NOW.isoformat(),containers={NAME:new,'trading_system-mtcps-xau-shadow':dict(new)},journal_usage='1G',deployments={NAME:dict(source='f'*40,old=old,new={k:new[k]for k in old})})
 path=tmp_path/'xau_runtime.json';monkeypatch.setenv('XAU_RUNTIME_EVIDENCE_FILE',str(path))
 path.write_text(json.dumps(evidence));path.with_name('xau_runtime_previous.json').write_text(json.dumps(dict(containers={NAME:old})))
 runs=[dict(run_id='old',instance_id='mtcps_xau_calibrated_shadow',status='closed',started_at=datetime.fromisoformat(old['started_at'])+timedelta(seconds=1),ended_at=datetime.fromisoformat(new['started_at'])+timedelta(seconds=2),git_sha=old['git_sha']),dict(run_id='new',instance_id='mtcps_xau_calibrated_shadow',status='active',started_at=datetime.fromisoformat(new['started_at'])+timedelta(seconds=1),ended_at=None,git_sha=new['git_sha'])]
 return path,evidence,runs


def test_exact_verified_deployment_is_information_and_preserves_run_rows(tmp_path,monkeypatch):
 path,evidence,runs=fixture(tmp_path,monkeypatch);original=copy.deepcopy(runs)
 assert module.approved_run_switches(NOW,runs,[dict(profile_id='xau_calibrated',run_ids=['old','new'])])
 assert not any('容器身份变化'in x for x in module.runtime_issues(NOW))
 assert runs==original

@pytest.mark.parametrize('problem',['no_receipt','wrong_current_id','old_run_sha','third_run','old_run_still_active','stale_capture'])
def test_missing_or_mismatched_proof_does_not_silence_switch(tmp_path,monkeypatch,problem):
 path,evidence,runs=fixture(tmp_path,monkeypatch);switches=[dict(profile_id='xau_calibrated',run_ids=['old','new'])]
 if problem=='no_receipt':evidence['deployments']={}
 elif problem=='wrong_current_id':evidence['containers'][NAME]['id']='0'*64
 elif problem=='old_run_sha':runs[0]['git_sha']='0'*40
 elif problem=='third_run':switches[0]['run_ids'].append('unknown')
 elif problem=='old_run_still_active':runs[0]['status']='active'
 else:evidence['sampled_at']=(NOW-timedelta(hours=26)).isoformat()
 path.write_text(json.dumps(evidence))
 assert not module.approved_run_switches(NOW,runs,switches)


def test_docker_nanosecond_z_timestamp_is_supported(tmp_path,monkeypatch):
 path,evidence,runs=fixture(tmp_path,monkeypatch)
 for runtime in (evidence['deployments'][NAME]['old'],evidence['deployments'][NAME]['new'],evidence['containers'][NAME]):
  runtime['started_at']=runtime['started_at'].replace('+00:00','.123456789Z')
 for run in runs:run['started_at']+=timedelta(microseconds=123456)
 path.write_text(json.dumps(evidence))
 assert module.approved_run_switches(NOW,runs,[dict(profile_id='xau_calibrated',run_ids=['old','new'])])


def test_multiple_completed_releases_need_contiguous_exact_chain(tmp_path,monkeypatch):
 path,evidence,runs=fixture(tmp_path,monkeypatch);proof=evidence['deployments'][NAME]
 oldest=dict(id='1'*64,image='sha256:'+'2'*64,git_sha='3'*40,started_at=(NOW-timedelta(days=2)).isoformat())
 proof['ancestors']=[dict(source=proof['old']['git_sha'],old=oldest,new=dict(proof['old']))]
 runs.insert(0,dict(run_id='oldest',instance_id='mtcps_xau_calibrated_shadow',status='closed',started_at=datetime.fromisoformat(oldest['started_at'])+timedelta(seconds=1),ended_at=runs[0]['started_at']+timedelta(microseconds=1),git_sha=oldest['git_sha']))
 path.write_text(json.dumps(evidence));switches=[dict(profile_id='xau_calibrated',run_ids=['oldest','old','new'])]
 assert module.approved_run_switches(NOW,runs,switches)
 proof['ancestors'][0]['new']['id']='9'*64;path.write_text(json.dumps(evidence))
 assert not module.approved_run_switches(NOW,runs,switches)


# ============================================================
# CI 同名重建 deployment_proof 分支测试
# ============================================================

import subprocess
from pathlib import Path


def test_ci_deployment_proof_passes_when_before_snapshot_matches(tmp_path, monkeypatch):
    """CI 分支正常通过：before 快照字段一致 + 新容器 healthy + 旧容器已移除。"""
    import scripts.capture_xau_runtime as capxr

    sha = 'a' * 40
    name = NAME  # trading_system-mtcps-xau-calibrated-shadow
    old_id = 'b' * 64
    new_id = 'c' * 64
    old_image = 'sha256:' + 'd' * 64
    new_image = 'sha256:' + 'e' * 64
    old_started = '2026-12-08T00:00:00Z'
    new_started = '2026-12-09T12:00:00Z'
    current = {'id': new_id, 'image': new_image, 'started_at': new_started, 'git_sha': sha}

    releases = tmp_path / 'releases' / sha
    releases.mkdir(parents=True)
    activation = {
        'status': 'complete', 'source': sha,
        'targets': [{
            'name': name.removeprefix('trading_system-'),
            'old_id': old_id, 'old_image': old_image, 'old_started_at': old_started,
            'new_id': new_id, 'image': new_image, 'started': new_started,
            'phase': 'healthy', 'deployed_by': 'ci', 'deploy_id': 'ABCDEF01',
        }],
    }
    (releases / 'activation.json').write_text(json.dumps(activation))
    (releases / f'{name.removeprefix("trading_system-")}-before.json').write_text(json.dumps({
        'id': old_id, 'image': old_image, 'started_at': old_started, 'git_sha': sha,
    }))

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'inspect', new_id]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([{
                'Id': new_id, 'Image': new_image,
                'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': new_started},
            }]))
        elif args[:3] == ['docker', 'inspect', old_id]:
            raise subprocess.CalledProcessError(1, 'docker inspect', stderr='no such object')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(capxr.subprocess, 'run', fake_run)
    result = capxr.deployment_proof(name, current, releases=tmp_path / 'releases')
    assert result is not None
    assert result['source'] == sha
    assert result['new']['id'] == new_id
    assert result['old']['id'] == old_id
    assert result.get('deploy_id') == 'ABCDEF01'


def test_ci_deployment_proof_passes_when_old_container_is_stopped(tmp_path, monkeypatch):
    """旧容器仍存在但 exited+RestartPolicy=no → CI 分支接受。"""
    import scripts.capture_xau_runtime as capxr

    sha = 'a' * 40
    name = NAME
    old_id = 'b' * 64
    new_id = 'c' * 64
    old_image = 'sha256:' + 'd' * 64
    new_image = 'sha256:' + 'e' * 64
    old_started = '2026-12-08T00:00:00Z'
    new_started = '2026-12-09T12:00:00Z'
    current = {'id': new_id, 'image': new_image, 'started_at': new_started, 'git_sha': sha}

    releases = tmp_path / 'releases' / sha
    releases.mkdir(parents=True)
    activation = {
        'status': 'complete', 'source': sha,
        'targets': [{
            'name': name.removeprefix('trading_system-'),
            'old_id': old_id, 'old_image': old_image, 'old_started_at': old_started,
            'new_id': new_id, 'image': new_image, 'started': new_started,
            'phase': 'healthy', 'deployed_by': 'ci', 'deploy_id': 'ABCDEF01',
        }],
    }
    (releases / 'activation.json').write_text(json.dumps(activation))
    (releases / f'{name.removeprefix("trading_system-")}-before.json').write_text(json.dumps({
        'id': old_id, 'image': old_image, 'started_at': old_started, 'git_sha': sha,
    }))

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'inspect', new_id]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([{
                'Id': new_id, 'Image': new_image,
                'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': new_started},
            }]))
        elif args[:3] == ['docker', 'inspect', old_id]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([{
                'Id': old_id,
                'HostConfig': {'RestartPolicy': {'Name': 'no'}},
                'State': {'Running': False, 'Status': 'exited', 'StartedAt': old_started},
            }]))
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(capxr.subprocess, 'run', fake_run)
    result = capxr.deployment_proof(name, current, releases=tmp_path / 'releases')
    assert result is not None
    assert result['old']['id'] == old_id


def test_ci_deployment_proof_rejects_when_old_container_still_running(tmp_path, monkeypatch):
    """旧容器仍 running → CI 分支拒绝。"""
    import scripts.capture_xau_runtime as capxr

    sha = 'a' * 40
    name = NAME
    old_id = 'b' * 64
    new_id = 'c' * 64
    old_image = 'sha256:' + 'd' * 64
    new_image = 'sha256:' + 'e' * 64
    old_started = '2026-12-08T00:00:00Z'
    new_started = '2026-12-09T12:00:00Z'
    current = {'id': new_id, 'image': new_image, 'started_at': new_started, 'git_sha': sha}

    releases = tmp_path / 'releases' / sha
    releases.mkdir(parents=True)
    activation = {
        'status': 'complete', 'source': sha,
        'targets': [{
            'name': name.removeprefix('trading_system-'),
            'old_id': old_id, 'old_image': old_image, 'old_started_at': old_started,
            'new_id': new_id, 'image': new_image, 'started': new_started,
            'phase': 'healthy', 'deployed_by': 'ci', 'deploy_id': 'ABCDEF01',
        }],
    }
    (releases / 'activation.json').write_text(json.dumps(activation))
    (releases / f'{name.removeprefix("trading_system-")}-before.json').write_text(json.dumps({
        'id': old_id, 'image': old_image, 'started_at': old_started, 'git_sha': sha,
    }))

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'inspect', new_id]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([{
                'Id': new_id, 'Image': new_image,
                'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': new_started},
            }]))
        elif args[:3] == ['docker', 'inspect', old_id]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([{
                'Id': old_id,
                'HostConfig': {'RestartPolicy': {'Name': 'always'}},
                'State': {'Running': True, 'Status': 'running', 'StartedAt': old_started},
            }]))
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(capxr.subprocess, 'run', fake_run)
    result = capxr.deployment_proof(name, current, releases=tmp_path / 'releases')
    assert result is None


def test_ci_deployment_proof_rejects_missing_before_snapshot(tmp_path, monkeypatch):
    """before 快照缺失 → CI 分支拒绝。"""
    import scripts.capture_xau_runtime as capxr

    sha = 'a' * 40
    name = NAME
    old_id = 'b' * 64
    new_id = 'c' * 64
    old_image = 'sha256:' + 'd' * 64
    new_image = 'sha256:' + 'e' * 64
    old_started = '2026-12-08T00:00:00Z'
    new_started = '2026-12-09T12:00:00Z'
    current = {'id': new_id, 'image': new_image, 'started_at': new_started, 'git_sha': sha}

    releases = tmp_path / 'releases' / sha
    releases.mkdir(parents=True)
    activation = {
        'status': 'complete', 'source': sha,
        'targets': [{
            'name': name.removeprefix('trading_system-'),
            'old_id': old_id, 'old_image': old_image, 'old_started_at': old_started,
            'new_id': new_id, 'image': new_image, 'started': new_started,
            'phase': 'healthy', 'deployed_by': 'ci', 'deploy_id': 'ABCDEF01',
        }],
    }
    (releases / 'activation.json').write_text(json.dumps(activation))

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'inspect', new_id]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([{
                'Id': new_id, 'Image': new_image,
                'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': new_started},
            }]))
        elif args[:3] == ['docker', 'inspect', old_id]:
            raise subprocess.CalledProcessError(1, 'docker inspect', stderr='no such object')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(capxr.subprocess, 'run', fake_run)
    result = capxr.deployment_proof(name, current, releases=tmp_path / 'releases')
    assert result is None


def test_ci_deployment_proof_rejects_snapshot_symlink(tmp_path, monkeypatch):
    """before 快照是 symlink → CI 分支拒绝。"""
    import scripts.capture_xau_runtime as capxr

    sha = 'a' * 40
    name = NAME
    old_id = 'b' * 64
    new_id = 'c' * 64
    old_image = 'sha256:' + 'd' * 64
    new_image = 'sha256:' + 'e' * 64
    old_started = '2026-12-08T00:00:00Z'
    new_started = '2026-12-09T12:00:00Z'
    current = {'id': new_id, 'image': new_image, 'started_at': new_started, 'git_sha': sha}

    releases = tmp_path / 'releases' / sha
    releases.mkdir(parents=True)
    activation = {
        'status': 'complete', 'source': sha,
        'targets': [{
            'name': name.removeprefix('trading_system-'),
            'old_id': old_id, 'old_image': old_image, 'old_started_at': old_started,
            'new_id': new_id, 'image': new_image, 'started': new_started,
            'phase': 'healthy', 'deployed_by': 'ci', 'deploy_id': 'ABCDEF01',
        }],
    }
    (releases / 'activation.json').write_text(json.dumps(activation))
    (releases / f'{name.removeprefix("trading_system-")}-before.json').symlink_to('/etc/passwd')

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'inspect', new_id]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([{
                'Id': new_id, 'Image': new_image,
                'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': new_started},
            }]))
        elif args[:3] == ['docker', 'inspect', old_id]:
            raise subprocess.CalledProcessError(1, 'docker inspect', stderr='no such object')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(capxr.subprocess, 'run', fake_run)
    result = capxr.deployment_proof(name, current, releases=tmp_path / 'releases')
    assert result is None


def test_ci_deployment_proof_rejects_snapshot_field_mismatch(tmp_path, monkeypatch):
    """before 快照字段与 activation target 中 old_* 不一致 → CI 分支拒绝。"""
    import scripts.capture_xau_runtime as capxr

    sha = 'a' * 40
    name = NAME
    old_id = 'b' * 64
    new_id = 'c' * 64
    old_image = 'sha256:' + 'd' * 64
    new_image = 'sha256:' + 'e' * 64
    old_started = '2026-12-08T00:00:00Z'
    new_started = '2026-12-09T12:00:00Z'
    current = {'id': new_id, 'image': new_image, 'started_at': new_started, 'git_sha': sha}

    releases = tmp_path / 'releases' / sha
    releases.mkdir(parents=True)
    activation = {
        'status': 'complete', 'source': sha,
        'targets': [{
            'name': name.removeprefix('trading_system-'),
            'old_id': old_id, 'old_image': old_image, 'old_started_at': old_started,
            'new_id': new_id, 'image': new_image, 'started': new_started,
            'phase': 'healthy', 'deployed_by': 'ci', 'deploy_id': 'ABCDEF01',
        }],
    }
    (releases / 'activation.json').write_text(json.dumps(activation))
    # started_at 不匹配
    (releases / f'{name.removeprefix("trading_system-")}-before.json').write_text(json.dumps({
        'id': old_id, 'image': old_image, 'started_at': '2025-01-01T00:00:00Z', 'git_sha': sha,
    }))

    def fake_run(args, **kwargs):
        if args[:3] == ['docker', 'inspect', new_id]:
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps([{
                'Id': new_id, 'Image': new_image,
                'State': {'Status': 'running', 'Health': {'Status': 'healthy'}, 'StartedAt': new_started},
            }]))
        elif args[:3] == ['docker', 'inspect', old_id]:
            raise subprocess.CalledProcessError(1, 'docker inspect', stderr='no such object')
        raise AssertionError(f'unexpected: {args}')

    monkeypatch.setattr(capxr.subprocess, 'run', fake_run)
    result = capxr.deployment_proof(name, current, releases=tmp_path / 'releases')
    assert result is None
