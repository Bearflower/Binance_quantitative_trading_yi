#!/usr/bin/env bash
# Full remote deployment runtime. Workflow injects validated mode/action/identity.
set -e
cd /root/trading_system
export COMPOSE_FILE=docker-compose.yml:docker-compose.logging.yml
mkdir -p .deploy_tmp
exec 9>.deploy_tmp/compose_deploy.lock
flock -n 9 || { echo "❌ 另一个受控部署正在执行，停止本次部署"; exit 1; }

echo "========================================"
echo "CI/CD 自动部署"
echo "时间: $(date '+%Y-%m-%d %H:%M:%S')"
DEPLOY_MODE="__DEPLOY_MODE__"
FUNDING_DEPLOY_ACTION="__FUNDING_DEPLOY_ACTION__"
COMMIT_SHA="__COMMIT_SHA__"
DEPLOY_ID="__DEPLOY_ID__"
echo "模式: ${DEPLOY_MODE}"
echo "========================================"

# 发布锁内先检查所有模式。镜像解包预算为 7 GiB，另留 3 GiB 运行空间。
check_capacity() {
  python3 - "$1" <<'PY_CAPACITY'
import os
import stat
import subprocess
import sys

phase = sys.argv[1]
try:
    docker_root = subprocess.run(
        ["docker", "info", "--format", "{{.DockerRootDir}}"],
        capture_output=True, text=True, check=True, timeout=10,
    ).stdout.rstrip("\n")
    if not os.path.isabs(docker_root) or len(docker_root.splitlines()) != 1:
        raise SystemExit("❌ 无法确认 Docker 数据目录，中止部署")

    # 同设备只计一次解包预算，多个挂载点按最小可用值保守判断。
    devices = {}
    for path, image_store in (("/", False), (".", False), (docker_root, True),
                              ("/var/lib/containerd", True)):
        if path == "/var/lib/containerd" and path != docker_root:
            # 只有目录确实不存在才跳过，断开的软链接和权限错误均阻断。
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
        entry = os.stat(path)
        if not stat.S_ISDIR(entry.st_mode):
            raise SystemExit(f"❌ 无效的存储目录 {path}")
        space = os.statvfs(path)
        if space.f_files <= 0 or not 0 <= space.f_favail <= space.f_files:
            raise SystemExit(f"❌ 无法确认 {path} 可用 inode")
        free = space.f_bavail * space.f_frsize
        needed = 10 if image_store and phase == "pull" else 3
        prev_free, prev_inodes, prev_needed = devices.get(entry.st_dev, (free, space.f_favail, needed))
        devices[entry.st_dev] = (min(free, prev_free), min(space.f_favail, prev_inodes),
                                 max(needed, prev_needed))

    for device, (free, inodes, needed) in devices.items():
        print(f"磁盘检查 {phase} 设备 {device} 剩余 {free / 2**30:.2f} GiB，{inodes} 个 inode")
        if free < needed * 2**30 or inodes < 50000:
            raise SystemExit(f"❌ 至少需要 {needed} GiB 和 50000 个可用 inode，中止部署")
except (OSError, ValueError, subprocess.SubprocessError) as error:
    raise SystemExit(f"❌ 存储探测失败（{type(error).__name__}），中止部署")
PY_CAPACITY
}
check_capacity pull

# 同账户迁移只有在宿主配置了明确切点后才生效。受限发布只能审计。
ACCOUNT_MODE_DIR="/root/trading_system/.deploy_tmp/account-mode-${COMMIT_SHA}"
# 每种模式均使用本次提交暂存的权限工具和唯一契约，不能退回宿主旧清单。
export DB_PERMISSION_ROOT="$ACCOUNT_MODE_DIR"
test -f "$DB_PERMISSION_ROOT/database_permissions.py"
test -f "$DB_PERMISSION_ROOT/permissions.json"
# 受限发布只审计，不重放全量迁移、不自动补权。
if [ "$DEPLOY_MODE" != "full" ]; then
  python3 "$DB_PERMISSION_ROOT/database_permissions.py" audit --manifest "$DB_PERMISSION_ROOT/permissions.json"
fi
CUTOVER_ENABLED=0
CUTOVER_CLASSIC_ACTIVE=0
# First classic full deployment follows the per-strategy restart and fill checks.
# A stopped writer must never be implicitly started by a blanket compose up in this window.
check_staged_classic_writers() {
  local service cutoff actual
  cutoff=$(sed -n 's/^BINANCE_CLASSIC_CUTOVER_MS=//p' .env)
  [[ "$cutoff" =~ ^[1-9][0-9]*$ ]] || return 1
  CLASSIC_ROLLOUT_DONE=".deploy_tmp/classic-rollout-${cutoff}.complete"
  if [ -f "$CLASSIC_ROLLOUT_DONE" ]; then return 0; fi
  for service in trading_system-btc_eth trading_system-btc_eth_aggressive trading_system-new_coin ai-tuner; do
    actual=$(docker exec "$service" printenv BINANCE_ACCOUNT_MODE BINANCE_CLASSIC_CUTOVER_MS) || return 1
    [ "$actual" = "$(printf 'classic\n%s' "$cutoff")" ] || return 1
  done
  if grep -Eq '^GRID_EXECUTOR_DEPLOY_ENABLED=(true|1)$' .env; then
    [ "$(docker exec trading_system-grid-executor printenv GRID_SUBACCOUNT_MODE)" = classic ] || return 1
  fi
}
# 两次都验证即将使用的字节，校验后不再按路径重新打开。
run_watchers() {
  python3 -I - "$@" <<'PY_WATCHERS'
import hashlib, io, json, sys, zipfile
from pathlib import Path
path, action = Path(sys.argv[1]), sys.argv[2]
if path.resolve() != path or not path.is_file() or path.stat().st_size > 8388608:
    raise SystemExit("宿主任务制品路径异常")
data = path.read_bytes()
if hashlib.sha256(data).hexdigest() != "__WATCHERS_SHA256__":
    raise SystemExit("宿主任务制品摘要不匹配")
if action not in ("--check", "--apply"):
    raise SystemExit("无效动作")
with zipfile.ZipFile(io.BytesIO(data)) as archive:
    ns = {"__name__": "verified_watchers"}
    exec(compile(archive.read("__main__.py"), str(path), "exec"), ns)
    print(json.dumps(ns["install"](archive, ns["HOST"], "all", action=="--apply"), ensure_ascii=False))
PY_WATCHERS
}
if grep -Eq '^BINANCE_CLASSIC_CUTOVER_MS=[1-9][0-9]*$' .env; then
  CUTOVER_ENABLED=1
  export HRS_RELEASE_SHA="$COMMIT_SHA"
  if grep -Eq '^BINANCE_ACCOUNT_MODE=classic$|^(BINANCE_USE_PM|USE_UNIFIED_ACCOUNT)=false$' .env; then
    CUTOVER_CLASSIC_ACTIVE=1
    if [ "$DEPLOY_MODE" = "full" ]; then
      check_staged_classic_writers || {
        echo "经典交易实例尚未逐个恢复到本切点，请先完成分批验收再运行完整发布"
        exit 1
      }
    fi
  fi
  if [ "$DEPLOY_MODE" = "full" ]; then
    run_watchers "$ACCOUNT_MODE_DIR/cutover-host-watchers.pyz" --check
  fi
elif grep -Eq '^BINANCE_ACCOUNT_MODE=classic$|^(BINANCE_USE_PM|USE_UNIFIED_ACCOUNT)=false$' .env; then
  echo "经典合约发布缺少有效的 BINANCE_CLASSIC_CUTOVER_MS"
  exit 1
fi

