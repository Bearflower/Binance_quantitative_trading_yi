"""打包及安装账户切换涉及的宿主定时脚本。默认只核对，不启动作业。"""
import argparse
from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import zipfile


HOST = Path("/root/trading_system")
# 12 月 13 日复核宿主前任。下方只读依赖单独核对，不用仓库旧版覆盖。
AI_SOURCES = {
    "btc_xau_inspection": "4f7626047ba067e05ca3c2d5893123a88de456bda30594fc0c35beaa3a4b11cd",
    "container_inventory": "ea9f78ef3af2b11390b68b3bc827003e900d694f0954942b494f3060da02c0ff",
    "daily_digest": "4ed21ef71f987effa3c91e9dea4af92ef23a108c2350cbecf76877d40290253c",
    "digest_outbox": "68732e3637a7d420f17b14df1f41f05d067133c8108ec3e1562b49615167aecf",
    "hrs_acceptance": "24e96d7bef760fd778b8a033ba022e484101852c64b42d45f31789cfe7facd4c",
    "hrs_observation": "e7a61417c19f1a8c4e9ff4730b1557ba4553af3a8be3edf11661f3d413966a40",
    "log_retention_check": "fee07a7a12482ce3333674b5ab06f11f867a30d1fd4eccc99508e4b00ed0c186",
    "morning_split": "60b89026adc2480c04669d6fe67c8e25a54f245a3633dda9631480e6c1ea3f2f",
    "mtpcs_entry_probe": "535a0f79afa33fcb848cec5efabe4dde84a581bb82ef90c73e202d6ad3db0baf",
    "mtpcs_observation": "adc25ac3db3d3686d0657cf78e9e558d87423ee11eb5cbb97e479209b2abca60",
    "mtpcs_order_archive": "718a33c4cf727508b36fb380d14ce08b8e4deb547efc107157116f951e58511d",
    "mtpcs_shadow_summary": "bbd45ab9babf48b23fa7d96df732ae5d76afbdba0dfc904cbeb4ac0c343e1574",
    "inspection_log_severity": "7701c6f26edc6bd1935b1d38a68135741ebf4d5d9ccb32c5789021ec9ada7fe5",
}
AI_DEPENDENCIES = {
    "hrs_report_source_check": "1a52cce687e19fa585de1a12c7464eb3fff5ecc8274a1a586d8670f5b5a1201f",
    "hrs_gap_permit": "bd158f9dc9c8451496c7ff011c30231184c4e0090701b2d181d920d348ef5d5b",
}
MONTHLY = "scripts/maintain_monthly_facts_host.py"
MONTHLY_DEST = ".deploy_tmp/dashboard-monthly-facts-host.py"
MONTHLY_HASH = "08ee6638d06ae335e6b32e628097fcc44535a198140e3e668ce93e68d5ce6582"
AI_TIMERS = ("trading-hrs-acceptance", "trading-btc-xau-inspection", "trading-daily-digest",
             "trading-log-retention", "trading-grid-shadow", "trading-server-inspection",
             "trading-hrs-observation-report", "trading-mtpcs-observation-report")


def manifest(scope):
    files = {}
    if scope in ("ai", "all"):
        for name, previous in AI_SOURCES.items():
            path = f"ai_tuner/ops/{name}.py"
            files[path] = path, previous
    if scope in ("dashboard", "all"):
        files[MONTHLY] = MONTHLY_DEST, MONTHLY_HASH
    return files


def bundle(repo):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for source in ("__main__.py", *manifest("all")):
            path = Path(__file__) if source == "__main__.py" else repo / source
            body = path.read_bytes()
            compile(body, source, "exec")
            archive.writestr(zipfile.ZipInfo(source), body)
    return data.getvalue()


def package(repo, output):
    content = bundle(repo)
    with output.open("xb") as stream:
        stream.write(content)


def digest(body):
    return hashlib.sha256(body).hexdigest()


