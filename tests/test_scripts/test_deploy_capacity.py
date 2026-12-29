"""隔离执行发布脚本的容量检查和全量替换流程。"""

import subprocess
from pathlib import Path

import pytest


RUNTIME = (Path(__file__).resolve().parents[2] / "scripts/remote_deploy_runtime.sh").read_text()


def test_all_modes_guarded_before_dispatch_and_after_direct_pulls():
    assert RUNTIME.index("flock -n 9") < RUNTIME.index("\ncheck_capacity pull\n") < RUNTIME.index('if [ "$DEPLOY_MODE"')
    assert "docker system prune" not in RUNTIME
    assert "docker builder prune" not in RUNTIME
    lines = RUNTIME.splitlines()
    pulls = [i for i, line in enumerate(lines) if line.strip().startswith("docker compose pull")]
    assert len(pulls) == 4
    for i in pulls:
        assert lines[i + 1].strip() == "check_capacity runtime"


@pytest.mark.parametrize("failure", ["pull", "runtime", "revision", "bad_sha", "mismatch", "foreign", "changed", "inspect", "absent", "none",
    "label_error", "fallback", "version_error", "suffix", "duplicate", "missing_env",
    "empty_env", "project_error", "conflict", "list_error"])
def test_full_rotate_waits_for_pull_capacity_and_revision(tmp_path, failure):
    # 用日志文件记录子 shell 内的调用，确保失败时不会触碰任何旧容器。
    fragment = RUNTIME[RUNTIME.index("stop_funding_collector_if_running()"):RUNTIME.index("# ========== step 3.5")]
    stubs = r"""
set -e
failure=$1
FUNDING_DEPLOY_ACTION=rotate
DEPLOY_ID=12345678
COMMIT_SHA=abc
touch events
owner=$(printf '1%.0s' {1..64})
rev=$(printf 'a%.0s' {1..40})
bash() { echo archive >> events; }
python3() {
  echo "check-$2" >> events
  fault=separate
  if [ "$failure" = runtime ] && [ "$2" = runtime ]; then fault=/docker; fi
  command python3 "$@" "$fault"
}
docker() {
  case "$1 $2" in
    "compose pull") echo pull >> events; [ "$failure" != pull ] ;;
    "image inspect")
      if [[ "$*" = *Config.Env* ]]; then
        [ "$failure" != missing_env ] || return 0
        if [ "$failure" = empty_env ]; then echo HRS_IMAGE_REVISION=; return 0; fi
        if [ "$failure" = mismatch ]; then echo "HRS_IMAGE_REVISION=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        else echo "HRS_IMAGE_REVISION=$rev"; fi
      else
        echo revision >> events
        case "$failure" in label_error) echo "$rev"; return 1 ;; revision|fallback|version_error|suffix|duplicate) return 0 ;; bad_sha) echo abc ;; *) echo "$rev" ;; esac
      fi ;;
    "ps -aq")
      if [ "$failure" != absent ]; then echo "$owner"; fi ;;
    "run --rm")
      case "$failure" in
        fallback) echo GIT_SHA=$rev ;;
        version_error) echo GIT_SHA=$rev; return 1 ;;
        suffix) echo GIT_SHA=$rev=junk ;;
        duplicate) echo GIT_SHA=$rev; echo GIT_SHA= ;;
        *) return 1 ;;
      esac ;;
    "ps -a")
      [ "$failure" != list_error ] || return 1
      echo "$owner ai-tuner"
      if [ "$failure" = conflict ]; then echo "$(printf '3%.0s' {1..64}) dashboard-api"; fi ;;
    "stop "*) [ "$2" = "$owner" ] || return 55; echo stop >> events ;;
    "compose ps") echo project >> events; echo "$owner"; [ "$failure" != project_error ] ;;
    "inspect -f")
      if [[ "$3" == *StartedAt* ]]; then
        [ "$failure" != inspect ] || return 1
        project=trading_system
        [ "$failure" != foreign ] || project=wrong
        if [ "$failure" = changed ] && grep -q revision events; then owner=$(printf '2%.0s' {1..64}); fi
        echo "$owner|now|sha256:image|running|healthy|$project|ai-tuner-funding-schedule"
      elif [ "$3" = '{{.State.Status}}' ]; then echo exited
      else echo other; fi ;;
    "inspect ai-tuner-funding-schedule") return 0 ;;
    "rm -f") echo remove >> events ;;
    *) echo unexpected >> events; return 1 ;;
  esac
}
"""
    guard = RUNTIME[RUNTIME.index("check_capacity()"):RUNTIME.index("\ncheck_capacity pull\n")]
    guard = guard.replace("<<'PY_CAPACITY'\n", "<<'PY_CAPACITY'\n" + FAKES)
    result = subprocess.run(["bash", "-c", stubs + guard + "\n" + fragment, "test", failure],
                            cwd=tmp_path, capture_output=True, text=True, timeout=10)
    events = (tmp_path / "events").read_text().splitlines()
    if failure == "absent":
        assert result.returncode == 0 and "stop" not in events
    elif failure not in ("none", "fallback"):
        assert "stop" not in events and "remove" not in events
        assert result.returncode != 0
        if failure == "runtime":
            assert "至少需要 3 GiB" in result.stderr
        if failure in ("pull", "runtime", "revision"):
            assert events[-1] == ("check-runtime" if failure == "runtime" else failure)
    else:
        assert result.returncode == 0, result.stderr
        assert events == ["archive", "check-pull", "pull", "check-runtime",
                              "revision", "project", "stop"]
    assert fragment.index('export HRS_RELEASE_SHA=') < fragment.index('FUNDING_STOPPED_AT=') < fragment.index('\n  stop_funding_collector_if_running\n')


