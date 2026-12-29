"""Read-only host-side container log retention check and Feishu report."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import select
import subprocess
import sys
import urllib.request
from pathlib import Path

try:
    from ai_tuner.ops import digest_outbox, container_inventory
except ImportError:  # 以脚本方式直接运行时，当前目录即 ai_tuner/ops
    import digest_outbox
    import container_inventory


TZ = dt.timezone(dt.timedelta(hours=8))
BASELINE = dt.date(2026, 11, 12)
LATER = {
    "mtcps-xau-calibrated-shadow": dt.date(2026, 11, 13),
    "execution-facts-collector": dt.date(2026, 11, 18),
    "ai-tuner-funding-schedule": dt.date(2026, 11, 18),
}


def run(*args: str) -> str:
    return subprocess.run(args, check=True, text=True, capture_output=True, timeout=60).stdout


def journal_time(field: str, value: str, *, latest: bool) -> dt.datetime | None:
    args = [
        "journalctl", f"{field}={value}", "-q", "--no-pager", "-o", "json",
        "--output-fields=__REALTIME_TIMESTAMP",
    ]
    if latest:
        line = run(*args, "--reverse", "-n", "1").strip()
    else:
        # Read one record without loading the whole history into memory.
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            assert proc.stdout is not None
            try:
                if not select.select([proc.stdout], [], [], 60)[0]:
                    raise subprocess.TimeoutExpired(args, 60)
                line = proc.stdout.readline()
                if not line and (status := proc.wait(timeout=3)):
                    raise subprocess.CalledProcessError(status, args)
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
    if not line:
        return None
    return dt.datetime.fromtimestamp(int(json.loads(line)["__REALTIME_TIMESTAMP"]) / 1e6, TZ)


def journal_range(field: str, value: str) -> tuple[dt.datetime | None, dt.datetime | None]:
    first = journal_time(field, value, latest=False)
    if first is None:
        return None, None
    return first, journal_time(field, value, latest=True)


def docker_log_range(container_id: str) -> tuple[dt.datetime | None, dt.datetime | None]:
    output = subprocess.run(
        ["docker", "logs", "--timestamps", container_id],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", timeout=60,
    ).stdout
    first = last = None
    for line in output.splitlines():
        prefix = line.partition(" ")[0]
        prefix = re.sub(r"(\.\d{6})\d+(?=Z|[+-])", r"\1", prefix)
        try:
            timestamp = dt.datetime.fromisoformat(prefix.replace("Z", "+00:00"))
        except ValueError:
            continue
        if timestamp.tzinfo is None:
            continue
        timestamp = timestamp.astimezone(TZ)
        first = timestamp if first is None else min(first, timestamp)
        last = timestamp if last is None else max(last, timestamp)
    if first is None and output.strip():
        raise ValueError("Docker log timestamps missing")
    return first, last


LOG_QUERY_ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError)


def market_idle(container: dict) -> bool:
    config = container["Config"]
    if (config.get("Cmd") != ["python", "-m", "services.market_cap.main"]
            or (config.get("Labels") or {}).get("com.docker.compose.service") != "market-cap-service"):
        return False
    keys = ("requests", "cache_hits", "coingecko_calls", "coinmarketcap_calls",
            "coingecko_429", "coinmarketcap_429")
    try:
        stats = json.loads(run("docker", "exec", container["Id"], "python", "-c",
                               "import urllib.request; print(urllib.request.urlopen("
                               "'http://localhost:8080/health', timeout=3).read().decode())"))
        if (not isinstance(stats, dict) or stats.get("status") != "ok"
                or any(type(stats.get(k)) is not int or stats[k] < 0 for k in (*keys, "assets"))
                or not stats["assets"]):
            return False
        if not any(stats[k] for k in keys):
            return True
        last = run("docker", "logs", "--tail", "1", container["Id"])
        return ("shared_market_cap_coverage" in last and
                all(re.findall(r"(?<!\w)" + k + r"=(\d+)(?!\S)", last) == [str(stats[k])]
                    for k in keys))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def quiet_worker_heartbeat(container: dict, project: str) -> bool:
    modules = {
        f"{project}-grid-notifier": "strategies.grid.execution.notification_worker",
        f"{project}-grid-pg-projector": "strategies.grid.execution.pg_projection",
    }
    module = modules.get(container["Name"].lstrip("/"))
    state = container["State"]
    if (digest_outbox.four_profile() and container["Name"].lstrip("/") == f"{project}-market-cap"
            and state["Status"] == "running" and (state.get("Health") or {}).get("Status") == "healthy"):
        return market_idle(container)
    if (not module or state["Status"] != "running"
            or (state.get("Health") or {}).get("Status") != "healthy"):
        return False
    probe = ["python", "-m", module, "--healthcheck"]
    if (container["Config"].get("Healthcheck") or {}).get("Test") != ["CMD-SHELL", " ".join(probe)]:
        return False
    # Both worker probes verify their configured heartbeat status and its 120-second age.
    try:
        run("docker", "exec", container["Id"], *probe)
    except (OSError, subprocess.SubprocessError):
        return False
    return True


def grid_binding_issues(containers):
    """只比对绑定，不打印 inspect 的配置值或凭据。"""
    services = {c["Name"].lstrip("/"): c for c in containers}
    reader = services.get("trading_system-grid-dashboard-exporter")
    if not reader:
        return []
    writer = services.get("trading_system-grid-executor")
    if not writer or not writer["State"].get("Running"):
        return ["网格看板缺少运行中的执行器"]

    def binding(container, writable):
        env = dict(item.split("=", 1) for item in container["Config"].get("Env", []))
        mounts = [m for m in container["Mounts"] if m.get("Destination") == "/app/data"]
        if (len(mounts) != 1 or mounts[0].get("Type") != "bind"
                or mounts[0].get("RW") is not writable or not mounts[0].get("Source")
                or any(m.get("Destination", "").startswith("/app/data/") for m in container["Mounts"])):
            raise ValueError("网格挂载不唯一或权限错误")
        root = Path(mounts[0]["Source"])
        def path(key, default):
            rel = Path(env.get(key, default)).relative_to("/app/data")
            if ".." in rel.parts or not rel.parts:
                raise ValueError("网格路径越界")
            return root / rel
        return (env.get("GRID_SUBACCOUNT_MODE", "pm"),
                path("GRID_EXECUTION_DB", "/app/data/grid_execution.sqlite3"),
                path("GRID_EXECUTION_HEARTBEAT", "/app/data/grid_execution_heartbeat.json"))
    try:
        left, right = binding(writer, True), binding(reader, False)
    except (KeyError, TypeError, ValueError):
        return ["网格看板与执行器挂载或读写权限未通过核对"]
    return ["网格看板与执行器" + label + "不一致"
            for label, a, b in zip(("账户模式", "账本路径", "心跳路径"), left, right) if a != b]


HRS_NAMES = {
    "trading_system-hrs": "hrs-strategy",
    "trading_system-hrs-acceptance": "hrs-acceptance-reporter",
    "ai-tuner-snapshot": "ai-tuner-snapshot",
}


def hrs_timer_issues():
    issues = []
    for timer in ("hrs-entry-protocol.timer", "trading-hrs-acceptance.timer",
                  "trading-hrs-observation-report.timer"):
        try:
            output = run("systemctl", "show", "-p", "ActiveState", "-p", "UnitFileState", timer)
            if set(output.splitlines()) == {"ActiveState=inactive", "UnitFileState=disabled"}:
                continue
        except LOG_QUERY_ERRORS:
            pass
        issues.append(f"未能确认 HRS 定时器已停用 {timer}")
    return issues


def hrs_inventory(containers):
    """Only suppress expected stops. Changed names, roles or restart policy are drift."""
    active, retired, issues = [], [], []
    for item in containers:
        name = item["Name"].lstrip("/")
        service = (item["Config"].get("Labels") or {}).get("com.docker.compose.service")
        if name in HRS_NAMES or service in HRS_NAMES.values():
            state = item["State"]
            policy = item["HostConfig"].get("RestartPolicy", {}).get("Name")
            if (name in HRS_NAMES and service == HRS_NAMES[name]
                    and state.get("Status") == "exited" and state.get("Running") is False
                    and policy in ("no", "unless-stopped")):
                retired.append(item)
                continue
            issues.append(f"HRS 退役实例身份或运行状态异常 {name}")
        active.append(item)
    return active, retired, issues


def collect(project_dir: Path, now: dt.datetime, registry_path: Path | None = None) -> dict:
    os.chdir(project_dir)
    # 1. 先取默认（无 profile）服务清单，作为「必须存在」的 required
    default_services = run(
        "docker", "compose",
        "-f", "docker-compose.yml", "-f", "docker-compose.logging.yml",
        "config", "--services",
    ).split()
    default_set = set(default_services)

    # 2. 再取全量 profiles 配置，用于 container_name 映射/展示
    profiles = run("docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.logging.yml", "config", "--profiles").split()
    cmd = ["docker", "compose"]
    for profile in profiles:
        cmd += ["--profile", profile]
    cmd += ["-f", "docker-compose.yml", "-f", "docker-compose.logging.yml"]
    config = json.loads(run(*cmd, "config", "--format", "json"))
    project = config["name"]
    configured = config["services"]
    all_set = set(configured)
    # 3. optional = 全量 − 默认（仅属 profile 的服务，未启用不计缺失）
    optional = all_set - default_set
    ids = run("docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}").split()
    containers = json.loads(run("docker", "inspect", *ids)) if ids else []
    expected_names = {
        settings["container_name"]: service
        for service, settings in configured.items()
        if settings.get("container_name")
    }
    # Restricted releases may replace a Compose container directly through Docker.
    registry = container_inventory.read_registry(registry_path or project_dir / ".ops/container_retirements.json")
    inventory_names = set(expected_names)
    if digest_outbox.four_profile():
        inventory_names.update(HRS_NAMES)
        default_set.difference_update(HRS_NAMES.values())
        optional.difference_update(HRS_NAMES.values())
        all_set.difference_update(HRS_NAMES.values())
    for entry in registry["entries"]:
        inventory_names.update((entry["name"], entry["successor"]))
    if inventory_names:
        actual_names = run("docker", "ps", "-a", "--format", "{{.Names}}").splitlines()
        present_names = {c["Name"].lstrip("/") for c in containers}
        candidates = sorted((inventory_names & set(actual_names)) - present_names)
        if candidates:
            for container in json.loads(run("docker", "inspect", *candidates)):
                containers.append(container)
    market_needed = any(
        c["State"]["Status"] == "running" and
        (c["Name"].lstrip("/") in HRS_NAMES or
         any(value.startswith("MARKET_CAP_SERVICE_URL=") and value.split("=", 1)[1]
             for value in c["Config"].get("Env") or []))
        for c in containers
    )
    containers, retired, inventory_issues = container_inventory.partition(
        containers, registry, four=digest_outbox.four_profile()
    )
    if digest_outbox.four_profile():
        containers, stopped, drift = hrs_inventory(containers)
        retired.extend(stopped)
        inventory_issues.extend(drift)
        inventory_issues.extend(hrs_timer_issues())
    inventory_issues = [*inventory_issues, *grid_binding_issues(containers)]
    rows = []
    for container in containers:
        labels = container["Config"].get("Labels") or {}
        name = container["Name"].lstrip("/")
        health = container["State"].get("Health")
        driver = container["HostConfig"]["LogConfig"]["Type"]
        container_id = container["Id"]
        first = last = history_first = history_last = None
        current_error = history_error = False
        try:
            if driver == "journald":
                first, last = journal_range("CONTAINER_ID_FULL", container_id)
            else:
                first, last = docker_log_range(container_id)
        except LOG_QUERY_ERRORS:
            current_error = True
        try:
            history_first, history_last = journal_range("CONTAINER_NAME", name)
        except LOG_QUERY_ERRORS:
            history_error = True
        service = labels.get("com.docker.compose.service") or expected_names.get(name, name.removeprefix(project + "-"))
        canonical_name = configured.get(service, {}).get("container_name")
        rows.append({
            "service": name if canonical_name and canonical_name != name else service,
            "compose_service": service,  # 原始 compose 服务名（不受 container_name 替换影响）
            "container_name": name,
            "state": container["State"]["Status"],
            "health": health["Status"] if health else "no-healthcheck",
            "driver": driver,
            "first": first,
            "last": last,
            "current_error": current_error,
            "quiet_heartbeat": (not current_error and
                                (last is None or now - last > dt.timedelta(days=1)) and
                                (name != f"{project}-market-cap" or not market_needed) and
                                quiet_worker_heartbeat(container, project)),
            "history_first": history_first,
            "history_last": history_last,
            "history_error": history_error,
            "config_files": labels.get("com.docker.compose.project.config_files", ""),
        })
    try:
        journal_config = run('systemd-analyze', 'cat-config', 'systemd/journald.conf')
    except LOG_QUERY_ERRORS:
        journal_config = ''
    return {
        "now": now,
        "configured": all_set,        # 全量 profile 服务（用于 container_name 映射）
        "required": default_set,      # 默认 profile 服务（必须存在）
        "optional": optional,         # 仅属 profile 的可选服务
        "rows": sorted(rows, key=lambda row: row["service"]),
        "retired": sorted(c["Name"].lstrip("/") for c in retired),
        "inventory_issues": inventory_issues,
        "journal": run("journalctl", "--disk-usage").strip(),
        "journal_config": journal_config,
        "free": int(run("df", "-B1", "--output=avail", "/").splitlines()[-1]),
    }


def format_window(first: dt.datetime | None, last: dt.datetime | None, failed: bool) -> str:
    if failed:
        return "查询失败"
    start = first.strftime("%m-%d %H:%M") if first else "无"
    end = last.strftime("%m-%d %H:%M") if last else "无"
    return f"{start} → {end}"


def journal_policy(text: str) -> dict:
    """Last effective assignment wins, including drop-ins and explicit resets."""
    policy, section = {}, None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith(('#', ';')):
            continue
        if line.startswith('['):
            section = line
        elif section == '[Journal]' and '=' in line:
            key, value = line.split('=', 1)
            policy[key.strip()] = value.strip()
    return policy


def size_bytes(value: str) -> float:
    match = re.fullmatch(r'([\d.]+)\s*([KMGT]?)B?', value)
    if not match:
        raise ValueError('unknown byte size')
    return float(match[1]) * (1024 ** ('KMGT'.index(match[2]) + 1) if match[2] else 1)


def evaluate(data: dict) -> list[str]:
    now = data["now"]
    rows = data["rows"]
    actual = {row["service"] for row in rows}
    # missing 只对 required（默认 profile 服务）判定；optional 未启用不计缺失
    required = data.get("required", data["configured"])
    missing = sorted(required - actual)
    issues = list(data.get("inventory_issues", []))
    short_windows = []
    if missing:
        issues.append("缺少容器: " + ", ".join(missing))
    for row in rows:
        service = row["service"]
        if row.get("container_name") and row["container_name"] != service:
            service = f"{service} ({row['container_name']})"
        if row["state"] != "running" or row["health"] != "healthy":
            if (digest_outbox.four_profile() and row["service"] == "mtpcs-direction-shadow"
                    and row.get("container_name") == "trading_system-mtpcs-direction-shadow"):
                duplicate = "生命周期登记的接替实例未通过健康检查: " + row["container_name"]
                if duplicate in issues:
                    issues.remove(duplicate)
                service = "方向影子研究 " + service
            issues.append(f"{service} 状态 {row['state']}/{row['health']}")
        if row["driver"] != "journald":
            issues.append(f"{service} 日志驱动 {row['driver']}")
        if row["current_error"]:
            issues.append(f"{service} 当前实例日志查询失败")
        elif row["last"] is None and not row.get("quiet_heartbeat"):
            issues.append(f"{service} 当前实例无日志")
        elif (not row.get("quiet_heartbeat") and row["last"] is not None
              and now - row["last"] > dt.timedelta(days=1) and row["service"] != "dashboard-api"):
            issues.append(f"{service} 当前实例超过 24 小时无新日志")
        start = LATER.get(row["service"], BASELINE)
        if row["history_error"]:
            issues.append(f"{service} 服务 journal 查询失败")
        elif row["history_first"] and now.date() >= start and now - row["history_first"] < dt.timedelta(days=14):
            short_windows.append(row["history_first"])
    if short_windows:
        issues.append(
            f"{len(short_windows)} 个服务可查窗口不足 14 天"
            f"（最早 {min(short_windows):%m-%d %H:%M}，要求 ≥14 天；"
            f"全部累计达标最早 {max(short_windows)+dt.timedelta(days=14):%m-%d %H:%M}）"
        )
    if data["free"] < 5_000_000_000:
        issues.append("根分区剩余不足 5 GB")
    policy = journal_policy(data.get('journal_config', ''))
    try:
        cap = size_bytes(policy['SystemMaxUse'])
        keep = size_bytes(policy['SystemKeepFree'])
        retention = re.fullmatch(r'([\d.]+)\s*(day|d|week|w|h|hour|s)?', policy['MaxRetentionSec'])
        seconds = float(retention[1]) * {None: 1, 's': 1, 'h': 3600, 'hour': 3600,
                    'day': 86400, 'd': 86400, 'week': 604800, 'w': 604800}[retention[2]] if retention else -1
        if policy.get('Storage') != 'persistent' or cap <= 0 or keep <= 0 or seconds < 14*86400:
            raise ValueError('insufficient persistent retention policy')
        usage = re.search(r'([\d.]+\s*[KMGT]?B?)\b', data['journal'])
        if not usage:
            raise ValueError('unknown journal disk usage')
        if size_bytes(usage[1]) >= .9 * cap:
            issues.append(f"journal 占用达到配置上限 {policy['SystemMaxUse']} 的 90%")
        if data['free'] < keep:
            issues.append(f"根分区剩余低于 journal 保留空间 {policy['SystemKeepFree']}")
    except (KeyError, ValueError, TypeError):
        issues.append('journal 持久化保留策略未核验（需明确容量、保留空间及至少 14 天）')
    return issues


def disk_trend(root: Path, now: dt.datetime, free: int) -> str:
    """最多读取六份同源历史消息。文件缺失或容量变化反向时截断，不外推耗尽日期。"""
    amounts = [round(free / 1e9, 2)]
    for offset in range(1, 7):
        day = now.astimezone(TZ).date() - dt.timedelta(days=offset)
        path = root / "archive" / day.isoformat() / "logs.json"
        try:
            if not path.is_file() or path.stat().st_size > 256*1024:
                break
            record = json.loads(path.read_text(encoding="utf-8"))
            stamp = dt.datetime.fromisoformat(record["generated_at"])
            if (record["key"] != "logs" or stamp.tzinfo is None
                    or stamp.astimezone(TZ).date() != day):
                break
            match = re.search(r"根分区剩余: ([0-9]{1,12}(?:\.[0-9]{1,2})?) GB", record["text"])
            if not match:
                break
            previous = float(match[1])
        except (KeyError, TypeError, ValueError, OSError, RecursionError):
            break
        if len(amounts) > 1 and (previous-amounts[-1]) * (amounts[-1]-amounts[0]) <= 0:
            break
        amounts.append(previous)
    days = len(amounts)-1
    if not days:
        return ""
    change = amounts[0]-amounts[-1]
    if not change:
        return "根分区剩余空间与昨日持平（精确至 0.01 GB）"
    direction = "增加" if change > 0 else "减少"
    return (f"根分区剩余空间连续 {days} 天{direction} {abs(change):.2f} GB，"
            f"日均{direction} {abs(change)/days:.2f} GB（含日志以外的数据）")


def render(data: dict) -> str:
    now = data["now"]
    rows = data["rows"]
    configured = data["configured"]
    required = data.get("required", configured)
    optional = data.get("optional", set())
    extra = sorted({row["service"] for row in rows} - configured)
    # 用 compose 服务名（row 里保留）匹配 optional，避免 row["service"]
    # 已被替换成 container_name 导致已启用的可选服务被误列为「未启用」
    optional_services_actual = {row.get("compose_service") or row["service"]
                                for row in rows} & optional
    optional_disabled = sorted(optional - optional_services_actual)
    issues = evaluate(data)
    head = f"生产容器日志巡检 {now:%Y-%m-%d %H:%M} 北京时间"
    lines = [
        head,
        f"结论: {'异常 ' + str(len(issues)) + ' 项' if issues else '正常'}",
        f"容器: {len(rows)} 个；基础 Compose: {len(required)} 个；"
        f"可选 profile 服务: {len(optional)} 个（未启用不计缺失）",
        f"journal: {data['journal']}；根分区剩余: {data['free']/1e9:.2f} GB",
    ]
    if data.get("disk_trend"):
        lines.append(data["disk_trend"])
    if extra:
        lines.append("附加部署服务: " + ", ".join(extra))
    if optional_disabled:
        lines.append("未启用的可选 profile 服务: " + ", ".join(optional_disabled))
    if data.get("retired"):
        lines.append(f"已核验退役实例: {len(data['retired'])} 个（停止且关闭自动重启，历史证据保留）")
    if issues:
        lines += ["异常:"] + ["- " + issue for issue in issues]
    lines.append("服务明细（最早 → 最近，北京时间）:")
    for row in rows:
        current = format_window(row["first"], row["last"], row["current_error"])
        if row.get("quiet_heartbeat"):
            current += ("（市值服务按需空闲，已核验健康和请求计数，未验证报价新鲜度）"
                        if row["service"] == "market-cap-service" else "（工作进程心跳已核验）")
        history = format_window(row["history_first"], row["history_last"], row["history_error"])
        lines.append(f"{row['service']}: {row['health']}/{row['driver']} 当前实例 {current}；服务 journal {history}")
    return "\n".join(lines)


def send(webhook_file: Path, message: str) -> None:
    webhook = webhook_file.read_text().strip()
    if not webhook.startswith("https://open.feishu.cn/open-apis/bot/v2/hook/"):
        raise ValueError("invalid Feishu webhook URL")
    payload = json.dumps({"msg_type": "text", "content": {"text": message}}, ensure_ascii=False).encode()
    request = urllib.request.Request(webhook, data=payload, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=15) as response:
        result = json.loads(response.read())
    code = result.get("code", result.get("StatusCode")) if isinstance(result, dict) else None
    if type(code) is not int:
        raise RuntimeError("Feishu webhook returned no numeric status code")
    if code != 0:
        raise RuntimeError(f"Feishu webhook rejected the report (code={code})")
    print("Feishu webhook accepted the report (code=0)")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-dir", type=Path, default=Path("/root/trading_system"))
    parser.add_argument("--webhook-file", type=Path, default=Path("/root/trading_system/.secrets/log_retention_webhook"))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--retirement-registry", type=Path)
    parser.add_argument("--send", action="store_true", help="直接发送飞书，默认只写入 07:35 汇总 outbox")
    args = parser.parse_args()
    data = collect(args.project_dir, dt.datetime.now(TZ), args.retirement_registry)
    data["disk_trend"] = disk_trend(digest_outbox.outbox_dir(), data["now"], data["free"])
    report = render(data)
    print(report)
    if args.dry_run:
        return 0
    if args.send:
        send(args.webhook_file, report)
        return 0
    issues = evaluate(data)
    try:
        digest_outbox.publish(
            "logs",
            report,
            status="error" if issues else "ok",
            summary=f"{len(issues)} 项异常" if issues else "正常",
        )
    except (OSError, ValueError):
        # outbox 不可写时回退直发，避免报告丢失
        send(args.webhook_file, report)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        print(f"log retention check failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