# RELEASE EFFECTS
if [ "$DEPLOY_MODE" = "xau-review" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || exit 2
  unset COMPOSE_FILE
  python3 ".deploy_tmp/xau-review-${COMMIT_SHA}/deploy_xau_review.py" \
    --sha "$COMMIT_SHA" --digests ".deploy_tmp/xau-review-${COMMIT_SHA}/images.json"
  exit $?
fi

# Scoped release exits before secrets, full cleanup, init SQL replay or broad up.
if [ "$DEPLOY_MODE" = "ledger-risk-remediation" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/ledger-risk-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_ledger_risk_release.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ "$DEPLOY_MODE" = "strategy-risk-successor" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/strategy-successor-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_strategy_successor.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ "$DEPLOY_MODE" = "strategy-risk-followup" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/risk-followup-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_risk_followup.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ "$DEPLOY_MODE" = "strategy-stop-followup" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/stop-followup-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_stop_followup.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ "$DEPLOY_MODE" = "ai-tuner-trial" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/ai-tuner-trial-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_ai_tuner_trial.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ "$DEPLOY_MODE" = "income-attribution" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/income-attribution-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_income_attribution_release.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ "$DEPLOY_MODE" = "grid-pm-oneway" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/grid-pm-oneway-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_grid_release.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ "$DEPLOY_MODE" = "seven-code-gaps" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/seven-code-gaps-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_seven_gaps_release.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ "$DEPLOY_MODE" = "dashboard-performance" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/dashboard-performance-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_dashboard_performance_release.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ "$DEPLOY_MODE" = "grid-subaccount-dashboard" ]; then
  [ "$FUNDING_DEPLOY_ACTION" = "keep" ] || { echo "funding rotation forbidden"; exit 2; }
  unset COMPOSE_FILE
  BUNDLE="/root/trading_system/.deploy_tmp/grid-subaccount-dashboard-${COMMIT_SHA}"
  python3 "$BUNDLE/scripts/scoped_grid_dashboard_release.py" --bundle "$BUNDLE" --sha "$COMMIT_SHA"
  exit $?
fi
if [ -f .deploy_tmp/ledger-risk-active.json ]; then
  echo "Active ledger/risk image pins require reviewed successor; generic deploy blocked"
  exit 2
fi

# Compose parses every service's env_file even in target-only deployment modes.
# Prepare the isolated funding writer secret before the first compose command.
mkdir -p .secrets
chmod 700 .secrets
FUNDING_SECRET_FILE=.secrets/ai_tuner_funding_schedule.env
if grep -q '^AI_TUNER_FUNDING_DB_PASSWORD=' "$FUNDING_SECRET_FILE" 2>/dev/null; then
  AI_TUNER_FUNDING_DB_PASSWORD=$(sed -n 's/^AI_TUNER_FUNDING_DB_PASSWORD=//p' "$FUNDING_SECRET_FILE" | tail -n 1)
  if ! grep -qx 'AI_TUNER_FUNDING_DB_USER=ai_tuner_funding_writer' "$FUNDING_SECRET_FILE"; then
    echo "❌ 资金费采集角色配置不匹配，中止部署"
    exit 1
  fi
else
  AI_TUNER_FUNDING_DB_PASSWORD=$(openssl rand -hex 32)
  printf 'AI_TUNER_FUNDING_DB_USER=ai_tuner_funding_writer\nAI_TUNER_FUNDING_DB_PASSWORD=%s\n' \
    "$AI_TUNER_FUNDING_DB_PASSWORD" > "$FUNDING_SECRET_FILE"
fi
if ! [[ "$AI_TUNER_FUNDING_DB_PASSWORD" =~ ^[0-9a-f]{64}$ ]]; then
  echo "❌ 资金费采集数据库密钥格式无效，中止部署"
  exit 1
fi
# A pre-existing env_file must not smuggle trading credentials or override DB
# routing. The only allowed keys are the dedicated writer identity and secret.
if [ "$(grep -c '^AI_TUNER_FUNDING_DB_USER=' "$FUNDING_SECRET_FILE")" -ne 1 ] || \
   [ "$(grep -c '^AI_TUNER_FUNDING_DB_PASSWORD=' "$FUNDING_SECRET_FILE")" -ne 1 ] || \
   grep -qvE '^(AI_TUNER_FUNDING_DB_USER|AI_TUNER_FUNDING_DB_PASSWORD)=' "$FUNDING_SECRET_FILE"; then
  echo "❌ 资金费采集密钥文件存在额外或重复配置，中止部署"
  exit 1
fi
chmod 600 "$FUNDING_SECRET_FILE"

# Never activate the profiled funding collector before its migration and ACL gate.
export COMPOSE_PROFILES=

# calibrated-first-create begin
# 一次性 changed-files 信号只用于首次创建新服务。此分支不得触碰
# 共用 trading-btc-eth:latest 的生产策略或既有影子容器。
if [ "$DEPLOY_MODE" = "calibrated-first-create" ]; then
  TARGET_SERVICE="mtcps-xau-calibrated-shadow"
  TARGET_CONTAINER="trading_system-mtcps-xau-calibrated-shadow"
  echo "📥 仅拉取 ${TARGET_SERVICE}..."
  docker compose pull mtcps-xau-calibrated-shadow
  check_capacity runtime
  echo "🔄 仅创建 ${TARGET_SERVICE}（不启动/重建依赖）..."
  docker compose up -d --no-deps mtcps-xau-calibrated-shadow

  TARGET_HEALTHY=0
  for i in $(seq 1 60); do
    state=$(docker inspect -f '{{.State.Status}}' "$TARGET_CONTAINER" 2>/dev/null || echo missing)
    health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$TARGET_CONTAINER" 2>/dev/null || echo missing)
    if [ "$state" = "running" ] && [ "$health" = "healthy" ]; then
      TARGET_HEALTHY=1
      break
    fi
    sleep 3
  done
  if [ "$TARGET_HEALTHY" -ne 1 ]; then
    echo "❌ ${TARGET_SERVICE} 在 180s 内未通过运行态就绪探针"
    docker compose logs --tail=100 "$TARGET_SERVICE" || true
    docker compose stop mtcps-xau-calibrated-shadow || true
    exit 1
  fi

  mkdir -p deploy_logs
  DEPLOY_TIME=$(date "+%Y-%m-%d %H:%M:%S")
  echo "[${DEPLOY_TIME}] DEPLOY_SUCCESS commit=${COMMIT_SHA} deploy_id=${DEPLOY_ID} mode=${DEPLOY_MODE}" \
    >> "deploy_logs/$(date '+%Y%m%d').log"
  echo "✅ calibrated 服务首次创建完成；既有共享镜像消费者未重建"
  exit 0
fi
# calibrated-first-create end

# execution-facts-first-create begin
# 收入事件主键迁移必须先完成；只拉取采集镜像并创建独立容器，
# 不触发正在运行的策略服务或其本地热修复镜像。
if [ "$DEPLOY_MODE" = "execution-facts-first-create" ]; then
  echo "📥 仅拉取执行事实采集镜像..."
  docker compose pull hrs-strategy
  check_capacity runtime
  echo "🔄 仅创建执行事实采集器..."
  docker compose up -d --no-deps execution-facts-collector
  TARGET_CONTAINER="trading_system-execution-facts"
  RUNNING=0
  for i in $(seq 1 30); do
    state=$(docker inspect -f '{{.State.Status}}' "$TARGET_CONTAINER" 2>/dev/null || echo missing)
    if [ "$state" = "running" ]; then
      RUNNING=1
      break
    fi
    sleep 2
  done
  if [ "$RUNNING" -ne 1 ]; then
    docker compose logs --tail=100 execution-facts-collector || true
    exit 1
  fi
  mkdir -p deploy_logs
  DEPLOY_TIME=$(date "+%Y-%m-%d %H:%M:%S")
  echo "[${DEPLOY_TIME}] DEPLOY_SUCCESS commit=${COMMIT_SHA} deploy_id=${DEPLOY_ID} mode=${DEPLOY_MODE}" \
    >> "deploy_logs/$(date '+%Y%m%d').log"
  echo "✅ 执行事实采集器已创建；现有策略容器未更新"
  exit 0
fi
# execution-facts-first-create end

# allocation-reconcile begin
# Reconcile the live strategy and AI Tuner hotfixes without touching other services.
if [ "$DEPLOY_MODE" = "allocation-reconcile" ]; then
  OVERRIDE=docker-compose.override.yml
  if [ ! -f "$OVERRIDE" ]; then
    echo "❌ 生产热修复覆盖配置不存在，停止定向部署"
    exit 1
  fi
  python3 - <<'PY'
from pathlib import Path

expected = """services:
  hrs-strategy:
    image: allocation-fix:hrs-20261102
  btc-eth-strategy:
    image: allocation-fix:btc-20261102c
  btc-eth-aggressive-strategy:
    image: allocation-fix:aggr-20261102j
  new-coin-strategy:
    image: allocation-fix:nc-20261102
  ai-tuner:
    image: allocation-fix:tuner-health-bfc9ed4-20261102
"""
actual = Path("docker-compose.override.yml").read_text()
if actual.strip() != expected.strip():
    raise SystemExit("❌ 生产镜像覆盖配置与审核时不一致，停止定向部署")
PY
  OVERRIDE_SHA=$(sha256sum "$OVERRIDE" | awk '{print $1}')
  cp "$OVERRIDE" "${OVERRIDE}.pre_reconcile_${DEPLOY_ID}"
  bash scripts/archive_container_logs.sh "log_archive/pre_allocation_reconcile_${DEPLOY_ID}"
  SERVICES="hrs-strategy btc-eth-strategy btc-eth-aggressive-strategy new-coin-strategy grid-strategy ai-tuner"
  mkdir -p .deploy_tmp
  ROLLBACK_FILE=".deploy_tmp/allocation_rollback_${DEPLOY_ID}.yml"
  echo 'services:' > "$ROLLBACK_FILE"
  for spec in \
    "hrs-strategy:trading_system-hrs" \
    "btc-eth-strategy:trading_system-btc_eth" \
    "btc-eth-aggressive-strategy:trading_system-btc_eth_aggressive" \
    "new-coin-strategy:trading_system-new_coin" \
    "grid-strategy:trading_system-grid" \
    "ai-tuner:ai-tuner"; do
    service=${spec%%:*}
    container=${spec#*:}
    old_image=$(docker inspect -f '{{.Image}}' "$container")
    test -n "$old_image"
    rollback_tag="allocation-rollback:${service}-${DEPLOY_ID}"
    docker image tag "$old_image" "$rollback_tag"
    printf '  %s:\n    image: %s\n' "$service" "$rollback_tag" >> "$ROLLBACK_FILE"
  done
  docker compose pull $SERVICES
  check_capacity runtime
  ROLLBACK_REQUIRED=1
  allocation_rollback() {
    rc=$1
    trap - EXIT
    if [ "$ROLLBACK_REQUIRED" = "1" ]; then
      echo "⚠️ 定向部署未完成，恢复全部六个服务的部署前镜像"
      if docker compose -f docker-compose.yml -f docker-compose.logging.yml -f "$ROLLBACK_FILE" \
          up -d --no-deps $SERVICES; then
        for spec in \
          "hrs-strategy:trading_system-hrs" \
          "btc-eth-strategy:trading_system-btc_eth" \
          "btc-eth-aggressive-strategy:trading_system-btc_eth_aggressive" \
          "new-coin-strategy:trading_system-new_coin" \
          "grid-strategy:trading_system-grid" \
          "ai-tuner:ai-tuner"; do
          service=${spec%%:*}
          container=${spec#*:}
          restored=0
          for i in $(seq 1 30); do
            state=$(docker inspect -f '{{.State.Status}}' "$container" 2>/dev/null || true)
            health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container" 2>/dev/null || true)
            image=$(docker inspect -f '{{.Config.Image}}' "$container" 2>/dev/null || true)
            if [ "$state" = "running" ] && [ "$health" = "healthy" ] && \
               [ "$image" = "allocation-rollback:${service}-${DEPLOY_ID}" ]; then
              restored=1
              break
            fi
            sleep 3
          done
          if [ "$restored" -ne 1 ]; then
            echo "❌ ${container} 回滚后镜像或健康状态未恢复，需人工检查 ${ROLLBACK_FILE}"
          fi
        done
      else
        echo "❌ 自动回滚失败，需按 ${ROLLBACK_FILE} 手动恢复"
      fi
    fi
    exit "$rc"
  }
  trap 'allocation_rollback $?' EXIT
  docker compose up -d --no-deps $SERVICES
  for spec in \
    "trading_system-hrs:trading-hrs" \
    "trading_system-btc_eth:trading-btc-eth" \
    "trading_system-btc_eth_aggressive:trading-btc-eth-aggr" \
    "trading_system-new_coin:trading-new-coin" \
    "trading_system-grid:trading-grid" \
    "ai-tuner:trading-ai-tuner"; do
    container=${spec%%:*}
    image=${spec#*:}
    ready=0
    for i in $(seq 1 60); do
      state=$(docker inspect -f '{{.State.Status}}' "$container" 2>/dev/null || true)
      health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container" 2>/dev/null || true)
      actual_image=$(docker inspect -f '{{.Config.Image}}' "$container" 2>/dev/null || true)
      if [ "$state" = "running" ] && [ "$health" = "healthy" ] && \
         [ "$actual_image" = "ghcr.io/bearflower/${image}:latest" ]; then
        ready=1
        break
      fi
      sleep 3
    done
    if [ "$ready" -ne 1 ]; then
      echo "❌ ${container} 未以目标镜像进入健康状态"
      exit 1
    fi
    if [ "$container" != "ai-tuner" ]; then
      docker exec "$container" python -c \
        'import os; from shared.trade_logger import TradeLogger; expected=os.environ.get("TRADE_ACCOUNT_ID"); assert expected and TradeLogger(None, "deploy_probe").account_id == expected'
    fi
  done
  if [ "$(sha256sum "$OVERRIDE" | awk '{print $1}')" != "$OVERRIDE_SHA" ]; then
    echo "❌ 部署期间覆盖配置发生变化，停止修改"
    exit 1
  fi
  cat > "${OVERRIDE}.next_${DEPLOY_ID}" <<'EOF'
services: {}
EOF
  mv "${OVERRIDE}.next_${DEPLOY_ID}" "$OVERRIDE"
  ROLLBACK_REQUIRED=0
  trap - EXIT
  mkdir -p deploy_logs
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] DEPLOY_SUCCESS commit=${COMMIT_SHA} deploy_id=${DEPLOY_ID} mode=${DEPLOY_MODE}" \
    >> "deploy_logs/$(date '+%Y%m%d').log"
  echo "✅ 五个实盘策略及 AI Tuner 热修复已归并"
  exit 0
fi
# allocation-reconcile end

# Remaining local allocation-fix images must be reconciled before a full
# deployment can safely replace the production runtime.
if [ "$DEPLOY_MODE" = "full" ] && grep -q "allocation-fix:" docker-compose.override.yml 2>/dev/null; then
  echo "❌ 仍有未归并的生产热修复镜像，拒绝全量部署"
  exit 1
fi

# Dedicated persistent monitor alert state lives in this service's existing
# bind mount. Provision it for the image's non-root UID before any collector
# start; otherwise a restart could bypass the 15-minute alert cooldown.
mkdir -p logs/ai_tuner_funding_schedule
chown 1000:1000 logs/ai_tuner_funding_schedule
chmod 700 logs/ai_tuner_funding_schedule

stop_funding_collector_if_running() {
  # 仅按已核对的完整容器 ID 操作，避免同名替换或其他项目被误停。
  local current cid status
  current=$(owned_funding_identity) || return 1
  if [ "${CHECK_ROTATE_IDENTITY:-0}" = 1 ] && [ "$current" != "$FUNDING_IDENTITY_BEFORE" ]; then
    echo "❌ 拉取期间采集器身份或状态变化，中止轮换"
    return 1
  fi
  [ -n "$current" ] || return 0
  cid=${current%%|*}
  docker stop "$cid" >/dev/null || return 1
  status=$(docker inspect -f '{{.State.Status}}' "$cid") || return 1
  [ "$status" = exited ] || [ "$status" = created ] || return 1
}
owned_funding_identity() {
  local listed identity cid started image state health project service
  listed=$(docker ps -aq --no-trunc --filter 'name=^/ai-tuner-funding-schedule$') || return 1
  [ -n "$listed" ] || return 0
  [[ "$listed" =~ ^[a-f0-9]{64}$ ]] || return 1
  identity=$(funding_collector_identity) || return 1
  IFS='|' read -r cid started image state health project service <<< "$identity"
  if [ "$cid" != "$listed" ] || [ "$project" != trading_system ] || \
     [ "$service" != ai-tuner-funding-schedule ] || [ -z "$image" ] || [ -z "$state" ]; then
    echo "❌ 无法核实资金费采集器归属" >&2
    return 1
  fi
  printf '%s' "$identity"
}
funding_collector_identity() {
  docker inspect -f '{{.Id}}|{{.State.StartedAt}}|{{.Image}}|{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}|{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}' ai-tuner-funding-schedule
}

FUNDING_IDENTITY_BEFORE=""
if [ "$FUNDING_DEPLOY_ACTION" = "keep" ]; then
  FUNDING_IDENTITY_BEFORE=$(funding_collector_identity) || {
    echo "❌ 资金费采集器不存在，不能保留；需安全轮换部署"
    exit 1
  }
  IFS='|' read -r FUNDING_ID FUNDING_STARTED FUNDING_IMAGE FUNDING_STATUS FUNDING_HEALTH FUNDING_PROJECT FUNDING_SERVICE <<< "$FUNDING_IDENTITY_BEFORE"
  if [ -z "$FUNDING_ID" ] || [ -z "$FUNDING_STARTED" ] || [ -z "$FUNDING_IMAGE" ] || \
     [ "$FUNDING_STATUS" != "running" ] || [ "$FUNDING_HEALTH" != "healthy" ] || \
     [ "$FUNDING_PROJECT" != "trading_system" ] || [ "$FUNDING_SERVICE" != "ai-tuner-funding-schedule" ]; then
    echo "❌ 资金费采集器身份或健康不符，拒绝保留路径"
    exit 1
  fi
  echo "✅ 保留资金费采集器 id=${FUNDING_ID} started=${FUNDING_STARTED} image=${FUNDING_IMAGE}"
elif [ "$FUNDING_DEPLOY_ACTION" = "rotate" ]; then
  # Sensitive changes: stop before migration/password/ACL gate. Missing slots
  # remain factual gaps and must never be backfilled.
  FUNDING_IDENTITY_BEFORE=$(owned_funding_identity) || exit 1
  echo "🔄 安全轮换资金费采集器 before=${FUNDING_IDENTITY_BEFORE:-absent}"
else
  echo "❌ 非法资金费采集器部署动作"
  exit 1
fi

# 1.5 磁盘预检查已在入口完成，全量部署在归档后、拉取前复查。
# 任何 up/recreate 前归档 json-file 容器及当前 grid-realtime journald 日志。
# 即使本轮只更新一项，也保护并行部署后新产生的旧容器日志。
bash scripts/archive_container_logs.sh "log_archive/pre_up_$(date '+%Y%m%d_%H%M%S')_${DEPLOY_ID}"

# 2. 拉取有新版本的镜像（compose pull 自动对比 registry 标签）
# AI Tuner 快照写入使用独立最小权限角色。密钥只生成并保存在服务器 .env，
# 不进入 Git、Actions 日志或镜像。hex 字符集也避免后续 SQL/Compose 转义歧义。
mkdir -p .secrets
chmod 700 .secrets
SNAPSHOT_SECRET_FILE=.secrets/ai_tuner_snapshot.env
MIGRATION_ADMIN_SECRET_FILE=.secrets/trading_migration_admin_password
if grep -q '^AI_TUNER_SNAPSHOT_DB_PASSWORD=' "$SNAPSHOT_SECRET_FILE" 2>/dev/null; then
  AI_TUNER_SNAPSHOT_DB_PASSWORD=$(sed -n 's/^AI_TUNER_SNAPSHOT_DB_PASSWORD=//p' "$SNAPSHOT_SECRET_FILE" | tail -n 1)
else
  AI_TUNER_SNAPSHOT_DB_PASSWORD=$(openssl rand -hex 32)
  printf 'AI_TUNER_SNAPSHOT_DB_USER=ai_tuner_snapshot_writer\nAI_TUNER_SNAPSHOT_DB_PASSWORD=%s\n' \
    "$AI_TUNER_SNAPSHOT_DB_PASSWORD" > "$SNAPSHOT_SECRET_FILE"
fi
if [ -z "$AI_TUNER_SNAPSHOT_DB_PASSWORD" ]; then
  echo "❌ AI_TUNER_SNAPSHOT_DB_PASSWORD 为空，中止部署"
  exit 1
fi
chmod 600 "$SNAPSHOT_SECRET_FILE"

if [ -s "$MIGRATION_ADMIN_SECRET_FILE" ]; then
  TRADING_MIGRATION_ADMIN_PASSWORD=$(tr -d '\r\n' < "$MIGRATION_ADMIN_SECRET_FILE")
else
  TRADING_MIGRATION_ADMIN_PASSWORD=$(openssl rand -hex 32)
  printf '%s\n' "$TRADING_MIGRATION_ADMIN_PASSWORD" > "$MIGRATION_ADMIN_SECRET_FILE"
fi
if [ -z "$TRADING_MIGRATION_ADMIN_PASSWORD" ]; then
  echo "❌ TRADING_MIGRATION_ADMIN_PASSWORD 为空，中止部署"
  exit 1
fi
chmod 600 "$MIGRATION_ADMIN_SECRET_FILE"

check_capacity pull
echo "📥 docker compose pull..."
docker compose pull
check_capacity runtime

# 从本次实际拉取的 HRS 镜像派生发布版本并覆盖 HRS_RELEASE_SHA。
# 背景：CI 增量构建只重建变更目录的镜像；纯 .github/scripts 改动不触发 HRS 镜像重建，
#       GHCR 仍是上一次构建的版本。若 HRS_RELEASE_SHA 仍取 COMMIT_SHA（当前提交），
#       HRS 容器启动时会因「镜像内构建版本 != 部署提交版本」不一致而 crash-loop。
# 优先级：org.opencontainers.image.revision label（buildx 原生）
#       → 镜像内 /app/VERSION 的 GIT_SHA（通用回退）
# 非 full 发布（scoped）不执行本段——那些路径在 L146 前已 exit，不会走到这里。
HRS_IMAGE_REV=$(docker image inspect ghcr.io/bearflower/trading-hrs:latest \
  --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' 2>/dev/null) || exit 1
if [ -z "$HRS_IMAGE_REV" ]; then
  HRS_VERSION=$(docker run --rm --entrypoint cat ghcr.io/bearflower/trading-hrs:latest /app/VERSION 2>/dev/null) || exit 1
  HRS_IMAGE_REV=$(awk '/^GIT_SHA=/{count++; sha=substr($0,9)} END{if(count!=1) exit 1; print sha}' <<< "$HRS_VERSION") || exit 1
fi
# 只投影内建版本字段，禁止输出其他环境项。允许未重建镜像使用旧的合法 SHA。
HRS_BUILTIN=$(docker image inspect ghcr.io/bearflower/trading-hrs:latest \
  --format '{{range .Config.Env}}{{if eq (index (split . "=") 0) "HRS_IMAGE_REVISION"}}{{println .}}{{end}}{{end}}') || exit 1
if ! [[ "$HRS_IMAGE_REV" =~ ^[a-f0-9]{40}$ ]] || \
   [ "$HRS_BUILTIN" != "HRS_IMAGE_REVISION=$HRS_IMAGE_REV" ]; then
  echo "❌ HRS 镜像版本格式或内建版本不一致，中止部署"
  exit 1
fi
if [ "$HRS_IMAGE_REV" != "$COMMIT_SHA" ]; then
  echo "ℹ️  HRS 镜像构建版本 ${HRS_IMAGE_REV:0:12}... 与部署提交 ${COMMIT_SHA:0:12}... 不同（CI 未重建 HRS 镜像），按镜像版本覆盖 HRS_RELEASE_SHA"
else
  echo "✅ HRS 镜像构建版本与部署提交一致"
fi
export HRS_RELEASE_SHA="$HRS_IMAGE_REV"

# 四策略切换：HRS 主策略、HRS 验收观察与旧快照守护均已退役，部署前按标签核实并移除。
retire_retired_service() {
  local service="$1" container="$2" info project label_service
  if ! docker ps -a --format '{{.Names}}' | grep -Fxq "$container"; then
    return 0
  fi
  info=$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}' "$container") || {
    echo "❌ 无法读取退役容器标签: $container"
    exit 1
  }
  IFS='|' read -r project label_service <<< "$info"
  if [ "$project" != "trading_system" ] || [ "$label_service" != "$service" ]; then
    echo "❌ 退役容器归属不符，拒绝删除: $container project=$project service=$label_service"
    exit 1
  fi
  echo "🛑 退役服务: $service ($container)"
  docker stop "$container" >/dev/null 2>&1 || true
  docker rm -f "$container" >/dev/null || {
    echo "❌ 退役容器删除失败: $container"
    exit 1
  }
}
for retired_spec in \
  "hrs-strategy:trading_system-hrs" \
  "hrs-acceptance-reporter:trading_system-hrs-acceptance" \
  "ai-tuner-snapshot:ai-tuner-snapshot"; do
  retire_retired_service "${retired_spec%%:*}" "${retired_spec#*:}"
done

# 同名外部容器不能自动删除。先核对完整 ID，任何清单读取失败都在停服前退出。
PROJECT_IDS=$(docker compose ps -a -q) || exit 1
ALL_CONTAINERS=$(docker ps -a --no-trunc --format '{{.ID}} {{.Names}}') || exit 1
RESIDUAL_CANDIDATES="trading_system-postgres trading_system-hrs trading_system-btc_eth \
  trading_system-btc_eth_aggressive trading_system-new_coin trading_system-grid \
  trading_system-grid-realtime trading_system-aggtrade-collector \
  trading_system-user-data-stream \
  trading_system-mtcps-xau-shadow trading_system-mtcps-xau-calibrated-shadow \
  ai-tuner trading_system-kline trading_system-kline-monitor data-backend dashboard-api"
while read -r cid name; do
  [ -n "$cid" ] || continue
  [[ "$cid" =~ ^[a-f0-9]{64}$ && -n "$name" ]] || exit 1
  for candidate in $RESIDUAL_CANDIDATES; do
    [ "$name" = "$candidate" ] || continue
    if ! grep -Fxq "$cid" <<< "$PROJECT_IDS"; then
      echo "❌ 同名容器不在当前 Compose 项目中，保留容器并中止部署: $candidate"
      exit 1
    fi
  done
done <<< "$ALL_CONTAINERS"

# 镜像及运行余量确认后才进入停服窗口，仍须先于迁移及数据库权限变更。
if [ "$FUNDING_DEPLOY_ACTION" = "rotate" ]; then
  CHECK_ROTATE_IDENTITY=1
  FUNDING_STOPPED_AT=$(date -u '+%Y-%m-%dT%H:%M:%SZ')
  stop_funding_collector_if_running
  CHECK_ROTATE_IDENTITY=0
fi

# ========== step 3.5：grid_realtime 一次性 schema 迁移 ==========
# 为什么必须在 up -d 之前：
#   - grid-realtime 业务进程启动只 check_schema（不建表），缺表直接抛错 → crash-loop
#   - grid-strategy 出口的 _init_export 只在构造时校验一次 schema，失败即永久停用
#     （只 warning 不重试）→ 若此时表未建好，出口交接会一直不可用直到下次重启
# 迁移命令幂等：ensure_schema 全 CREATE ... IF NOT EXISTS + 版本更新
# 卷：与 grid-strategy / grid-realtime 共用 ./data/grid:/app/data
# --no-deps：不拉起 depends_on（迁移不依赖任何在跑服务）
# 注：grid 服务处于维护禁用态（profile maintenance-disabled-97 + entrypoint /bin/false +
# /app/data 只读挂载）时，compose run 无法写入 sqlite，且迁移也未进入执行；改用同镜像
# 一次性容器以读写挂载执行幂等迁移，不改变禁用态。维护禁用解除后仍走原 compose run。
GRID_DISABLED=0
if ! docker compose config --services 2>/dev/null | grep -qx 'grid-strategy'; then
  GRID_DISABLED=1
fi
GRID_IMAGE="${REGISTRY:-ghcr.io}/${IMAGE_OWNER:-bearflower}/trading-grid:latest"
if [ "$GRID_DISABLED" = 1 ]; then
  echo "📥 拉取 ${GRID_IMAGE}（维护禁用态，确保一次性迁移使用本次发布镜像）..."
  docker pull "$GRID_IMAGE"
  echo "🗄️  grid_realtime schema 迁移（一次性，维护禁用态读写挂载）..."
  docker run --rm --entrypoint python --env-file .env \
    -v "$(pwd)/data/grid:/app/data:rw" -w /app "$GRID_IMAGE" \
    -m strategies.grid.realtime.reference_store \
    --db-path /app/data/grid_realtime.sqlite3
  # The grid signal producer opens this journal during startup when its handoff
  # path is configured. Initialize it before any grid container is recreated.
  GRID_HANDOFF_DB=$(sed -n 's/^GRID_EXECUTION_DB=//p' .env | tail -n 1)
  GRID_HANDOFF_DB=${GRID_HANDOFF_DB:-/app/data/grid_execution.sqlite3}
  echo "🗄️  grid_execution schema 迁移（一次性，维护禁用态读写挂载）..."
  docker run --rm --entrypoint sh --env-file .env \
    -e GRID_EXECUTION_HANDOFF_DB="$GRID_HANDOFF_DB" \
    -v "$(pwd)/data/grid:/app/data:rw" -w /app "$GRID_IMAGE" \
    -ec 'exec python -m strategies.grid.execution.store --db-path "$GRID_EXECUTION_HANDOFF_DB"'
else
  echo "🗄️  grid_realtime schema 迁移（一次性）..."
  docker compose run -T --rm --no-deps --entrypoint python grid-realtime \
    -m strategies.grid.realtime.reference_store \
    --db-path /app/data/grid_realtime.sqlite3
  # The grid signal producer opens this journal during startup when its handoff
  # path is configured. Initialize it before any grid container is recreated.
  echo "🗄️  grid_execution schema 迁移（一次性）..."
  docker compose run -T --rm --no-deps --entrypoint sh grid-strategy \
    -ec 'exec python -m strategies.grid.execution.store --db-path "$GRID_EXECUTION_HANDOFF_DB"'
fi

activate_full_services() {
# 4. 只更新镜像变了的容器（compose up -d 自动检测）
# Docker Compose 重建失败可能留下形如「旧容器 ID_服务名」的 Created 容器。
# 仅在正式容器仍运行且健康、残留已超过 5 分钟时清理；否则停止部署。
python3 scripts/cleanup_compose_created.py
# 保留路径不得用 --remove-orphans 清理未启用 profile 的采集器。
echo "🔄 docker compose up -d..."
GRID_COMPOSE_PROFILE=()
GRID_EXTRA_HEALTH=""
if grep -Eq '^GRID_EXECUTOR_DEPLOY_ENABLED=(true|1)$' .env; then
  GRID_COMPOSE_PROFILE=(--profile grid-executor)
  GRID_EXTRA_HEALTH="trading_system-grid-executor"
fi
if [ "$FUNDING_DEPLOY_ACTION" = "keep" ]; then
  # Keep the database container stable too. A floating postgres:15-alpine
  # digest change could otherwise interrupt collection without changing the
  # collector's own ID/start time. Do not start dependencies implicitly.
  KEEP_SERVICE_LIST=$(docker compose "${GRID_COMPOSE_PROFILE[@]}" config --services) || {
    echo "❌ Compose 服务清单不可用，拒绝保留路径"
    exit 1
  }
  KEEP_SERVICES=()
  while IFS= read -r service; do
    case "$service" in
      postgres|ai-tuner-funding-schedule) ;;
      *) KEEP_SERVICES+=("$service") ;;
    esac
  done <<< "$KEEP_SERVICE_LIST"
  if [ "${#KEEP_SERVICES[@]}" -eq 0 ]; then
    echo "❌ 无可安全更新的服务，拒绝保留路径"
    exit 1
  fi
  docker compose "${GRID_COMPOSE_PROFILE[@]}" --parallel 1 up -d --no-deps "${KEEP_SERVICES[@]}"
else
  docker compose "${GRID_COMPOSE_PROFILE[@]}" --parallel 1 up -d --remove-orphans
fi
}
# 所有 full 发布均先准备数据库；业务容器必须等待全部迁移及权限门禁通过。
# keep 路径保持数据库和资金费采集器身份不变。
if [ "$FUNDING_DEPLOY_ACTION" != "keep" ]; then
  docker compose up -d --no-deps postgres
