"""按已核验的完整容器身份区分在役和退役实例，未知实例仍须巡检。"""

from __future__ import annotations

import argparse
import hashlib
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys


RETIRED_SUCCESSORS = frozenset(('trading_system-hrs', 'trading_system-hrs-acceptance',
                                 'ai-tuner-snapshot'))
# 四策略模式下已批准停用的网格/研究方向容器；缺接替实例不再报错，
# 但必须在巡检报告中逐项显式登记，且不能声称通知/投影/看板功能已被替代。
FOUR_RETIRED_NOTICES = {
    'trading_system-grid': '网格交易已停用，由留守容器 grid-custody-122 / grid-watch-122 接管；交易未恢复',
    'trading_system-grid-executor': '网格执行器已停用，改由留守锁保持；无新轮次执行器',
    'trading_system-grid-realtime': '网格实时服务已停用，由 grid-watch-122 只读留守观察接管',
    'trading_system-grid-notifier': '网格通知服务已随网格停用，无同功能接替，恢复前需重建告警链',
    'trading_system-grid-pg-projector': '网格 PG 投影服务已随网格停用，无同功能接替，仅保留历史只读数据',
    'trading_system-grid-dashboard-exporter': '网格看板导出已随网格停用，无同功能接替，网格看板不再更新',
    'trading_system-mtpcs-direction-shadow': '方向影子研究任务已停用，仅单列研究缺口，不阻断交易入口',
}
FOUR_RETIRED_SUCCESSORS = frozenset(FOUR_RETIRED_NOTICES)
DEFAULT_REGISTRY = Path("/root/trading_system/.ops/container_retirements.json")