def inspect(archive, root, scope):
    if scope in ("ai", "all"):
        for name, expected in AI_DEPENDENCIES.items():
            path = root / f"ai_tuner/ops/{name}.py"
            if (path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1
                    or digest(path.read_bytes()) != expected):
                raise ValueError(f"宿主只读依赖不匹配 {name}")
    changes = []
    for source, (relative, prior) in manifest(scope).items():
        dest = root / relative
        desired = archive.read(source)
        compile(desired, source, "exec")
        if not dest.exists() and not dest.is_symlink():
            if dest.parent.resolve() != dest.parent or not dest.parent.is_dir():
                raise ValueError(f"宿主任务目录缺失或路径漂移 {relative}")
            if prior is None:
                changes.append((dest, None, desired))
                continue
            raise ValueError(f"宿主任务文件缺失或路径漂移 {relative}")
        if not dest.is_file() or dest.resolve() != dest or dest.stat().st_nlink != 1:
            raise ValueError(f"宿主任务文件缺失或路径漂移 {relative}")
        current = dest.read_bytes()
        if current == desired:
            continue
        if prior is None or digest(current) != prior:
            raise ValueError(f"宿主已有新修订，须重新核对 {relative} {digest(current)}")
        changes.append((dest, current, desired))
    return changes


TIMER_STATE = ".deploy_tmp/cutover-timers.json"


def timer_active(name):
    state = subprocess.check_output(["systemctl", "show", name, "-p", "ActiveState",
                                      "-p", "LoadState"], text=True, timeout=20).splitlines()
    if "LoadState=loaded" not in state or not {"ActiveState=active", "ActiveState=inactive"}.intersection(state):
        raise RuntimeError(f"计时器状态未知 {name}")
    return "ActiveState=active" in state


def restore_timers(root):
    marker = root / TIMER_STATE
    if marker.resolve() != marker:
        raise RuntimeError("计时器记录路径异常")
    if not marker.exists():
        return
    if not marker.is_file() or marker.stat().st_uid != os.geteuid() or marker.stat().st_nlink != 1:
        raise RuntimeError("计时器记录身份异常")
    record = json.loads(marker.read_bytes())
    active = record["active"]
    allowed = {n + ".timer" for n in (*AI_TIMERS, "dashboard-monthly-facts")}
    if (not isinstance(active, list) or not active or not set(active) <= allowed
            or record.get("root") != str(root) or not record.get("package")):
        raise RuntimeError("计时器恢复范围异常")
    subprocess.run(["systemctl", "start", *active], check=True, timeout=90)
    if not all(timer_active(n) for n in active):
        raise RuntimeError("恢复后计时器未启动")
    marker.unlink()
    sync_dir(marker.parent)


def sync_dir(folder):
    fd = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def quiesce(names, root, package_id="manual"):
    """持锁持久化原活动集合。失败保留记录，重试先恢复再检查文件。"""
    active = [n + ".timer" for n in names if timer_active(n + ".timer")]
    if active:
        marker = root / TIMER_STATE
        with tempfile.NamedTemporaryFile(dir=marker.parent, delete=False) as f:
            temp = Path(f.name)
            try:
                f.write(json.dumps(dict(active=active, root=str(root), package=package_id)).encode())
                f.flush()
                os.fsync(f.fileno())
                os.link(temp, marker)
            finally:
                temp.unlink(missing_ok=True)
        sync_dir(marker.parent)
    try:
        if active:
            subprocess.run(["systemctl", "stop", *active], check=True, timeout=90)
        for name in names:
            state = subprocess.check_output(["systemctl", "show", name + ".service", "-p",
                                             "ActiveState", "--value"], text=True, timeout=20).strip()
            if state not in ("inactive", "failed"):
                raise RuntimeError(f"宿主任务正在执行，请稍后重试 {name}")
        yield
    finally:
        if active:
            restore_timers(root)


def _replace_new(dest, body):
    if dest.exists() or dest.is_symlink():
        raise RuntimeError("新文件写入前出现并发修订")
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(body)
            f.flush()
            os.fchmod(f.fileno(), 0o644)
            os.fsync(f.fileno())
            os.replace(tmp, dest)
            sync_dir(dest.parent)
        finally:
            tmp.unlink(missing_ok=True)