fi

# ========== step 4.5：执行数据库 init-scripts（幂等）==========
# 背景：postgres 官方镜像 entrypoint 仅在 PGDATA 首次为空时自动执行
#       /docker-entrypoint-initdb.d/ 脚本。生产 volume 已持久化，
#       entrypoint 不会再触发 → 新增 SQL 脚本无法自动生效。
#       解决：数据库就绪后、业务服务激活前显式 exec 跑一遍（脚本幂等）。
# 前置：暂存清单已经在事务锁内校验并安装到
#       /root/trading_system/database/postgres/init-scripts/，
#       compose volume 自动挂载到容器内 /docker-entrypoint-initdb.d/
echo "🗄️  数据库 init-scripts 执行..."

# 4.5.1 等 postgres 就绪（最多 120s，超时让 set -e 炸掉整个部署）
echo "   等待 postgres 就绪..."
PG_READY=0
for i in $(seq 1 60); do
  if docker exec trading_system-postgres pg_isready \
        -U trading_user -d trading_platform -h localhost >/dev/null 2>&1; then
    PG_READY=1
    break
  fi
  sleep 2
done
if [ "$PG_READY" -ne 1 ]; then
  echo "❌ postgres 在 120s 内未就绪，中止部署！"
  exit 1
fi
echo "   ✅ postgres 就绪"

