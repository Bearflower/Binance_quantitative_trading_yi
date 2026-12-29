#!/bin/sh
# Verify the current four-v1 funding schedule container at boot.
# Missing container -> recreate from the current compose file (no fixed IDs/images).
# Existing stopped container -> fail visibly instead of overriding an operator stop.
set -eu
ROOT=/root/trading_system
cd "$ROOT"
systemctl is-active --quiet trading-egress-budget.service || {
  echo "FAIL trading-egress-budget.service is not active" >&2
  exit 1
}
[ -f data/egress123/egress.db ] || {
  echo "FAIL shared egress budget DB missing" >&2
  exit 1
}
python3 - <<'PY'
import sqlite3
import uuid
with open('/proc/sys/kernel/random/boot_id') as f:
    boot = f.read().strip()
sec = ns = None
with open('/proc/self/timens_offsets') as f:
    for line in f:
        parts = line.split()
        if parts and parts[0] == 'monotonic':
            sec, ns = parts[1], parts[2]
clock = f'{boot}/monotonic/{sec}/{ns}'
db = sqlite3.connect('file:/root/trading_system/data/egress123/egress.db?mode=ro', uri=True)
row = db.execute('select clock from policy limit 1').fetchone()
db.close()
if not row or row[0] != clock:
    raise SystemExit(f'FAIL egress budget clock not rebound: {row!r} != {clock!r}')
PY
NAME=ai-tuner-funding-schedule
status=$(docker inspect -f '{{.State.Status}}' "$NAME" 2>/dev/null || echo missing)
if [ "$status" = missing ]; then
  COMPOSE_FILE=docker-compose.yml:docker-compose.logging.yml \
    docker compose -p trading_system --profile funding-schedule up -d --no-deps "$NAME"
  status=starting
fi
i=0
while [ "$i" -lt 45 ]; do
  status=$(docker inspect -f '{{.State.Status}}' "$NAME" 2>/dev/null || echo missing)
  health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{end}}' "$NAME" 2>/dev/null || true)
  if [ "$status" = running ] && { [ -z "$health" ] || [ "$health" = healthy ]; }; then
    echo "FUNDING_SCHEDULE_OK status=running health=${health:-none}"
    exit 0
  fi
  case "$status" in
    running|starting|restarting|created) ;;
    *)
      echo "FAIL existing funding schedule container status=$status; refusing to override" >&2
      exit 1
      ;;
  esac
  i=$((i + 1))
  sleep 2
done
echo "FAIL funding schedule did not become healthy (status=$status health=${health:-none})" >&2
exit 1
