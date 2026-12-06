"""Validate host-generated, credential-free XAU runtime evidence."""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _stamp(value):
    # Python 3.10 不接受 Docker 的 Z/纳秒格式；仅截去超出微秒的精度。
    normalized = re.sub(r'(\.\d{6})\d+(?=[+-]\d\d:\d\d$)', r'\1', value.replace('Z','+00:00'))
    return datetime.fromisoformat(normalized)


def _evidence(now):
    path = Path(os.getenv("XAU_RUNTIME_EVIDENCE_FILE", "/app/logs/xau_runtime.json"))
    evidence = json.loads(path.read_text())
    if not timedelta(0) <= now-datetime.fromisoformat(evidence['sampled_at']) <= timedelta(hours=25):
        raise ValueError('runtime_evidence_stale')
    return path, evidence


def _deployment(evidence, name):
    proof = evidence.get('deployments', {}).get(name)
    current = evidence['containers'][name]
    if not proof or proof['source'] != current['git_sha']:
        return None
    keys = ('id', 'image', 'git_sha', 'started_at')
    if not all(proof['new'][key] == current[key] for key in keys):
        return None
    if current['status'] != 'running' or current['health'] != 'healthy' or current['restart_count']:
        return None
    return proof


def _runtimes(proof):
    """有界、无断链的已完成发布序列；不能凭新回执接受任意旧 run。"""
    runtimes = [proof['old'],proof['new']]
    ancestors = proof.get('ancestors', [])
    if len(ancestors) > 7:
        raise ValueError('too_many_runtime_transitions')
    for parent in ancestors:
        if parent['new'] != runtimes[0] or parent['source'] != parent['new']['git_sha']:
            raise ValueError('broken_runtime_transition_chain')
        runtimes.insert(0,parent['old'])
    if len({r['id'] for r in runtimes}) != len(runtimes):
        raise ValueError('repeated_runtime_identity')
    if any(_stamp(a['started_at']) >= _stamp(b['started_at']) for a,b in zip(runtimes,runtimes[1:])):
        raise ValueError('noncausal_runtime_transition_chain')
    return runtimes


def approved_run_switches(now, runs, switches):
    """只认可宿主机完整发布链对应的真实分段，未知切换继续告警。"""
    try:
        _, evidence = _evidence(now)
        by_id = {r['run_id']: r for r in runs}
        if not switches:
            return False
        for switch in switches:
            instance = ('mtcps_xau_calibrated_shadow' if switch['profile_id'] == 'xau_calibrated'
                        else 'mtcps_xau_shadow' if switch['profile_id'] in ('xau_original','xau_aggressive') else None)
            name = 'trading_system-'+instance.replace('_','-') if instance else ''
            proof = _deployment(evidence, name)
            ids = switch['run_ids']
            if proof is None or len(ids) < 2 or len(set(ids)) != len(ids):
                return False
            runtimes = _runtimes(proof)
            selected = sorted((by_id[r] for r in ids), key=lambda r:r['started_at'])
            matched = []
            for row in selected:
                indices = [i for i,runtime in enumerate(runtimes) if row['instance_id'] == instance
                           and row['git_sha'] == runtime['git_sha']
                           and timedelta(0) <= row['started_at']-_stamp(runtime['started_at']) <= timedelta(seconds=120)]
                if len(indices) != 1:
                    return False
                i=indices[0];matched.append(i)
                if i < len(runtimes)-1:
                    if (row['status'] != 'closed' or row['ended_at'] is None
                            or not timedelta(0) <= row['ended_at']-_stamp(runtimes[i+1]['started_at']) <= timedelta(seconds=120)):
                        return False
                elif row['status'] != 'active':
                    return False
            if len(set(matched)) != len(matched) or matched[-1] != len(runtimes)-1:
                return False
        return True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def runtime_issues(now):
    path = Path(os.getenv("XAU_RUNTIME_EVIDENCE_FILE", "/app/logs/xau_runtime.json"))
    try:
        _, evidence = _evidence(now)
        sampled_at = datetime.fromisoformat(evidence["sampled_at"])
        if not timedelta(0) <= now - sampled_at <= timedelta(hours=25):
            return ["运行身份未核验：宿主机证据已过期或时间异常"]
        issues = []
        previous = path.with_name("xau_runtime_previous.json")
        old = json.loads(previous.read_text()) if previous.exists() else {}
        containers = evidence["containers"]
        for name in ("trading_system-mtcps-xau-shadow", "trading_system-mtcps-xau-calibrated-shadow"):
            current = containers[name]
            if current["status"] != "running" or current["health"] != "healthy":
                issues.append(f"{name} 容器异常")
            if current["restart_count"]:
                issues.append(f"{name} 重启次数 {current['restart_count']}")
            prior = old.get("containers", {}).get(name)
            if prior and any(prior.get(key) != current.get(key) for key in ("id", "started_at", "image", "git_sha")):
                proof = _deployment(evidence, name)
                if not proof or not any(all(prior.get(k) == runtime.get(k) for k in ('id','image','git_sha','started_at'))
                                        for runtime in _runtimes(proof)[:-1]):
                    issues.append(f"{name} 容器身份变化")
        if not evidence.get("journal_usage"):
            issues.append("宿主机日志占用未核验")
        temporary = previous.with_suffix(".tmp")
        temporary.write_text(json.dumps(evidence))
        temporary.replace(previous)
        return issues
    except (OSError, ValueError, KeyError, TypeError):
        return ["运行身份未核验：宿主机容器及日志证据不可用"]