def command_sha256(item: dict) -> str:
    """只保存启动命令指纹，不把命令中的潜在凭据写进登记。"""
    config = item.get("Config", {})
    body = {key: config.get(key) for key in ("Entrypoint", "Cmd")}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def _validate_lifecycle(entry: dict) -> None:
    if entry.get("lifecycle") not in ("retired", "standby", "completed_task", "archived_failed_task"):
        raise ValueError("未知容器生命周期类别")
    if (not re.fullmatch(r"sha256:[0-9a-f]{64}", str(entry.get("image", "")))
            or not re.fullmatch(r"[0-9a-f]{64}", str(entry.get("command_sha256", "")))
            or any(not isinstance(entry.get(k), str) or not entry[k]
                   for k in ("evidence", "finished_at"))
            or type(entry.get("exit_code")) is not int
            or (entry["lifecycle"] == "completed_task" and entry["exit_code"] != 0)):
        raise ValueError("生命周期登记缺少已核验证据或完整身份")
    if entry["lifecycle"] in ("completed_task", "archived_failed_task"):
        result = entry.get("result")
        if (not isinstance(result, dict)
                or type(result.get("success")) is not bool
                or type(result.get("error_count")) is not int or result["error_count"] < 0
                or not re.fullmatch(r"[0-9a-f]{64}", str(result.get("logs_sha256", "")))):
            raise ValueError("一次性任务缺少明确结果与日志指纹")
        if entry["lifecycle"] == "completed_task" and (
                not result["success"] or result["error_count"] != 0):
            raise ValueError("失败任务不能登记为成功完成")
        if entry["lifecycle"] == "archived_failed_task":
            if (result["success"] or (result["error_count"] == 0 and entry["exit_code"] == 0)
                    or not isinstance(entry.get("failure_summary"), str) or not entry["failure_summary"]):
                raise ValueError("失败归档必须保留具体失败原因")
            try:
                stamp = datetime.fromisoformat(entry["failure_observed_at"].replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError("失败时间缺少时区")
            except (KeyError, TypeError, AttributeError, ValueError) as exc:
                raise ValueError("失败归档必须保留带时区的发生时间") from exc


def _source_matches(item: dict, entry: dict) -> bool:
    state = item["State"]
    expected = "created" if entry["lifecycle"] == "standby" else "exited"
    return (state["Status"] == expected
            and state.get("ExitCode") == entry["exit_code"]
            and state.get("OOMKilled") is False and not state.get("Error")
            and state.get("FinishedAt") == entry["finished_at"]
            and item.get("Image") == entry["image"]
            and command_sha256(item) == entry["command_sha256"]
            and item["HostConfig"].get("RestartPolicy", {}).get("Name") == "no")


def lifecycle_entry(item: dict, *, successor: str, lifecycle: str,
                    reason: str, evidence: str, result: dict | None = None,
                    failure_summary: str | None = None,
                    failure_observed_at: str | None = None) -> dict:
    """生成显式登记；调用者仍须核验任务结果或发布接替证据。"""
    entry = {"id": item["Id"], "name": item["Name"].lstrip("/"),
             "successor": successor, "reason": reason, "lifecycle": lifecycle,
             "evidence": evidence, "image": item["Image"],
             "command_sha256": command_sha256(item),
             "exit_code": item["State"].get("ExitCode"),
             "finished_at": item["State"].get("FinishedAt")}
    if lifecycle in ("completed_task", "archived_failed_task"):
        entry["result"] = result
    if lifecycle == "archived_failed_task":
        entry.update(failure_summary=failure_summary, failure_observed_at=failure_observed_at)
    _validate_lifecycle(entry)
    if not _source_matches(item, entry):
        raise ValueError("容器未安全停止或任务失败，不能登记排除: " + entry["name"])
    return entry


def historical_failures(registry: dict) -> list[dict]:
    """历史失败单独展示，不把已归档失败写成成功或在役宕机。"""
    return [dict(entry) for entry in registry["entries"]
            if entry.get("lifecycle") == "archived_failed_task"]


def read_registry(path: Path) -> dict:
    if not path.exists():
        return {"version": 1, "entries": []}
    return json.loads(path.read_text())


def partition(containers: list[dict], registry: dict, *,
              require_healthy_successor: bool = True, four: bool = False) -> tuple[list, list, list]:
    """发布核验要求接替实例健康，日常巡检另外核验在役实例的实际状态。"""
    if not isinstance(registry, dict) or registry.get("version") != 1 or not isinstance(registry.get("entries"), list):
        raise ValueError("退役登记格式不合法")
    by_name = {item["Name"].lstrip("/"): item for item in containers}
    by_id = {item["Id"]: item for item in containers}
    retired_ids, registered_ids, registered_names, issues = set(), set(), set(), []
    for entry in registry["entries"]:
        if (not isinstance(entry, dict)
                or any(not isinstance(entry.get(k), str) or not entry[k] for k in ("id", "name", "successor", "reason"))
                or not re.fullmatch(r"[0-9a-f]{64}", entry["id"])
                or entry["name"] == entry["successor"]
                or entry["id"] in registered_ids or entry["name"] in registered_names):
            raise ValueError("退役登记身份不合法或重复")
        registered_ids.add(entry["id"])
        registered_names.add(entry["name"])
        explicit = "lifecycle" in entry
        if explicit:
            _validate_lifecycle(entry)
        item = by_id.get(entry["id"]) or by_name.get(entry["name"])
        # Only a fully removed legacy pair is expected to have no successor.
        # Existing old containers and any resurrected HRS service stay visible.
        if (four is True and item is None and entry["successor"] in RETIRED_SUCCESSORS
                and entry["successor"] not in by_name):
            continue
        successor = by_name.get(entry["successor"])
        retired_without_successor = (
            four is True and successor is None and entry["successor"] in FOUR_RETIRED_SUCCESSORS)
        if entry["successor"] not in by_name and not retired_without_successor:
            issues.append(f"退役登记的接替实例缺失: {entry['successor']}")
        if require_healthy_successor and explicit and successor is not None and (
                successor["State"]["Status"] != "running"
                or successor["State"].get("Health", {}).get("Status") != "healthy"):
            issues.append(f"生命周期登记的接替实例未通过健康检查: {entry['successor']}")
            continue
        if item is None:
            continue  # 已归档删除的旧实例不要求继续存在。
        if (item["Id"] != entry["id"] or item["Name"].lstrip("/") != entry["name"]
                or (not _source_matches(item, entry) if explicit else item["State"]["Status"] != "exited")
                or item["HostConfig"].get("RestartPolicy", {}).get("Name") != "no"
                or (entry["successor"] not in by_name and not retired_without_successor)):
            issues.append(f"退役登记状态漂移或接替实例缺失: {entry['name']}")
            continue
        retired_ids.add(item["Id"])
    # 防止登记链把接替实例也排除；出现这种清单直接拒绝。
    if any(e["successor"] in registered_names for e in registry["entries"]):
        raise ValueError("退役接替实例不能同时登记为退役")
    return ([c for c in containers if c["Id"] not in retired_ids],
            [c for c in containers if c["Id"] in retired_ids], list(dict.fromkeys(issues)))


def four_retirement_notices(containers: list[dict]) -> list[str]:
    """四策略模式下逐项列出已批准停用且当前不存在的接替实例。"""
    names = {item["Name"].lstrip("/") for item in containers}
    return [message for name, message in FOUR_RETIRED_NOTICES.items() if name not in names]


def split_inspection_labs(active, pins):
    """Only explicitly attested diagnostics may bypass production health checks."""
    if not isinstance(pins, dict) or len(pins) > 256:
        raise ValueError('invalid experiment manifest')
    names = set()
    for ident, pin in pins.items():
        if (not re.fullmatch('[a-f0-9]{64}', ident) or not isinstance(pin, dict)
                or set(pin) != {'image', 'network', 'name', 'command', 'audit'}
                or not re.fullmatch('sha256:[a-f0-9]{64}', pin['image'])
                or not re.fullmatch('[a-f0-9]{64}', pin['command'])
                or not re.fullmatch('none|container:[a-f0-9]{64}', pin['network'])
                or not re.fullmatch('[a-zA-Z0-9_.-]{1,128}', pin['name'])
                or pin['name'] in names or type(pin['audit']) is not bool):
            raise ValueError('invalid experiment identity')
        names.add(pin['name'])
    normal, labs, issues = [], [], []
    for item in active:
        pin = pins.get(item['Id'])
        name = item['Name'].lstrip('/')
        if not pin and name not in names:
            normal.append(item)
            continue
        state, host = item['State'], item['HostConfig']
        stopped = state['Status'] == 'exited'
        if (pin and name == pin['name'] and item['Image'] == pin['image']
                and command_sha256(item) == pin['command']
                and item['Config'].get('User') == '1000:1000'
                and item.get('Mounts') == [] and item.get('RestartCount') == 0
                and host.get('Privileged') is False and host.get('ReadonlyRootfs') is True
                and host.get('RestartPolicy', {}).get('Name') == 'no'
                and host.get('NetworkMode') == pin['network']
                and host.get('CapDrop') == ['ALL']
                and 'no-new-privileges' in (host.get('SecurityOpt') or [])
                and state.get('OOMKilled') is False and not state.get('Error')
                and (pin['network'] == 'none' or (stopped and state.get('ExitCode') == 0))
                and (stopped or (pin['audit'] and state['Status'] == 'running'))):
            labs.append(item)
        else:
            normal.append(item)
            issues.append(f'实验容器身份或隔离条件变化，保留生产巡检 {name}')
    present = {item['Id'] for item in active}
    for ident, pin in pins.items():
        if pin['audit'] and ident not in present:
            issues.append(f"缺少观察中的实验实例 {pin['name']}")
    return normal, labs, issues


def lab_round_ok(line, now, finished):
    """The empty errors field alone is insufficient. Validate all cumulative lanes."""
    try:
        row = json.loads(line)
        if set(row) != {'i','ts','sec','peak','mem','risk_sec','ordinary','errors','stage','counts'}:
            return False
        index, counters = row['i'], row['counts']
        stamp = datetime.fromisoformat(row['ts'])
        return (stamp.tzinfo is not None and type(index) is int and 0 <= index < 1440
                and row['errors'] == {} and row['stage'] is None
                and type(row['risk_sec']) in (int, float) and 0 <= row['risk_sec'] < 45
                and all(type(counters[k]) is int and counters[k] == index+1
                        for k in ('native','attr','facts'))
                and ((index == 1439 and type(counters.get('activity')) is int
                      and counters['activity'] >= 44
                      and all(type(counters.get(k)) is int and counters[k] == 1
                              for k in ('shadow', 'trial')))
                     if finished else 0 <= now-stamp.timestamp() <= 190))
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError, OSError):
        return False