# 首次迁移时，旧 trading_user 仍是初始化超级用户，由它创建独立迁移管理员；
# 后续部署只使用 migration admin。密码仅保存在服务器 .env，不注入业务容器。
MIGRATION_ADMIN_EXISTS=$(docker exec trading_system-postgres \
  psql -U trading_user -d trading_platform -tAc \
    "SELECT 1 FROM pg_roles WHERE rolname='trading_migration_admin'" | tr -d '[:space:]')
if [ "$MIGRATION_ADMIN_EXISTS" != "1" ]; then
  docker exec trading_system-postgres \
    psql --set ON_ERROR_STOP=on -U trading_user -d trading_platform \
      -c "CREATE ROLE trading_migration_admin LOGIN SUPERUSER" >/dev/null
fi
printf '%s\n' \
  "ALTER ROLE trading_migration_admin LOGIN SUPERUSER PASSWORD :'migration_password';" \
  | docker exec -i trading_system-postgres \
      psql --set ON_ERROR_STOP=on \
        --set migration_password="$TRADING_MIGRATION_ADMIN_PASSWORD" \
        -U trading_migration_admin -d trading_platform \
      >/dev/null

ROLE_MIGRATION_REQUIRED=$(docker exec trading_system-postgres \
  psql -U trading_migration_admin -d trading_platform -tAc \
    "SELECT ((SELECT rolsuper FROM pg_roles WHERE rolname='trading_user') OR (SELECT pg_get_userbyid(datdba)='trading_user' FROM pg_database WHERE datname='trading_platform'))::int" \
  | tr -d '[:space:]')