# 替换探针的系统调用，仅在独立解释器内生效。
FAKES = """
import os, stat, subprocess, sys
from types import SimpleNamespace

fault = sys.argv.pop()
def info(args, **kwargs):
    assert args == ["docker", "info", "--format", "{{.DockerRootDir}}"]
    assert 0 < kwargs["timeout"] <= 30 and kwargs["check"]
    if fault == "timeout":
        raise subprocess.TimeoutExpired(args, 10)
    return SimpleNamespace(stdout={"invalid": "relative", "empty": ""}.get(fault, "/docker"))

def probe(path):
    if path == "/var/lib/containerd" and fault in ("absent", "dangling"):
        raise FileNotFoundError
    if path == "/docker" and fault == "missing":
        raise FileNotFoundError
    if path == "/var/lib/containerd" and fault == "permission":
        raise PermissionError
    dev = {"/": 1, ".": 2, "/docker": 3, "/var/lib/containerd": 4}[path]
    return SimpleNamespace(st_dev=1 if fault == "shared" else dev, st_mode=stat.S_IFDIR)

def space(path):
    minimum = 3 if path in ("/", ".") and fault != "shared" or sys.argv[1] == "runtime" else 10
    blocks = minimum * 2**18 - int(fault == path)
    return SimpleNamespace(f_bavail=blocks, f_frsize=4096, f_files=0 if fault == "unknown" else 100000,
                           f_favail=49999 if fault == "inodes" else 50000)

subprocess.run = info
os.lstat = lambda path: probe(path) if fault != "dangling" else SimpleNamespace(st_mode=stat.S_IFLNK)
os.stat = probe
os.statvfs = space
"""


@pytest.mark.parametrize("phase,fault,ok", [
    ("pull", "shared", True), ("pull", "separate", True), ("pull", "absent", True),
    ("pull", "/", False), ("pull", ".", False), ("pull", "/docker", False),
    ("pull", "/var/lib/containerd", False), ("pull", "timeout", False),
    ("pull", "invalid", False), ("pull", "empty", False), ("pull", "missing", False),
    ("pull", "dangling", False), ("pull", "permission", False), ("pull", "inodes", False), ("pull", "unknown", False),
    ("runtime", "separate", True), ("runtime", "/docker", False),
])
def test_capacity_probe(phase, fault, ok):
    body = RUNTIME.split("<<'PY_CAPACITY'\n", 1)[1].split("\nPY_CAPACITY", 1)[0]
    result = subprocess.run(["python3", "-", phase, fault], input=FAKES + body,
                            text=True, capture_output=True, timeout=5)
    assert (result.returncode == 0) == ok, result.stderr
    assert "Traceback" not in result.stderr
    if ok:
        expected_devices = {"shared": 1, "absent": 3}.get(fault, 4)
        assert result.stdout.count("磁盘检查") == expected_devices