def inspect_labs(active, path):
    import time
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 256*1024:
        raise ValueError('实验容器凭据不可读')
    pins = json.loads(path.read_text())
    normal, labs, problems = split_inspection_labs(active, pins)
    historical_failures = []
    for item in labs:
        name = item['Name'].lstrip('/')
        state = item['State']
        if not pins[item['Id']]['audit']:
            if state.get('ExitCode') != 0:
                historical_failures.append(name)
            continue
        done = state['Status'] == 'exited'
        try:
            lines = subprocess.check_output(
                ['docker', 'logs', '--tail', '32', item['Id']], text=True,
                stderr=subprocess.STDOUT, timeout=6).splitlines()
            if done:
                marker, elapsed = lines.pop().split()
                if marker != 'complete' or not 86400 <= float(elapsed) < 86520:
                    raise ValueError('实验未完成')
            # During a paced round the diagnostic probe may report estimates
            # after the last completed heartbeat. Never skip a rejected GET.
            if not done:
                while lines and re.fullmatch(
                        r'REJECT [0-9]+(?:[.][0-9]+)? [0-9]+ False True '
                        r'(?:_Boundary 共享额度仍包含上一分钟的边界秒|_Capacity 归因预检可用额度不足)',
                        lines[-1]):
                    lines.pop()
            if state.get('ExitCode') != 0 or not lab_round_ok(lines[-1], time.time(), done):
                raise ValueError('实验记录不完整')
        except (IndexError, OSError, ValueError, subprocess.SubprocessError):
            problems.append(f'独立内测异常或缺少心跳 {name}')
    return normal, len(labs), historical_failures, problems