if [ "$ROLE_MIGRATION_REQUIRED" = "1" ]; then
  # 首次权限迁移前保留数据库和全局角色双份备份，供人工回滚核验。
  ROLE_MIGRATION_BACKUP="$(date '+%Y%m%d_%H%M%S')"
  mkdir -p database/postgres/backups
  docker exec trading_system-postgres \
    pg_dump -U trading_migration_admin -d trading_platform -Fc \
    > "database/postgres/backups/pre_role_migration_${ROLE_MIGRATION_BACKUP}.dump"
  docker exec trading_system-postgres \
    pg_dumpall -U trading_migration_admin --globals-only \
    > "database/postgres/backups/pre_role_migration_globals_${ROLE_MIGRATION_BACKUP}.sql"
  test -s "database/postgres/backups/pre_role_migration_${ROLE_MIGRATION_BACKUP}.dump"
  test -s "database/postgres/backups/pre_role_migration_globals_${ROLE_MIGRATION_BACKUP}.sql"
fi

# 4.5.2 按文件名数字前缀顺序执行 /docker-entrypoint-initdb.d/*.sql
#       sort 保证 01→02→…→09 顺序，脚本内部 IF NOT EXISTS 全幂等
SQL_GLOB=$(docker exec trading_system-postgres \
  sh -c 'ls -1 /docker-entrypoint-initdb.d/*.sql 2>/dev/null | sort')
