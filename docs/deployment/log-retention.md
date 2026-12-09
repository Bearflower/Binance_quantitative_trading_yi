# 容器日志跨部署保留

本项目生产容器的标准输出由 Docker 记录。`docker-compose.logging.yml` 为全部 16 个服务启用宿主机持久化 journald。生产部署脚本显式设置 `COMPOSE_FILE=docker-compose.yml:docker-compose.logging.yml`，因此手动执行 Compose 命令时也必须使用同一变量或两个 `-f` 参数。

## 查询

```bash
cd /root/trading_system
export COMPOSE_FILE=docker-compose.yml:docker-compose.logging.yml
docker compose ps
journalctl --since '2026-10-27 14:00:00' --until '2026-10-27 15:00:00' CONTAINER_NAME=dashboard-api
journalctl -f CONTAINER_NAME=dashboard-api
```

`journalctl` 按容器名跨重建查询，`CONTAINER_ID_FULL=<完整 ID>` 可定位某次运行。`docker logs` 只用于当前容器。业务日志可能含敏感信息，勿将原文复制到公开 CI 日志。

部署后的日志验收先核对 journald 驱动。若某容器尚无任何标准输出，`docker logs` 与 `journalctl` 都为空时记录为“尚无日志输出”；若 `docker logs` 已有内容而 `journalctl` 仍为空，则验收失败。

## 容量与验证

生产机使用 `/etc/systemd/journald.conf.d/30-trading-log-retention.conf`：持久化、**目标**全机 3 GB 上限、根分区保留 5 GB、最长 14 天。容量上限优先，14 天是目标而非保证；实际生效值以 `systemd-analyze cat-config` 和巡检结果为准，不能只看 drop-in 文件内容。检查：

```bash
systemd-analyze cat-config systemd/journald.conf | grep -E 'SystemMaxUse|MaxRetentionSec|Storage'
journalctl --disk-usage
df -h /
docker inspect -f '{{.HostConfig.LogConfig.Type}}' dashboard-api
journalctl -q --no-pager -n 1 CONTAINER_NAME=dashboard-api
```

2026-11-19 的只读巡检发现当时实际生效的 `SystemMaxUse` 为 500 MB，journal 仅能回溯约 4 天（11-15 → 11-19），导致 18 个服务触发「可查窗口不足 14 天」；同次巡检还发现 `hrs-acceptance-reporter`、`market-cap-service` 仍为 `json-file`。容量与驱动的修复列入当日变更单（见下节），修复后须用上面的 `systemd-analyze` 与 `journalctl --disk-usage` 复核最终生效值，而不是只看 drop-in 文件内容。

当前可恢复的旧 `json-file` 日志已导出到服务器 `/root/trading_system/log_archive/pre_journald_20261027_122204/`，目录权限 700，文件权限 600；`manifest.tsv` 含服务、容器 ID、时间范围、字节数和 SHA-256。这个快照只覆盖导出时仍可读取的日志。

CI 在每次 `docker compose up` 前调用 `scripts/archive_container_logs.sh`，归档仍使用 `json-file` 的容器，以及使用 journald 的 `trading_system-grid-realtime` 当前容器日志。归档目录只供 root 访问，清单含容器 ID、日志起止时间、字节数和 SHA-256；归档失败会中止部署。`docker logs` 只能导出当前容器可读的日志，已经从 journal 中被清理的旧记录无法借此恢复。网格队列的权威审计已改为 `grid_realtime.sqlite3`；日志仅为辅助证据。

网格队列审计的只读报告：

```bash
python3 scripts/audit_grid_queue_window.py --db-path /root/trading_system/data/grid/grid_realtime.sqlite3 --hours 72
```

实际数据库路径以 `strategies/grid/config.yaml` 的 `realtime_alert.storage.path` 为准。报告中 `queue_window_eligible=true` 只证明队列审计时间轴连续且无逐出；M3 研究仍须独立核对聚合成交完整性、参考同步、shadow 边界等。部署后须从首个审计 checkpoint 重新累计 72 小时。`unclean_instances`、`failed_checkpoints_ms`、`gaps` 或溢出 episode 均使相应窗口不可用于研究。

2026-10-28 15:02（北京时间），全部 15 个服务已分批切换并通过健康、驱动、当前 journal 记录和旧日志归档检查；交易策略逐个切换，数据库最后切换。11:09 的一次业务部署已重建先行切换的 4 个服务，`dashboard-api` 等服务的 journal 仍可按容器名查到新旧两个容器 ID，证明跨重建查询有效。最终复核：15/15 健康、15/15 journald、86 份部署前归档文件的字节数和 SHA-256 均匹配；根分区剩余 25 GB，journal 占用约 637 MB。14 天实际留存窗口尚需运行满 14 天后验证，容量上限仍可能使窗口缩短。每日 07:34 的只读自动检查监控日志驱动、记录、journal 容量、磁盘余量和容器健康，结果写入 outbox 并并入 07:35 的每日巡检汇总；正常状态保持安静。

2026-10-29 09:25（北京时间），新加入的 `mtcps-xau-calibrated-shadow` 经提交 `74916f3`（`DEPLOY_ID=00007D01`）单独重建并切换到 journald。重建前手动归档于 `log_archive/pre_journald_calibrated_20261029_092137/`，CI 又将旧容器日志归档于 `log_archive/pre_up_20261029_092426_00007D01/`；后者的旧容器 ID、8,791 字节和 SHA-256 均已核对。新容器有 journal 记录且 `docker logs` 可读；最终复核 16/16 健康、16/16 journald、16/16 当前容器有 journal 记录。根分区剩余约 11 GB，journal 占用约 823 MB；新服务的 14 天实际留存窗口从本次切换起观察。

