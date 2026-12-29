#!/bin/sh
# 网格留守 holder 开机自动恢复包装脚本。
# 仅负责等待 docker 就绪后调用 issue_gate.py，退出码透传（fail-closed）。
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
PYTHON="${PYTHON:-python3}"

# 等待 docker 就绪（最多 60 秒）
i=0
while ! docker info >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -ge 60 ]; then
        echo "[restore-custody] docker 就绪等待超时" >&2
        exit 1
    fi
    sleep 1
done

# 调用签发脚本，退出码直接透传
exec "$PYTHON" "$SCRIPT_DIR/issue_gate.py"
