#!/bin/bash
# 02:00 由已有服务器定时任务调用。仅将本轮归档暂存，异机恢复核验后单独确认。
set -euo pipefail
umask 077
export PATH=/usr/local/bin:/usr/bin:/bin
cd "$(dirname "$0")"
if [ "$#" -eq 0 ]; then
    set -- create
fi
exec /usr/bin/python3 -IB trading_backup.py "$@"
