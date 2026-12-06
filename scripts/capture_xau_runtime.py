#!/usr/bin/env python3
"""Run on the Docker host before the daily patrol. Writes only evidence JSON."""
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path


def inspect_container(identity):
    return json.loads(subprocess.run(['docker','inspect',identity],check=True,
        capture_output=True,text=True,timeout=15).stdout)[0]


def deployment_proof(name, current, releases=Path('/root/trading_system/.releases/server-inspection'),
                     registry=Path('/root/trading_system/.ops/container_retirements.json')):
    """只导出精确已完成发布与已停止前任的脱敏身份，不把标签当作审批。"""
    try:
        source = current['git_sha']
        if not isinstance(source,str) or not re.fullmatch('[a-f0-9]{40}',source):
            return None
        path = releases/source/'activation.json'
        if path.is_symlink() or not path.is_file():
            return None
        receipt = json.loads(path.read_text())
        if receipt['status'] != 'complete' or receipt['source'] != source:
            return None
        targets = [r for r in receipt['targets'] if 'trading_system-'+r['name']==name]
        if len(targets) != 1:
            return None
        target = targets[0]
        if (target['new_id'] != current['id'] or target['image'] != current['image']
                or target['started'] != current['started_at'] or target['phase'] != 'healthy'
                or not re.fullmatch('[a-f0-9]{64}',target['old_id'])):
            return None
        try:
            old = inspect_container(target['old_id'])
            if (old['Id'] != target['old_id'] or old['State']['Running']
                    or old['State']['Status'] != 'exited' or old['HostConfig']['RestartPolicy']['Name'] != 'no'):
                return None
        except subprocess.CalledProcessError as exc:
            # 已由独立留存流程移除的前任，必须同时具有发布前快照与精确退役登记。
            if 'no such object' not in (exc.stderr or '').lower():
                return None
            old_path = path.parent/(target['name']+'-before.json')
            if old_path.is_symlink():
                return None
            old = json.loads(old_path.read_text())
            retired = [r for r in json.loads(registry.read_text())['entries']
                       if r['id'] == target['old_id']]
            if (old['Id'] != target['old_id'] or len(retired) != 1
                    or retired[0]['lifecycle'] != 'retired' or retired[0]['successor'] != name
                    or retired[0]['image'] != old['Image'] or retired[0]['evidence'] != str(path)
                    or not retired[0].get('finished_at')):
                return None
        before = dict(id=old['Id'],image=old['Image'],started_at=old['State']['StartedAt'],
                      git_sha=old['Config']['Labels']['org.opencontainers.image.revision'])
        return dict(source=source,old=before,new={k:current[k] for k in before})
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError):
        return None


def capture(output):
    names = ["trading_system-mtcps-xau-shadow", "trading_system-mtcps-xau-calibrated-shadow"]
    raw = subprocess.run(["docker", "inspect", *names], check=True, capture_output=True, text=True)
    containers = {}
    for item in json.loads(raw.stdout):
        state = item["State"]
        environment = dict(value.split("=", 1) for value in item["Config"].get("Env", []) if "=" in value)
        version_result = subprocess.run(
            ["docker", "exec", item["Name"].lstrip("/"), "cat", "/app/VERSION"],
            check=False, capture_output=True, text=True, timeout=15,
        )
        version = dict(line.split("=", 1) for line in version_result.stdout.splitlines() if "=" in line)
        containers[item["Name"].lstrip("/")] = dict(
            id=item["Id"], started_at=state["StartedAt"], image=item["Image"],
            git_sha=version.get("GIT_SHA") or environment.get("GIT_SHA") or (item["Config"].get("Labels") or {}).get("org.opencontainers.image.revision"),
            status=state["Status"], health=state.get("Health", {}).get("Status"),
            restart_count=item["RestartCount"],
        )
    journal = subprocess.run(["journalctl", "--disk-usage"], check=True, capture_output=True, text=True)
    evidence = dict(sampled_at=datetime.now(timezone.utc).isoformat(),
                    containers=containers, journal_usage=journal.stdout.strip(),
                    deployments={name:proof for name,current in containers.items()
                                 if (proof:=deployment_proof(name,current)) is not None})
    for name, proof in evidence['deployments'].items():
        # 仅回溯最近一天仍可能贡献事件的相邻发布，最多八次，任何缺证即停止。
        ancestors=[]
        cursor=proof['old']
        for _ in range(7):
            normalized=re.sub(r'(\.\d{6})\d+(?=[+-]\d\d:\d\d$)',r'\1',cursor['started_at'].replace('Z','+00:00'))
            if datetime.fromisoformat(evidence['sampled_at'])-datetime.fromisoformat(normalized) > timedelta(days=1):
                break
            parent=deployment_proof(name,cursor)
            if parent is None:
                break
            ancestors.append(parent);cursor=parent['old']
        proof['ancestors']=ancestors
    output = Path(output)
    temporary = output.with_suffix(".tmp")
    temporary.write_text(json.dumps(evidence))
    os.replace(temporary, output)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    capture(parser.parse_args().output)