if [ -z "$SQL_GLOB" ]; then
  echo "   ⏭️  容器内无 SQL 脚本，跳过"
else
  echo "   发现 SQL 脚本："
  docker exec trading_system-postgres \
    sh -c 'ls -1 /docker-entrypoint-initdb.d/*.sql 2>/dev/null | sort | sed "s|^|     |"'
  echo "   开始执行..."
  while IFS= read -r sql_path; do
    [ -z "$sql_path" ] && continue
    sql_name=$(basename "$sql_path")
    echo "     ▶ 执行 $sql_name ..."
    # --set ON_ERROR_STOP=on：让 psql 遇到 SQL ERROR 级错误（如 CREATE INDEX 缺 IF NOT EXISTS 时的 duplicate）
    # 立即返回非零 exit code → set -e 中断远程脚本 → deploy job 报红，防止错误静默吞没
    # 仅吞 stdout（CREATE TABLE/CREATE INDEX 输出），stderr 透传到 Actions 日志便于报错时定位
    docker exec trading_system-postgres \
      psql --set ON_ERROR_STOP=on \
        -U trading_migration_admin -d trading_platform -f "$sql_path" \
      >/dev/null
    echo "     ✅ $sql_name 完成"
  done <<< "$SQL_GLOB"
fi
# init SQL 只创建 LOGIN 角色、不内嵌凭据；此处从服务器本地 secret 设置密码。
# 密码为 openssl 生成的 hex，使用 psql 变量 quote_literal，避免拼接 SQL。
printf '%s\n' \
  "ALTER ROLE ai_tuner_snapshot_writer LOGIN PASSWORD :'snapshot_password';" \
  | docker exec -i trading_system-postgres \
      psql --set ON_ERROR_STOP=on \
        --set snapshot_password="$AI_TUNER_SNAPSHOT_DB_PASSWORD" \
        -U trading_migration_admin -d trading_platform \
      >/dev/null
printf '%s\n' \
  "ALTER ROLE ai_tuner_funding_writer LOGIN PASSWORD :'funding_password';" \
  | docker exec -i trading_system-postgres \
      psql --set ON_ERROR_STOP=on \
        --set funding_password="$AI_TUNER_FUNDING_DB_PASSWORD" \
        -U trading_migration_admin -d trading_platform \
      >/dev/null
# 切断业务运行时的超级用户/数据库 owner 能力，使上面的 REVOKE 真正生效。
ROLE_MIGRATION_APPLIED=0
rollback_role_migration() {
  rc=$?
  trap - ERR
  set +e
  stop_funding_collector_if_running || echo "❌ 资金费采集器停止失败，需人工立即隔离"
  if [ "$ROLE_MIGRATION_REQUIRED" = "1" ] && [ "$ROLE_MIGRATION_APPLIED" = "1" ]; then
    echo "⚠️ 权限迁移后门禁失败，恢复 trading_user 原权限和数据库 owner"
    docker exec trading_system-postgres \
      psql -U trading_migration_admin -d trading_platform \
        -c "ALTER DATABASE trading_platform OWNER TO trading_user" \
        -c "ALTER ROLE trading_user SUPERUSER CREATEDB CREATEROLE REPLICATION" \
        >/dev/null
  fi
  docker compose ps
  exit "$rc"
}
trap rollback_role_migration ERR
if [ "$ROLE_MIGRATION_REQUIRED" = "1" ]; then
  ROLE_MIGRATION_APPLIED=1
  docker exec trading_system-postgres \
    psql --set ON_ERROR_STOP=on \
      -U trading_migration_admin -d trading_platform \
      -c "ALTER DATABASE trading_platform OWNER TO trading_migration_admin" \
      -c "ALTER ROLE trading_user NOSUPERUSER NOCREATEROLE NOCREATEDB NOREPLICATION" \
      -c "GRANT CONNECT, TEMPORARY ON DATABASE trading_platform TO trading_user" \
      -c "GRANT USAGE, CREATE ON SCHEMA public TO trading_user" \
      >/dev/null
fi
PERMISSION_BOUNDARY_OK=$(docker exec trading_system-postgres \
  psql -U trading_migration_admin -d trading_platform -tAc \
    "SELECT (NOT (SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication FROM pg_roles WHERE rolname='trading_user') AND (SELECT pg_get_userbyid(datdba)='trading_migration_admin' FROM pg_database WHERE datname='trading_platform') AND has_table_privilege('trading_user','public.ai_tuner_market_snapshots','SELECT') AND has_table_privilege('trading_user','public.ai_tuner_universe_snapshots','SELECT') AND has_table_privilege('trading_user','public.ai_tuner_universe_scan_runs','SELECT') AND NOT has_table_privilege('trading_user','public.ai_tuner_market_snapshots','INSERT') AND NOT has_table_privilege('trading_user','public.ai_tuner_market_snapshots','UPDATE') AND NOT has_table_privilege('trading_user','public.ai_tuner_market_snapshots','DELETE') AND NOT has_table_privilege('trading_user','public.ai_tuner_market_snapshots','TRUNCATE') AND NOT has_table_privilege('trading_user','public.ai_tuner_universe_snapshots','INSERT') AND NOT has_table_privilege('trading_user','public.ai_tuner_universe_snapshots','UPDATE') AND NOT has_table_privilege('trading_user','public.ai_tuner_universe_snapshots','DELETE') AND NOT has_table_privilege('trading_user','public.ai_tuner_universe_snapshots','TRUNCATE') AND NOT has_table_privilege('trading_user','public.ai_tuner_universe_scan_runs','INSERT') AND NOT has_table_privilege('trading_user','public.ai_tuner_universe_scan_runs','UPDATE') AND NOT has_table_privilege('trading_user','public.ai_tuner_universe_scan_runs','DELETE') AND NOT has_table_privilege('trading_user','public.ai_tuner_universe_scan_runs','TRUNCATE') AND has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_market_snapshots','SELECT') AND has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_market_snapshots','INSERT') AND has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_market_snapshots','UPDATE') AND NOT has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_market_snapshots','DELETE') AND has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_universe_snapshots','SELECT') AND has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_universe_snapshots','INSERT') AND NOT has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_universe_snapshots','DELETE') AND has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_universe_scan_runs','SELECT') AND has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_universe_scan_runs','INSERT') AND NOT has_table_privilege('ai_tuner_snapshot_writer','public.ai_tuner_universe_scan_runs','DELETE'))::int" \
  | tr -d '[:space:]')
if [ "$PERMISSION_BOUNDARY_OK" != "1" ]; then
  echo "❌ AI Tuner 快照权限边界验证失败，中止部署"
  false