# Separate from release/rollback assets. A renamed or restarted container
# must never inherit the original experiment's disposition.
GRID_EXPERIMENTS = {
    **{'grid-shadow3-'+job: 0 for job in ('check','preflight','seed')},
    **{'gridlocked157-'+job+'-reserve': 0 for job in ('projector','notifier')},
    **{'grid-observe156-'+job: 137 for job in ('signal','realtime','projector','notifier')},
    **{'grid-observe156b-'+job: 137 for job in ('signal','realtime')},
}


def grid_retirement(item):
    name=item['Name'].lstrip('/')
    if name not in GRID_EXPERIMENTS:
        return None
    state=item['State']
    if (state.get('Status')!='exited' or state.get('Running') is not False
            or state.get('OOMKilled') is not False or state.get('Error')!=''
            or state.get('ExitCode')!=GRID_EXPERIMENTS[name]
            or item['HostConfig']['RestartPolicy']['Name']!='no'):
        return None
    return [item['Id'],item['Image'],command_sha256(item),state['FinishedAt'],state['ExitCode']]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--lab-receipts", type=Path)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--names", action="store_true")
    output.add_argument("--historical-failures", action="store_true")
    output.add_argument("--inspection", action="store_true")
    args = parser.parse_args()
    ids = subprocess.check_output(["docker", "ps", "-aq"], text=True).split()
    containers = json.loads(subprocess.check_output(["docker", "inspect", *ids], text=True)) if ids else []
    registry = read_registry(args.registry)
    mode = os.getenv('TRADING_PORTFOLIO', 'legacy')
    if mode not in ('legacy', 'four-v1'):
        raise ValueError('unknown inspection portfolio')
    active, retired, issues = partition(
        containers, registry, require_healthy_successor=not args.inspection, four=mode == 'four-v1')
    if mode == 'four-v1':
        for container in active:
            name = container['Name'].lstrip('/')
            if name in RETIRED_SUCCESSORS and container['State']['Status'] != 'exited':
                issues.append(f'HRS 退役实例状态异常: {name}')
    if args.inspection:
        if args.lab_receipts:
            try:
                active, count, failed, problems = inspect_labs(active, args.lab_receipts)
                issues.extend(problems)
                print("lab", f"单列 {count} 个实验实例，历史非零退出 {len(failed)} 个", sep="\t")
                if failed:
                    print("lab_warn", "历史实验非零退出 " + ", ".join(failed), sep="\t")
            except (OSError, TypeError, ValueError, KeyError):
                issues.append('实验身份核验失败，保留所有在役检查')
        if mode == 'four-v1':
            live = Path('/opt/grid-live163')
            if live.exists():
                try:
                    old = json.loads((live / 'manifest.json').read_bytes())['old']
                    checked = []
                    pins_path=Path('/root/inspection/grid-retired166.json')
                    pins=json.loads(pins_path.read_bytes()) if pins_path.exists() else {}
                    if not isinstance(pins,dict) or set(pins)-set(GRID_EXPERIMENTS):
                        raise ValueError('invalid inspection pins')
                    for item in active:
                        name = item['Name'].lstrip('/')
                        if name in pins and pins[name] and pins[name]==grid_retirement(item):
                            print('notice', f'历史临时实例 {name} 已退出，退出码 {pins[name][-1]}，未自动重启', sep='\t')
                        elif name in pins:
                            checked.append(item)
                            issues.append('历史临时实例身份或状态变化 '+name)
                        elif (name in old and old[name][:4] == [item['Id'],item['Name'],item['Image'],'no']
                                and item['State']['Status'] == 'exited'
                                and item['HostConfig']['RestartPolicy']['Name'] == 'no'):
                            print('notice', '网格已停止的回退实例 '+name+'，不自动启动', sep='\t')
                        else:
                            checked.append(item)
                    active = checked
                except (OSError, KeyError, TypeError, ValueError):
                    issues.append('网格正式实例清单不可核验')
            for notice in four_retirement_notices(containers):
                if live.exists() and notice in [FOUR_RETIRED_NOTICES['trading_system-grid'+suffix]
                                                for suffix in ('','-executor','-realtime','-pg-projector','-notifier')]:
                    continue
                if live.exists() and notice == FOUR_RETIRED_NOTICES['trading_system-grid-dashboard-exporter']:
                    notice = '旧网格看板导出已停用，不再更新'
                print("notice", " ".join(notice.split()), sep="\t")
        for container in active:
            print("active", container["Name"].lstrip("/"), sep="\t")
        for issue in issues:
            print("issue", " ".join(issue.split()), sep="\t")
        for entry in historical_failures(registry):
            summary = " ".join(entry["failure_summary"].split())
            print("history", entry["name"] + "：" + summary, sep="\t")
        return 0
    if issues:
        print("; ".join(issues), file=sys.stderr)
        return 1
    if args.historical_failures:
        print(json.dumps(historical_failures(registry), ensure_ascii=False))
    elif args.names:
        print("\n".join(c["Name"].lstrip("/") for c in active))
    else:
        print(json.dumps({"active": [c["Name"].lstrip("/") for c in active],
                          "retired": [c["Name"].lstrip("/") for c in retired],
                          "historical_failures": historical_failures(registry)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