## 附加服务切换 journald（2026-11-19 变更单）

`docker-compose.logging.yml` 覆盖的 16 个服务之外，还有两个由受限发布覆盖文件直接创建、不受该 logging 覆盖文件管理的容器：

| 容器 | Compose service | 当前驱动 |
|---|---|---|
| `trading_system-hrs-acceptance` | `hrs-acceptance-reporter` | journald（2026-11-19 21:25 切换） |
| `trading_system-market-cap` | `market-cap-service` | journald（2026-11-19 21:25 切换） |

切换步骤（2026-11-19 21:25 首次执行）：

1. 读取容器实际使用的覆盖文件：
   `docker inspect -f '{{index .Config.Labels "com.docker.compose.project.config_files"}}' trading_system-hrs-acceptance`
2. 用创建时相同的 `config_files`，在**最后**追加一个只含这两个服务 `logging: journald` 的临时覆盖文件，执行 `docker compose ... up -d --no-deps <service>` 只重建该服务。
3. 校验 `HostConfig.LogConfig.Type == journald`、容器健康、`journalctl CONTAINER_NAME=<name>` 有新记录。

禁止把这两个服务写进 `docker-compose.logging.yml`：它们不在基础 Compose 中，只有 `logging` 字段会被判定为 `has neither an image nor a build context`，导致 `docker compose config` 与 07:34 巡检整体失败（2026-11-19 曾因此触发失败并已回退）。

禁止手工编辑当前生效的 `.releases/**/images.json`：`deployment/trial-evidence/activate.py` 会校验前序 overlay 的 SHA-256，改动会让下一次限定发布在预检阶段失败。若要让切换在后续重建中保持，必须在生成该 overlay 的发布流程里带上 `logging`，随新一次限定发布落地。

持久化约束：这两个服务不走 `docker-compose.logging.yml`，因此**每次受限发布都必须沿用同一覆盖文件**；若某次发布遗漏 `logging` 字段，容器会回落为 `json-file`，07:34 巡检将再次报「日志驱动 json-file」，14 天窗口也从回落时刻重新累计。`.releases/` 目录不在仓库中，变更只存在于服务器，必须在当次发布单中登记。

## 每日巡检汇总（07:35）

日志巡检不再单独发送飞书，而是把报告写入 outbox，由 `ai_tuner/ops/daily_digest.py` 在 07:35 汇总成一条消息发送。本段 key 为 `logs`，计划时间 07:34。

- 宿主 outbox：`/var/lib/trading-digest/outbox`（systemd `StateDirectory=trading-digest`，0700）
- 容器 outbox：`/app/logs/digest/outbox`，宿主机实际路径 `/root/trading_system/logs/ai_tuner/digest/outbox`
- 汇总定时器：`trading-daily-digest.timer`（07:35 Asia/Shanghai）
- `xau-runtime-evidence.timer` 仍在 07:30 采集证据，不直接发消息

同一份报告里「可查窗口不足 14 天」已合并为一条全局异常（形如 `18 个服务可查窗口不足 14 天（最早 11-15 07:00，要求 ≥14 天）`），不再逐服务各占一行。

手动干跑（不发送、不归档）：

```bash
python3 /root/trading_system/ai_tuner/ops/daily_digest.py --dry-run
```

排障与回退见 [daily-digest.md](./daily-digest.md)。

## 每日巡检 required/optional 口径（2026-12-09 补记）

2026-12-09 前，日志巡检把「全量 profiles 的服务清单」都当作必须存在，导致仅属 `attribution` profile 的 `income-attribution` 未启动时被误报「缺少容器: income-attribution」。现口径如下：

- **required**：不带 profile 的默认 Compose 服务清单，必须存在；缺失才报「缺少容器」。
- **optional**：全量 profiles 服务减去默认清单，即仅属 profile 的可选服务；未启用不计缺失。
- **optional 已启用时**：只要容器实际存在，仍按原有规则检查健康、日志驱动、当前实例日志和服务 journal 可查窗口。
- **渲染**：报告头部显示「基础 Compose: N 个；可选 profile 服务: M 个（未启用不计缺失）」，并单列「未启用的可选 profile 服务: …」。

`income-attribution` 只在 `docker-compose.yml` 的 `profiles: ["attribution"]` 下启用，默认不启动。其固定发布步骤 `run_income_attribution.sh --current-month` 当前仍因「经典实盘交易缺少账户身份、切点或数据库」失败，所以默认保持不启用；本轮只消除巡检误报，不改变该服务的启用状态。相关实现：`ai_tuner/ops/log_retention_check.py::collect/evaluate/render`。

## 回退

先导出受影响容器的当前日志。将对应服务从 `docker-compose.logging.yml` 移除并按项目部署流程发布；Compose 会重建该服务并恢复基础配置中的 `json-file`。已写入 journal 的日志不会因容器删除而消失。回退前后核对容器健康、驱动、日志和部署记录。

### 每日巡检汇总回退

1. `systemctl disable --now trading-daily-digest.timer`。
2. 在 `trading-hrs-acceptance.service`、`trading-btc-xau-inspection.service`、`trading-log-retention.service`、`trading-grid-shadow.service` 的 `ExecStart` 追加 `--send`，`daemon-reload` 后重启对应 timer。
3. 容器内的 XAU 与利润提取两段没有 `--send` 开关，恢复直发需回滚 ai-tuner 镜像（还原代码后重新发布）。
4. 第 1、2 步应在同一维护窗口内完成，避免出现「已停止汇总、各段仍只写 outbox」的空档。outbox 文件可保留，恢复汇总后 07:35 会读取当日文件。