fi
# A prospective public-data collector must have no trading or parameter-write
# surface, even through an inherited role or PUBLIC table grant.
FUNDING_PERMISSION_BOUNDARY_OK=$(docker exec trading_system-postgres \
  psql --set ON_ERROR_STOP=on -U trading_migration_admin -d trading_platform -tAc \
    "SELECT (
      EXISTS (SELECT 1 FROM pg_roles WHERE rolname='ai_tuner_funding_writer'
              AND rolcanlogin AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication))
      AND NOT EXISTS (SELECT 1 FROM pg_auth_members
                      WHERE member='ai_tuner_funding_writer'::regrole)
      AND NOT EXISTS (
        SELECT 1 FROM pg_database d WHERE d.datname=current_database()
          AND (d.datdba='ai_tuner_funding_writer'::regrole
               OR has_database_privilege('ai_tuner_funding_writer',d.oid,'CREATE'))
      )
      AND has_schema_privilege('ai_tuner_funding_writer','public','USAGE')
      AND NOT has_schema_privilege('ai_tuner_funding_writer','public','CREATE')
      AND NOT EXISTS (
        SELECT 1 FROM pg_namespace n
        WHERE n.nspname NOT IN ('pg_catalog','information_schema','public')
          AND n.nspname NOT LIKE 'pg_toast%'
          AND n.nspname NOT LIKE 'pg_temp%'
          AND has_schema_privilege('ai_tuner_funding_writer',n.oid,'USAGE,CREATE')
      )
      AND has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_runs','SELECT')
      AND has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_runs','INSERT')
      AND has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_observations','SELECT')
      AND has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_observations','INSERT')
      AND has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_universe_scan_runs','SELECT')
      AND has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_universe_snapshots','SELECT')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_runs','UPDATE')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_runs','DELETE')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_runs','TRUNCATE')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_runs','REFERENCES,TRIGGER')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_observations','UPDATE')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_observations','DELETE')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_observations','TRUNCATE')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_funding_schedule_observations','REFERENCES,TRIGGER')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_universe_scan_runs','INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
      AND NOT has_table_privilege('ai_tuner_funding_writer','public.ai_tuner_universe_snapshots','INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
      AND NOT EXISTS (
        SELECT 1 FROM pg_class c
        WHERE c.oid IN ('public.ai_tuner_funding_schedule_runs'::regclass,
                        'public.ai_tuner_funding_schedule_observations'::regclass)
          AND c.relowner='ai_tuner_funding_writer'::regrole
      )
      AND NOT EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE c.relkind='S'
          AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND n.nspname NOT LIKE 'pg_toast%'
          AND n.nspname NOT LIKE 'pg_temp%'
          AND CASE WHEN c.relkind='S'
                   THEN has_sequence_privilege('ai_tuner_funding_writer',c.oid,'USAGE,SELECT,UPDATE')
                   ELSE FALSE END
      )
      AND NOT EXISTS (
        SELECT 1 FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid
          JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE a.attnum > 0 AND NOT a.attisdropped
          AND c.relkind IN ('r','p','v','m','f')
          AND n.nspname NOT IN ('pg_catalog','information_schema')
          AND n.nspname NOT LIKE 'pg_toast%'
          AND n.nspname NOT LIKE 'pg_temp%'
          AND (
            has_column_privilege('ai_tuner_funding_writer',c.oid,a.attnum,'UPDATE,REFERENCES')
            OR ((n.nspname <> 'public' OR c.relname NOT IN (
              'ai_tuner_funding_schedule_runs','ai_tuner_funding_schedule_observations'))
              AND has_column_privilege('ai_tuner_funding_writer',c.oid,a.attnum,'INSERT'))
            OR ((n.nspname <> 'public' OR c.relname NOT IN (
              'ai_tuner_funding_schedule_runs','ai_tuner_funding_schedule_observations',
              'ai_tuner_universe_scan_runs','ai_tuner_universe_snapshots'))
              AND has_column_privilege('ai_tuner_funding_writer',c.oid,a.attnum,'SELECT'))
          )
      )
      AND NOT EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname NOT IN ('pg_catalog','information_schema')
          AND n.nspname NOT LIKE 'pg_toast%'
          AND n.nspname NOT LIKE 'pg_temp%'
          AND c.relkind IN ('r','p','v','m','f')
          AND (n.nspname <> 'public' OR c.relname NOT IN (
            'ai_tuner_funding_schedule_runs','ai_tuner_funding_schedule_observations',
            'ai_tuner_universe_scan_runs','ai_tuner_universe_snapshots'))
          AND has_table_privilege('ai_tuner_funding_writer',c.oid,
                                  'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
      )
    )::int" | tr -d '[:space:]')
if [ "$FUNDING_PERMISSION_BOUNDARY_OK" != "1" ]; then
  echo "❌ AI Tuner 资金费日程采集权限边界验证失败，中止部署"
  stop_funding_collector_if_running
  false
fi
if [ "$CUTOVER_ENABLED" = 1 ]; then
  for hrs_migration in risk-ledger-loss-gates equity-service equity-reconciliation funding-publication decision-evidence allocation-event-audit frozen-exit-plan condition-account-scope; do
    docker exec -i trading_system-postgres psql -X -v ON_ERROR_STOP=1 \
      -U trading_migration_admin -d trading_platform < "$ACCOUNT_MODE_DIR/2026-11-17-hrs-${hrs_migration}.sql"
  done
  docker exec -i trading_system-postgres psql -X -v ON_ERROR_STOP=1 \
    -U trading_migration_admin -d trading_platform < "$ACCOUNT_MODE_DIR/2026-11-25-account-mode-equity.sql"
  docker exec -i trading_system-postgres psql -X -v ON_ERROR_STOP=1 \
    -U trading_migration_admin -d trading_platform < "$ACCOUNT_MODE_DIR/2026-11-25-classic-entry-observation.sql"
  docker exec -i trading_system-postgres psql -X -v ON_ERROR_STOP=1 \
    -U trading_migration_admin -d trading_platform < "$ACCOUNT_MODE_DIR/2026-11-25-account-fact-provenance.sql"
  if [ "$CUTOVER_CLASSIC_ACTIVE" = 1 ]; then
    docker exec -i trading_system-postgres psql -X -v ON_ERROR_STOP=1 \
      -U trading_migration_admin -d trading_platform < "$ACCOUNT_MODE_DIR/2026-11-25-scoped-open-condition-ids.sql"
  fi
fi
# init SQL、运行角色边界及可选账户切换迁移全部完成，统一补权/审计后才激活。
python3 "$DB_PERMISSION_ROOT/database_permissions.py" apply --manifest "$DB_PERMISSION_ROOT/permissions.json"
python3 "$DB_PERMISSION_ROOT/database_permissions.py" audit --manifest "$DB_PERMISSION_ROOT/permissions.json"

# CI 部署回执 before：在 compose up 前采集 XAU 影子容器快照
if [ "$DEPLOY_MODE" = "full" ] && [ -f scripts/capture_deploy_receipt.py ]; then
  echo "📸 capture_deploy_receipt --mode before (sha=${COMMIT_SHA:0:12})..."
  if ! python3 scripts/capture_deploy_receipt.py --mode before --sha "$COMMIT_SHA" --deploy-id "$DEPLOY_ID" --root "$(pwd)"; then
    echo "⚠️  capture_deploy_receipt before 失败（回执降级告警，不阻断部署）"
  fi
fi

activate_full_services
# Only now may the profiled service start. --no-deps avoids touching postgres.
if [ "$FUNDING_DEPLOY_ACTION" = "rotate" ]; then
  docker compose --profile funding-schedule up -d --no-deps ai-tuner-funding-schedule
  echo "✅ 资金费采集器轮换窗口 ${FUNDING_STOPPED_AT}..$(date -u '+%Y-%m-%dT%H:%M:%SZ') after=$(funding_collector_identity)"
else
  FUNDING_IDENTITY_AFTER=$(funding_collector_identity) || {
    echo "❌ 资金费采集器在部署后消失"
    exit 1
  }
  if [ "$FUNDING_IDENTITY_AFTER" != "$FUNDING_IDENTITY_BEFORE" ]; then
    echo "❌ 资金费采集器身份或健康变化，拒绝宣称连续性"
    exit 1
  fi
  echo "✅ 资金费采集器身份与健康保持不变"
fi
echo "✅ init-scripts 全部执行完毕"
# ==========================================================

# 5. 等全部长期运行容器就绪；失败时先恢复旧运行时角色权限，避免扩大故障。
# grid 服务在维护禁用态（profile maintenance-disabled-97，不随默认 up 启动）时不纳入就绪检查。
GRID_HEALTH_CONTAINERS=""
if docker compose "${GRID_COMPOSE_PROFILE[@]}" config --services 2>/dev/null | grep -qx 'grid-strategy'; then
  GRID_HEALTH_CONTAINERS="trading_system-grid trading_system-grid-realtime"
fi
echo "⏳ 等待全部容器就绪（最多 180s）..."
ALL_CONTAINERS_HEALTHY=0
for i in $(seq 1 60); do
  ALL_CONTAINERS_HEALTHY=1
  for container in \
    trading_system-postgres trading_system-btc_eth \
    trading_system-btc_eth_aggressive trading_system-mtcps-xau-shadow \
    trading_system-mtcps-xau-calibrated-shadow \
    trading_system-new_coin main-risk-sampler $GRID_HEALTH_CONTAINERS \
    trading_system-aggtrade-collector trading_system-user-data-stream \
    ai-tuner ai-tuner-funding-schedule \
    trading_system-kline trading_system-kline-monitor data-backend dashboard-api \
    $GRID_EXTRA_HEALTH; do
    state=$(docker inspect -f '{{.State.Status}}' "$container" 2>/dev/null || echo missing)
    health=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$container" 2>/dev/null || echo missing)
    if [ "$state" != "running" ] || { [ "$health" != "healthy" ] && [ "$health" != "none" ]; }; then
      ALL_CONTAINERS_HEALTHY=0
      break
    fi
  done
  [ "$ALL_CONTAINERS_HEALTHY" -eq 1 ] && break
  sleep 3