def replace(dest, body):
    attrs = dest.stat()
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(body)
            f.flush()
            if (os.geteuid(), os.getegid()) != (attrs.st_uid, attrs.st_gid):
                os.fchown(f.fileno(), attrs.st_uid, attrs.st_gid)
            os.fchmod(f.fileno(), stat.S_IMODE(attrs.st_mode))
            os.fsync(f.fileno())
            os.replace(tmp, dest)
            parent_fd = os.open(dest.parent, os.O_RDONLY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        finally:
            tmp.unlink(missing_ok=True)


def install(archive, root, scope, apply):
    root = root.resolve(strict=True)
    result = {"scope": scope, "changes": [], "applied": False}
    if not apply:
        if root == HOST and ((root / TIMER_STATE).exists() or (root / TIMER_STATE).is_symlink()):
            raise RuntimeError("计时器尚未恢复，请先持锁执行 --recover-timers")
        result["changes"] = [str(p.relative_to(root)) for p, _, _ in inspect(archive, root, scope)]
        return result
    names = ([] if scope == "dashboard" else list(AI_TIMERS))
    if scope != "ai":
        names.append("dashboard-monthly-facts")
    # 单次提交的所有文件预检通过后才暂停实际宿主计时器。
    lock = root / ".deploy_tmp/cutover-host-watchers.lock"
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        if root == HOST:
            restore_timers(root)
        changes = inspect(archive, root, scope)
        result["changes"] = [str(p.relative_to(root)) for p, _, _ in changes]
        if not changes:
            return result
        package_id = digest(b"".join(archive.read(n) for n in sorted(archive.namelist())))
        with quiesce(names, root, package_id) if root == HOST else nullcontext():
            applied = []
            try:
                for dest, current, desired in changes:
                    if current is None:
                        if dest.exists() or dest.is_symlink():
                            raise RuntimeError("写入前宿主修订变化")
                    elif dest.resolve() != dest or dest.read_bytes() != current:
                        raise RuntimeError("写入前宿主修订变化")
                    applied.append((dest, current, desired))
                    if current is None:
                        _replace_new(dest, desired)
                    else:
                        replace(dest, desired)
                if inspect(archive, root, scope):
                    raise RuntimeError("宿主脚本安装后哈希不一致")
            except BaseException:
                conflicts = []
                for dest, current, desired in reversed(applied):
                    if current is None:
                        if dest.is_symlink() or (dest.exists() and not dest.is_file()):
                            conflicts.append(dest.name)
                        elif dest.exists():
                            if dest.read_bytes() != desired:
                                conflicts.append(dest.name)
                            else:
                                dest.unlink()
                                sync_dir(dest.parent)
                        continue
                    if dest.resolve() != dest or not dest.is_file() or dest.stat().st_nlink != 1:
                        conflicts.append(dest.name)
                        continue
                    actual = dest.read_bytes()
                    if actual == desired:
                        replace(dest, current)
                    elif actual != current:
                        conflicts.append(dest.name)
                if conflicts:
                    raise RuntimeError("发现第三方修订，保留现场 " + ",".join(conflicts))
                raise
    result["applied"] = True
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", type=Path, help="从此源码目录生成单文件发布制品")
    parser.add_argument("--root", type=Path, default=HOST)
    parser.add_argument("--scope", choices=("all", "ai", "dashboard"), default="all")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="只读核对，列出需要更新的脚本")
    action.add_argument("--apply", action="store_true", help="安装已核对的同一份制品")
    action.add_argument("--recover-timers", action="store_true", help="只恢复中断前运行的计时器")
    args = parser.parse_args()
    if args.recover_timers:
        if args.package or args.root != HOST:
            parser.error("恢复只允许在原宿主执行")
        with (HOST / ".deploy_tmp/cutover-host-watchers.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            restore_timers(HOST)
        return
    if args.package:
        if args.apply or args.check:
            parser.error("打包与宿主检查/安装必须分开")
        package(Path(__file__).resolve().parents[1], args.package)
        return
    with zipfile.ZipFile(sys.argv[0]) as archive:
        print(json.dumps(install(archive, args.root, args.scope, args.apply), ensure_ascii=False))


if __name__ == "__main__":
    main()
