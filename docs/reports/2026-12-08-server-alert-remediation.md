# 2026-12-08 服务器磁盘/内存告警处置记录

## 告警面
- 磁盘 96.7%（/，剩余 2G，阈值 80%）
- HRS：`-1021 recvWindow` 1 次、`scan_boundary_timeout` 120s 1 次
- ai-tuner：`-1003 AI 请求预算等待超时` 3 次
- PostgreSQL：`role "postgres" does not exist` 2 次、`canceling statement due to user request` 3 次
- 历史一次性任务失败归档 2 项（仅记录，无需动作）

## 根因
1. **磁盘**：journal 归档 3G、未被容器使用的旧镜像 7.4G、历史 `.deploy_tmp` 候选发布副本 2G 叠加；数据库证据表仍在增长。
2. **OOM**：`ai-tuner` 容器内存上限 512MB，实测峰值 536MB，24h 内重启 5 次，08:26 被 cgroup OOM 杀死；主机 3.6G 内存、2G swap 已用满。
3. **HRS 锁竞争**：`hrs-entry-protocol.timer` 每 30s 用 `pg_advisory_xact_lock(hashtextextended(account,7183))` 抢锁，HRS 权益刷新持有同一把锁时 5s 超时，写 PG ERROR（被巡检 `[local] ERROR` 过滤，未进告警）。
4. **其余为设计内/无害**：
   - `-1021`：首次建连/网络抖动超过 5s，重试成功；服务器时钟已同步（与币安差约 158ms），非时钟错误。
   - `scan_boundary_timeout`：服务器内存/swap 抖动期间权益刷新超过 120s，属于 `expected_source_failure`。
   - `-1003`：共享 IP 权重 ≥1800 时主动等待，超过 75s 上限后保留缺口，属设计内限流保护。
   - `role postgres`：`[local]` 人工/误配 psql 会话，生产账号为 `trading_user`。
   - `canceling statement due to user request`：ai-tuner 45s / HRS 120s 客户端超时主动取消。

## 处置
### 已执行的运维清理（服务器）
| 项 | 释放 |
|---|---|
| `journalctl --vacuum-size=500M` | 2.4G |
| `docker image prune -f`（悬空/未使用镜像） | 7.4G |
| 删除 3 天前 `.deploy_tmp` 历史发布副本 | 约 2G |
| 结果 | **97% → 78%，剩余 14G** |

### 代码/配置改动
- `docker-compose.yml`
  - `HRS_EQUITY_REFRESH_SECONDS` 默认 30 → 60：证据写入增速约减半，不删除历史审计数据。
  - `ai-tuner` 内存上限 512M → 768M：覆盖实测 536MB 峰值，消除 cgroup OOM。
- `scripts/hrs_entry_protocol_host.py`
  - `transaction(account, *, try_lock=False)`：`try_lock` 时改用 `pg_try_advisory_xact_lock`；抢不到锁时 `ROLLBACK` 并 `yield False`，不产生 PG ERROR。
- `scripts/hrs_entry_protocol_publish.py`
  - 三处事务改为 `try_lock=True`，忙时返回 `WAITING(account_fence_busy)`，退出码 0。
- `tests/test_scripts/test_hrs_entry_protocol_host.py`
  - 新增 try-lock 忙/成功两条测试；同步修正 publish 测试伪 DB 的 `transaction` 签名。
- 巡检 `inspection_automation/server_check.sh`（服务器 `/root/inspection/server_check.sh` 已备份后原位修补）
  - 仅过滤两类已核实无害日志：`[local] role "postgres" does not exist`、`canceling statement due to user request`；锁超时、认证失败等仍上报。

### 未执行项
- 新增 4G swap 会占用磁盘，使使用率从 78% 回到约 85% 并重新触发磁盘告警。经确认**暂不新增 swap**；先观察 ai-tuner 768M 上限是否已消除 OOM。

## 验证
- `df -h /`：使用率 78%，剩余 14G。
- `python3 -m pytest tests/test_scripts/test_hrs_entry_protocol_publish.py tests/test_scripts/test_hrs_entry_protocol_host.py`：158 passed；2 个失败仅为本机 Python 3.9 不支持 `dict | None` 语法，与本次改动无关。
- 巡检过滤正则用样本日志验证：role postgres、user request 两行被过滤；lock timeout、password authentication failed 仍保留。
- `bash -n /root/inspection/server_check.sh` 语法通过。

## 后续观察
- 证据表增速降至约 0.4G/天，14G 余量约可支撑 30+ 天；到期前需决定“归档+保留”或扩盘。
- 观察 ai-tuner 是否仍有 OOM 重启；如仍发生，再评估 swap/zram 或进一步限流。
- `-1021`、`-1003` 属瞬时/共享 IP 限流，本次不修改交易逻辑，继续由重试与预算等待兜底。

---

## 2026-12-09 后续

> 本节为后续注记，不修改上文原文。

- **HRS `-1003` 告警噪声进入独立治理**：上文 §根因 3 记录的「共享 IP 权重 ≥1800 时主动等待、超 75s 保留缺口，属设计内限流保护」已由 [HRS 历史读取预算告警治理](../plans/2026-12-09-hrs-history-budget-alert-governance.md) 处理：账本起点与 API 采集起点解耦（经典账户收敛到 `HRS_EQUITY_FRESH_WINDOW_MINUTES` 新鲜窗口，更早历史用 `execution_fact_cursor` 覆盖证明 fail-closed）、删除两层 75s `wait_for` 套娃、本地 -1003 转 `HrsLocalBudgetExhausted(retryable=False)`（info、不重试）、签名 GET 连接建立后重签。**当前 A/B/C 已实现，84 passed / 75 skipped，未部署/未 push**，后续复查见 [问题条目](../knowledge/issues/Binance_quantitative_trading-20261209-hrs-history-budget-alert-governance.md)。
- **`scan_boundary_timeout`**：上文记录的 120s 超时（内存/swap 抖动期间权益刷新超时）本轮**未优化 DB 顺序扫描**，仍按 `expected_source_failure` 处理，登记为遗留。
- **`-1021`**：本轮重签只覆盖「连接建立后重签 timestamp/signature」，不扩大 recvWindow、不缓存身份；瞬时建连抖动仍由重试兜底。