done
if [ "$ALL_CONTAINERS_HEALTHY" -ne 1 ]; then
  echo "❌ 权限迁移后容器未全部就绪，恢复 trading_user 原权限并中止"
  false
fi
ROLE_MIGRATION_APPLIED=0
trap - ERR

# 安装并启用网格留守开机恢复服务：只安装/启用，不在本次部署内触发恢复动作。
install_grid_custody_restore() {
  local unit_src="deployment/systemd/grid-custody-restore.service"
  local env_src="deployment/systemd/grid-custody-restore.env"
  test -f "$unit_src" && test -f "$env_src"
  test -x deployment/grid-custody/restore-custody.sh
  python3 -m py_compile deployment/grid-custody/issue_gate.py
  sh -n deployment/grid-custody/restore-custody.sh
  test -r /etc/grid-observer55/identity.json
  test -r /etc/grid-observer55/credentials.json
  test -r /etc/grid-observer55/verify_identity.py
  python3 -IB deployment/grid-custody/issue_gate.py --prepare-runtime
  install -m 0600 "$env_src" /etc/grid-custody-restore.env
  install -m 0644 "$unit_src" /etc/systemd/system/grid-custody-restore.service
  python3 - <<'PY_GRID_ENV'
import json
from pathlib import Path
pre = json.loads(Path('/root/trading_system/data/grid/.field122/pre.json').read_text())
env = {}
for line in Path('/etc/grid-custody-restore.env').read_text().splitlines():
    line = line.strip()
    if line and not line.startswith('#') and '=' in line:
        key, value = line.split('=', 1)
        env[key] = value
need = ['GRID_CUSTODY_DB_PATH', 'GRID_CUSTODY_STATE_DIR', 'GRID_CUSTODY_RUN_DIR',
        'GRID_CUSTODY_LOCK_PATH', 'GRID_CUSTODY_HOLDER_UID', 'GRID_CUSTODY_SCHEMA_VERSION',
        'GRID_CUSTODY_MIN_SNAPSHOT_GAP_MS', 'GRID_CUSTODY_FLAT_GAP_SECONDS',
        'GRID_CUSTODY_HEARTBEAT_TIMEOUT_SECONDS', 'GRID_OBSERVER_DIR',
        'GRID_CUSTODY_HOLDER_CONTAINER', 'GRID_CUSTODY_WATCH_CONTAINER',
        'GRID_CUSTODY_FAPI_BASE_URL', 'PYTHON']
missing = [key for key in need if not env.get(key)]
if missing:
    raise SystemExit('grid restore env missing: ' + ','.join(missing))
if env['GRID_CUSTODY_DB_PATH'] != pre.get('db'):
    raise SystemExit('grid restore db path drift: ' + str(pre.get('db')))
for key in ('GRID_CUSTODY_DB_PATH', 'GRID_CUSTODY_LOCK_PATH'):
    if not Path(env[key]).is_file():
        raise SystemExit('grid restore missing file: ' + key)
if not Path(env['GRID_CUSTODY_STATE_DIR']).is_dir():
    raise SystemExit('grid restore state dir missing')
PY_GRID_ENV
  systemctl daemon-reload
  systemctl enable grid-custody-restore.service >/dev/null
  ENABLED=$(systemctl is-enabled grid-custody-restore.service 2>/dev/null || true)
  if [ "$ENABLED" != "enabled" ]; then
    echo "❌ grid-custody-restore.service 未能启用: $ENABLED"
    false
  fi
  echo "✅ 网格留守开机恢复服务已安装并启用"
}
install_funding_schedule_restore() {
  local unit_src="deployment/systemd/trading-funding-schedule-restore.service"
  local script_src="deployment/funding-restore/funding-schedule-restore.sh"
  test -f "$unit_src" && test -f "$script_src"
  sh -n "$script_src"
  chmod 0755 "$script_src"
  install -m 0644 "$unit_src" /etc/systemd/system/trading-funding-schedule-restore.service
  systemctl daemon-reload
  if [ -f /etc/systemd/system/trading-funding20.service ]; then
    mkdir -m 0700 -p .ops/retired-systemd/20261229
    cp -a /etc/systemd/system/trading-funding20.service .ops/retired-systemd/20261229/
    systemctl disable --now trading-funding20.service >/dev/null 2>&1 || true
    rm -f /etc/systemd/system/trading-funding20.service
    systemctl daemon-reload
  fi
  systemctl enable trading-funding-schedule-restore.service >/dev/null
  ENABLED=$(systemctl is-enabled trading-funding-schedule-restore.service 2>/dev/null || true)
  if [ "$ENABLED" != "enabled" ]; then
    echo "❌ trading-funding-schedule-restore.service 未能启用: $ENABLED"
    false
  fi
  systemctl start trading-funding-schedule-restore.service
  echo "✅ 资金费率恢复服务已统一安装、启用并验证"
}

install_host_inspection() {
  python3 deployment/host-inspection/activate.py --root "$(pwd)"
  echo "✅ 宿主机巡检与日志/四策略报告环境已同步"
}

if [ "$DEPLOY_MODE" = "full" ]; then
  install_grid_custody_restore
fi

# CI 部署回执 after：健康检查通过后校验 XAU 影子容器重建并写 activation.json
if [ "$DEPLOY_MODE" = "full" ] && [ -f scripts/capture_deploy_receipt.py ]; then
  echo "📸 capture_deploy_receipt --mode after (sha=${COMMIT_SHA:0:12} deploy_id=${DEPLOY_ID})..."
  if ! python3 scripts/capture_deploy_receipt.py --mode after --sha "$COMMIT_SHA" --deploy-id "$DEPLOY_ID" --root "$(pwd)"; then
    echo "⚠️  capture_deploy_receipt after 失败（回执降级告警，不阻断部署）"
  fi
fi

# 6. 状态检查
echo ""
echo "✅ 当前容器状态："
docker ps --format "table {{.Names}}\t{{.Status}}" | grep -E "trading_system|ai-tuner|data-backend|dashboard-api" || echo "⚠️ 未找到 trading 相关容器"

# 验证本批 journald 服务的实际驱动与可查询记录。
# 只打印服务名和容器 ID，不在 Actions 日志中输出业务日志内容。
JOURNAL_SERVICES=$(docker compose "${GRID_COMPOSE_PROFILE[@]}" config --format json | python3 -c 'import json,sys; services=json.load(sys.stdin)["services"]; print(" ".join(name for name,config in services.items() if config.get("logging",{}).get("driver")=="journald"))')
for service in $JOURNAL_SERVICES; do
  cid=$(docker compose "${GRID_COMPOSE_PROFILE[@]}" ps -q "$service")
  if [ -z "$cid" ] || [ "$(docker inspect -f '{{.HostConfig.LogConfig.Type}}' "$cid")" != "journald" ]; then
    echo "❌ $service 未使用 journald 日志驱动"
    exit 1
  fi
  # 没有标准输出的静默容器自然也没有 journal 记录。
  if [ -z "$(docker logs --tail 1 "$cid" 2>&1)" ]; then
    echo "⏳ journald $service container=$cid 尚无日志输出（驱动已核对）"
    continue
  fi
  found=0
  for i in $(seq 1 15); do
    if [ -n "$(journalctl -q --no-pager -n 1 -o cat CONTAINER_ID_FULL="$cid")" ]; then
      found=1
      break
    fi
    sleep 2
  done
  if [ "$found" -ne 1 ]; then
    echo "❌ $service 已有容器日志，但当前容器日志未进入 journald"
    exit 1
  fi
  echo "✅ journald $service container=$cid"
done

if [ "$CUTOVER_ENABLED" = 1 ] && [ "$DEPLOY_MODE" = full ]; then
  run_watchers "$ACCOUNT_MODE_DIR/cutover-host-watchers.pyz" --apply
  if [ "$CUTOVER_CLASSIC_ACTIVE" = 1 ]; then
    # 收益归属定时器的镜像绑定与强制审计由专用 income-attribution 发布承担，
    # 日常完整发布不再 pause/resume，避免缺少切换证据时使 deploy 恒红。
    printf '%s\n' "$COMMIT_SHA" > "$CLASSIC_ROLLOUT_DONE"
  fi
fi

if [ "$DEPLOY_MODE" = "full" ]; then
  install_funding_schedule_restore
  install_host_inspection
fi

# 7. 写部署日志
mkdir -p deploy_logs
DEPLOY_TIME=$(date "+%Y-%m-%d %H:%M:%S")
LOG_FILE="deploy_logs/$(date '+%Y%m%d').log"
LOG_MSG="[${DEPLOY_TIME}] DEPLOY_SUCCESS commit=${COMMIT_SHA} deploy_id=${DEPLOY_ID}"
echo "${LOG_MSG}" >> "${LOG_FILE}"

echo ""
echo "========================================"
echo "🎉 CI/CD 部署完成！"
echo "========================================"
