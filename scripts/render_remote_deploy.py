#!/usr/bin/env python3
"""Validate and atomically render the remote deployment runtime."""
from __future__ import annotations

import argparse
import hashlib

if __package__:
    from .cutover_host_watchers import bundle
    from .release_inputs import inventory, SQL_DIR
    from .release_transaction import MODES, ROTATABLE
else:
    from cutover_host_watchers import bundle
    from release_inputs import inventory, SQL_DIR
    from release_transaction import MODES, ROTATABLE
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Sequence


PLACEHOLDERS = {
    "__DEPLOY_MODE__": "mode",
    "__COMMIT_SHA__": "commit_sha",
    "__DEPLOY_ID__": "deploy_id",
    "__FUNDING_DEPLOY_ACTION__": "funding_action",
}
UNRESOLVED_PLACEHOLDER = re.compile(r"__[A-Z][A-Z0-9_]*__")


class RenderError(ValueError):
    """The template or supplied deployment identity is unsafe."""


def _validate(mode: str, commit_sha: str, deploy_id: str, funding_action: str) -> None:
    if mode not in MODES:
        raise RenderError("invalid deployment mode")
    if re.fullmatch(r"[0-9a-fA-F]{40}", commit_sha) is None:
        raise RenderError("commit SHA must be exactly 40 hexadecimal characters")
    if re.fullmatch(r"[0-9A-F]{8}", deploy_id) is None:
        raise RenderError("deploy ID must be exactly 8 uppercase hexadecimal characters")
    if mode not in ROTATABLE and funding_action != "keep":
        raise RenderError("scoped release must preserve funding collector")
    if funding_action not in {"keep", "rotate"}:
        raise RenderError("invalid funding deployment action")


def render_remote_deploy(
    *,
    source: str | Path,
    output: str | Path,
    mode: str,
    commit_sha: str,
    deploy_id: str,
    funding_action: str,
    inputs_root: str | Path | None = None,
) -> None:
    _validate(mode, commit_sha, deploy_id, funding_action)
    source_path = Path(source)
    output_path = Path(output)
    template = source_path.read_text(encoding="utf-8")

    values = {
        "mode": mode,
        "commit_sha": commit_sha,
        "deploy_id": deploy_id,
        "funding_action": funding_action,
    }
    rendered = template
    for placeholder, field in PLACEHOLDERS.items():
        count = rendered.count(placeholder)
        if count != 1:
            raise RenderError(
                f"placeholder {placeholder} must occur exactly once, found {count}"
            )
        rendered = rendered.replace(placeholder, values[field], 1)
    if "cutover-host-watchers.pyz" in rendered:
        if rendered.count("__WATCHERS_SHA256__") != 1 or rendered.count('run_watchers "$ACCOUNT_MODE_DIR/cutover-host-watchers.pyz"') != 2:
            raise RenderError("宿主任务制品校验入口异常")
        watchers = bundle(Path(__file__).resolve().parents[1])
        rendered = rendered.replace("__WATCHERS_SHA256__", hashlib.sha256(watchers).hexdigest())
    unresolved = UNRESOLVED_PLACEHOLDER.search(rendered)
    if unresolved is not None:
        raise RenderError(f"unresolved placeholder: {unresolved.group(0)}")

    # 主机无需依赖代码树或临时目录中的另一份事务程序。保留原有锁和专属脚本。
    locks = list(re.finditer(r'^flock -n 9 [|][|] (?:exit 1|[{] echo "[^"\n]*"; exit 1; [}])\n',
                              rendered, re.MULTILINE))
    if (len(locks) != 1 or rendered.count("flock -n 9") != 1
            or '# === RELEASE PAYLOAD ===' in rendered):
        raise RenderError("missing or ambiguous deployment lock")
    boundary = locks[0]
    body = rendered[boundary.end():]
    inputs = Path(__file__).with_name('release_inputs.py').read_text(encoding='utf-8')
    if inputs_root is None and source_path.resolve() == Path(__file__).with_name('remote_deploy_runtime.sh').resolve():
        inputs_root = source_path.resolve().parents[1]
    manifest = inventory(Path(inputs_root).resolve(),mode) if inputs_root is not None else {}
    if manifest:
        marker = '# RELEASE EFFECTS\n'
        if body.count(marker) != 1:
            raise RenderError('无法唯一确定写入边界')
        # 文件安装意图和备份先于外部效果标记，断电时只补偿已写的文件。
        installer = ("python3 -I - <<'PY_INSTALL_INPUTS' || exit 1\n" + inputs
                     + f"\ninstall(Path.cwd(),{deploy_id!r},{manifest!r})\nPY_INSTALL_INPUTS\n")
        body = body.replace(marker,installer+marker)
        sql = {Path(k).name:v for k,v in manifest.items() if k.startswith(SQL_DIR+'/')}
        step = 'SQL_GLOB=$(docker exec trading_system-postgres'
        if sql and step in body:
            check = ("python3 -I - <<'PY_CHECK_MOUNT' || exit 1\n"
                     "import subprocess\n"
                     "lines = subprocess.check_output(['docker','exec','trading_system-postgres','sh','-ec',"
                     "'cd /docker-entrypoint-initdb.d && sha256sum *.sql'], text=True).splitlines()\n"
                     "actual = {line[66:]:line[:64] for line in lines}\n"
                     f"if actual != {sql!r} or len(lines) != len(actual): raise SystemExit(1)\nPY_CHECK_MOUNT\n")
            body = body.replace(step,check+step)
    digest = hashlib.sha256(body.encode()).hexdigest()
    engine = Path(__file__).with_name('release_transaction.py').read_text(encoding='utf-8')
    header = rendered[:boundary.end()]
    # 先固定脚本地址，原模板之后会切换目录。
    prefix = 'case "$0" in /*) release_source="$0";; *) release_source="$PWD/$0";; esac\n'
    first,sep,rest = header.partition('\n')
    header = first + sep + prefix + rest if first.startswith('#!') else prefix + header
    rendered = (header + "exec python3 -I - \"$release_source\" <<'PY_RELEASE_TRANSACTION'\n"
                + engine + "\n" + inputs + "\nimport sys\n"
                + f"sys.exit(dispatch(sys.argv[1],{digest!r},{mode!r},{commit_sha!r},{deploy_id!r},{funding_action!r}))\n"
                + "PY_RELEASE_TRANSACTION\nexit 1\n# === RELEASE PAYLOAD ===\n" + body)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            os.chmod(temporary, 0o600)
            stream.write(rendered)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output_path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inputs-root")
    parser.add_argument("--source", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--mode", required=True)
    parser.add_argument("--commit-sha", required=True)
    parser.add_argument("--deploy-id", required=True)
    parser.add_argument("--funding-action", required=True)
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        render_remote_deploy(
            inputs_root=args.inputs_root,
            source=args.source,
            output=args.output,
            mode=args.mode,
            commit_sha=args.commit_sha,
            deploy_id=args.deploy_id,
            funding_action=args.funding_action,
        )
    except (OSError, RenderError) as exc:
        print(f"remote deploy render failed: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
