# 生产稳定性收尾报告（2026-12-29 审计后 → 2026-12-30 08:40 CST）

主仓库：`/Users/yl/vscode/Binance_quantitative_trading`  
最终生产提交：`0445055b893ff8f334da0e2efb8f14ca9059a7e5`  
最终部署：GitHub Actions run `52549377504` attempt 2 成功；服务器部署日志
`[2026-12-29 23:24:30] DEPLOY_SUCCESS commit=0445055b893ff8f334da0e2efb8f14ca9059a7e5 deploy_id=00014402`

> 本次未修改正在交易的仓位、风控阈值、资金分配比例或 `ceiling=1800/reserve=200`；
> 未延长收益归因 36 秒截止时间。以下包含**新增 1 条操作性缺口审批记录 REV8**，请重点确认（见 §3）。

---

## 1. 最终结论

| 项目 | 结果 | 关键证据 |
|---|---|---|
| 收益归因超时 | ✅ 已解决 | 最近样本 `policy_and_attribution≈11.0s`，`income_attribution=VERIFIED`，近 1 小时采样器 `classic attribution yield=0` |
| 共享 API 预算误让路 | ✅ 核心修复 | `_update` 取最新 reported；跨分钟按 reported 自身分钟桶扣本地扣费；最近 1 小时主采样器让路 0 次 |
| 历史流水重复读取 | ✅ 已修复 | `execution_fact_cursor` 1,033,656 条经典有效行压缩为 17 个连续区间；采集周期 23s→1.6s，现每轮自动压缩，`compact_classic_cursors_failed=0` |
| 主账户风险采样 | ✅ 已恢复 | `2026-12-30 08:37:06 CST status=VERIFIED_WITH_ACCEPTED_HISTORY reasons=[]`；最近 9 小时连续正常，最大间隔 192.494s<300s |
| 三段（及历史）缺口补证 | ✅ 已按 exact gaps 写入 | REV7 增补 4 段（含审计三段 + 12-28 额外 1120.333s）；REV8 增补操作缺口 1017.502s |
| 一月三策略模拟验收 | ✅ SIMULATION_OK | `risk_allowed=true`、`pin=fea6f138...`、HRS 52.36 USDT 已纳入三策略池再分配（模拟，不写库） |
| 资金费率恢复机制 | ✅ 已统一 | 旧 `trading-funding20.service` not-found；新 `trading-funding-schedule-restore.service` enabled/active/exited 0；`trading-egress-budget.service` active/enabled 保留 |
| 旧容器退役 | ✅ 已完成 | `ai-tuner-external-collab-1229`、`main-risk-sampler-staged-ind28`、`trading-quarantine25-inactive` 已备份后移除；HRS/snapshot 仍不存在 |
| 宿主巡检版本统一 | ✅ 版本已统一 | `server_check.sh` hash `bc0dc025...`、`inspection_container_inventory.py` `ea9f78...`、`morning_split.py` `60b89...`；`server_check.sh` 已 `0755`；8 个报告 unit 带 `TRADING_PORTFOLIO=four-v1` |
| 日志保留检查 | ✅ 执行成功 | `trading-log-retention` `Result=success / ExecMainStatus=0`，无旧 `partition()` TypeError |
| 宿主机巡检 | ⚠️ 执行成功但退出码 1 | 当前代码完整跑完 33.2s 并成功发飞书；退出 1 是脚本按业务告警计数返回，不是旧版本/权限错误（见 §6） |
| AI Tuner 10:06/10:16 内存峰值 | ⏳ 待观察 | 当前 08:40，尚未到观察窗口；需 10:06/10:16 后复核 |

---

## 2. P0 收益归因超时与 API 预算优化

### 2.1 根因（已实证）

1. **预算估算取错 reported 行**：`shared/egress_budget.py::_update` 中 `usage` 按 `second DESC` 返回，旧代码 `if reported > 0: R, s_R = reported, second` 把 `R` 覆盖成**最旧**一条；跨分钟时使用上一分钟高权重反复放大估计值。
2. **跨分钟仍用“当前分钟桶”扣减**：最新 `reported` 往往来自上一分钟（`s_R < 当前分钟起点`），旧公式 `L_le=0`，`estimate=滚动本地 + 上一分钟 R`，把上一分钟 R 与本地扣费重复相加；整系统在每分钟开头本地误让路（主采样器、归因、execution-facts 均受影响）。这不是交易所真实限流。
3. **历史游标表膨胀**：`trading.execution_fact_cursor` 被每轮滑动窗口追加，积累 1,033,656 条经典有效行。`classic_attribution._facts` 每次归因读两遍（preliminary + serializable replay），每遍约 5.4s；`continuous_execution_facts._frontiers` 每周期读全表，周期约 23s，导致水位落后和请求反复重试。
4. **归因 open-window 缓存/UID 复用**：上一轮已加入开放窗口终态缓存与 attribution→native UID 复用；本轮保留。

### 2.2 代码修复

- `shared/egress_budget.py`：`R` 取最新一条 `reported>0`；`report_bucket` 按 `s_R` 所在分钟桶扣减本地扣费，避免跨分钟重复累计，同时保持 `estimate >= max(A,R)` 安全下界。
- `scripts/continuous_execution_facts.py`：新增 `compact_classic_cursors`，在每轮 `collect_tick` 的 writer lease 内把经典有效游标按流合并为连续覆盖区间；压缩 SQL 修正了窗口函数嵌套与“先删后从原表取区间”的问题，并改为先落地临时表再 DELETE/INSERT。
- `scripts/ops/compact_execution_fact_cursors.py`：可手动 dry-run/`--apply` 的运维脚本。
- `ai_tuner/monitor/evidence_jobs.py`、`shared/accounting/classic_attribution.py`：保留真实超时 stage，增加 `phases` 诊断（不进入财务 payload）。

### 2.3 生产一次性压缩与验证

- 备份：`/root/trading_system/.ops/backups/execution_fact_cursor_20261229.csv.gz`（13MB，已 `gzip -t` 通过）
- 执行前：`execution_fact_cursor` 1,033,656 条经典有效行、整表约 266MB；执行后：`after_rows=8410`（含 8393 非经典历史行 + 17 经典连续区间）；截至 08:37 整表 `8393` 且稳定。
- 自动压缩：部署后 9 小时 `compact_classic_cursors_failed=0`；`execution_facts` cycle `cycle_duration_ms=1599`（此前约 23s），所有 stream `complete=true,error_count=0`。
- 归因：样本连续 `policy_and_attribution=11016/10986/11060/11044/11020ms`，`native≈1100ms`，`status=VERIFIED_WITH_ACCEPTED_HISTORY`；近 1 小时 `classic attribution yield=0`。
- 残余：AI Tuner 后台/辅助 job 仍有本地预算让路（日志 `BudgetYieldError [-1003] 跨服务配额让路`，最近 1 小时约 17 条日志行，属后台 lane 让位于 attribution/facts 保留额度的设计），不是交易所 429；主采样器核心链路已无让路。未扩大预算。

---

## 3. P0 主账户采样缺口补证与风险恢复（用户已确认 REV7/REV8 五段）

### 3.1 已写入历史接受

- **REV7**（`receipt_sha256=07972484daa1...`）：在审计三段之外，数据库还查出并合并了 2026-12-28 08:40–08:59 的 1120.333s 缺口，共 4 段：
  - `1798418455817-1798419576150`（1120.333s）
  - `1798511555677-1798512148461`（592.784s）
  - `1798535936924-1798537048449`（1111.525s）
  - `1798548925865-1798549236263`（310.398s）
  - approval_ref：`operator:2026-12-29:audit7ee:sampling-gap-reconciliation:4-exact-gaps:...`
- **REV8**（`receipt_sha256=3cc7ce0f9802...`，2026-12-30 应用）：补入本次修复部署首轮失败等待导致的**操作性缺口** `1798554894749-1798555912251`（22:34:54.749→22:51:52.251，1017.502s）：
  - approval_ref：`operator:2026-12-29:prod-stability-closeout:sampling-gap-reconciliation:deployment-restart-gap:1798554894749-1798555912251`
  - 说明：该缺口由本次修复中首轮部署健康等待失败产生；未扩大风控阈值、未修改分配参数。**如果该容缺记录不被接受，需要重新评估/回退风险口径**。
- 异常总数：166 → 167；`verify_sampling_exception_sources` 校验通过（exceptions 与 DB >300s 缺口完全一致）。
- **授权依据（2026-12-30 补记）**：用户明确同意仅接受 REV7、REV8 新增的上述**五段精确区间**历史缺证风险（1120.333s / 592.784s / 1111.525s / 310.398s / 1017.502s），并授权将一月资金分配审批绑定更新至 REV8（`pin=fea6f138...`）；**不扩大其他容缺范围**。详见 `docs/reports/2026-12-30-api-request-audit.md` §7。

### 3.2 恢复结果

- 22:51:52 起归因恢复 `VERIFIED`；23:11 起风险恢复 `VERIFIED_WITH_ACCEPTED_HISTORY`。
- 08:37:06 最新：`status=VERIFIED_WITH_ACCEPTED_HISTORY reasons=[]`，`attr=VERIFIED`。
- 自 REV8 边界（22:51:52）之后风险点无 >300s 间隔，最大 `192494ms`（<300s，含部署切换间隔）；最近 12 小时 1040 个风险点中 566 个为 `VERIFIED*`（其余为修复前 BLOCKED 样本）。

---

## 4. P0 一月三策略资金结算模拟验收

- 脚本：`scripts/ops/verify_january_settlement.py`（已补 `risk_allows_allocation` 闸门；BLOCKED risk 会 `ValueError('risk_not_ready')`，只有 VERIFIED 风险快照可通过）。
- 输入：`/tmp/acceptance8.json`（REV8）、`/tmp/alloc202612.txt`、`/tmp/risk_verified_final.json`（2026-12-30 08:37 生产 VERIFIED 快照）。
- 输出：`SIMULATION_OK`、`risk_allowed=true`、`pin=fea6f138f2d5be5d0759d1412c4b6a868d780ba97d6732b76b3e8b5b5542420a`。
- 三策略分配（模拟，不写库）：
  - `btc_eth`：104.72000000 USDT，其中 retied_in_pool=52.36000000（HRS 退出资金已纳入池再分配）
  - `btc_eth_aggressive`：110.13321287 USDT，retired_in_pool=0
  - `new_coin`：88.10657030 USDT，retired_in_pool=0
- 代码口径：`ai_tuner/allocation/three_publication.py` 的 `JANUARY["revision"]=8`、`history=3cc7ce0f...`，`docker-compose.yml` 的 `JANUARY_SETTLEMENT_PIN` 已同步为 `fea6...`，并已在生产 ai-tuner 容器 `printenv JANUARY_SETTLEMENT_PIN` 核对一致。
- 注意：**这是模拟验收，未执行真实一月结算**；真实结算仍需到月末、风险保持 VERIFIED、月度回执实际写入。

---

## 5. P1 资金恢复机制与旧容器退役

### 5.1 资金费率恢复

- 旧 `trading-funding20.service`：已备份到 `/root/trading_system/.ops/retired-systemd/20261229/trading-funding20.service`，已 disable/stop/remove；`systemctl status trading-funding20.service` → not-found。
- 新 `trading-funding-schedule-restore.service`：enabled、active(exited 0)，执行结果 `FUNDING_SCHEDULE_OK status=running health=healthy`；依赖 `trading-egress-budget.service`（active/enabled，保留，不能删除）。
- `ai-tuner-funding-schedule` 容器 healthy，镜像与 ai-tuner 最新 digest 对齐。

### 5.2 旧容器退役

- 已备份 inspect/logs 到 `/root/trading_system/.ops/retired-containers/20261229/` 后，先 `docker update --restart=no` 再 `docker rm`：
  - `ai-tuner-external-collab-1229`
  - `main-risk-sampler-staged-ind28`
  - `trading-quarantine25-inactive`
- 容器列表确认 `OLD_CONTAINERS_NONE`；HRS 三容器仍不存在；网格留守 `grid-custody-122`、`grid-watch-122` 及 backup/sentinel/witness 保留。

---

## 6. P1 宿主机巡检与日志版本统一

### 6.1 已完成

- 服务器 `/root/inspection` 已同步当前仓库制品：`server_check.sh`（`bc0dc025...`，`0755`）、`inspection_container_inventory.py`（`ea9f78...`）、`morning_split.py`（`60b89...`）、`four-labs.json`；`/root/trading_system/ai_tuner/ops` 同名模块已同步。
- 8 个 reporting systemd unit 带 `Environment=TRADING_PORTFOLIO=four-v1`。
- 修复 `deployment/host-inspection/activate.py`：安装 `server_check.sh` 时保持 `0755`（此前 0644 导致 runner `flock` Permission denied exit 69），并加测试。
- `trading-log-retention` 手动重跑：`Result=success / ExecMainStatus=0`，无 `TypeError: partition() got an unexpected keyword argument 'four'`。

### 6.2 当前 `trading-server-inspection` 结果

- 当前版本完整执行 33.2s，飞书发送成功，`巡检完成！`；退出码 1 是因为脚本按 `ALERT_COUNT>0` 返回非零，输出真实业务/历史提示：
  - 7 条退役登记接替实例缺失：`trading_system-grid`、`grid-executor`、`grid-realtime`、`grid-notifier`、`grid-pg-projector`、`grid-dashboard-exporter`、`trading_system-mtpcs-direction-shadow`（四策略下网格交易 profile 已停用，登记表未按四策略收敛；不是旧版本代码错误）
  - `main-risk-sampler` 日志驱动 `json-file`（compose logging 未覆盖该服务）
  - 15 个服务日志窗口不足 14 天（最早 12-29 11:35，按当前累计最早 01-12 17:19 达标）
  - 历史日志中仍有旧错误（如 ai-tuner 旧 HRS 权限报错、grid-realtime 旧 TypeError），属 24h 日志窗口内历史条目。
- 未修改 `server_check.sh` 的告警逻辑去“刷绿”，避免掩盖真实业务告警。

---

## 7. 清理/归档清单与回滚建议（未删除需用户确认的大目录）

### 7.1 服务器（已有备份，可回滚）

| 对象 | 状态/路径 | 回滚建议 |
|---|---|---|
| 旧资金恢复 unit | 已移除；备份 `/root/trading_system/.ops/retired-systemd/20261229/trading-funding20.service` | 如需恢复：拷回 `/etc/systemd/system/`，`systemctl daemon-reload && enable --now trading-funding20`（不建议，旧绑定 ID 已 DENY） |
| 三旧容器 | 已移除；备份 `/root/trading_system/.ops/retired-containers/20261229/*.inspect.json,*.log` | 净容器删除，不建议恢复 |
| 宿主机旧巡检备份 | `/root/trading_system/.ops/host-inspection-backup-20261229T141219Z` | 如需回退：按备份还原后重载 unit |
| 游标压缩前备份 | `/root/trading_system/.ops/backups/execution_fact_cursor_20261229.csv.gz` | 极端回滚可 `TRUNCATE` 后导入（会恢复 1M 旧行，不推荐；优先保留压缩后语义） |
| 旧 compose | `/root/trading_system/docker-compose.field123.yml` 等历史文件仍保留未删除 | 建议再观察后归档，不删除 |

### 7.2 本地候选目录（只列清单，未删除；均非正式仓库）

- `/Users/yl/.codex/outputs/check127.sPhLKx`（21MB，含 `field126`）
- `/Users/yl/.codex/outputs/trae127verify.YkJq2W0o`（197MB，含 `field127`、`field126`、`supervisor/ind14`–`ind28`）
- `/Users/yl/.codex/outputs/F9-preflight44-1220/decouple21/check22/field125`（188MB，含本地 `.venv` 测试环境）
- 正式开发统一使用 `/Users/yl/vscode/Binance_quantitative_trading`；上述目录需用户确认后再归档/删除。

---

## 8. 测试与验证摘要

- `pytest tests/test_field127_budget.py tests/test_field127_attribution.py tests/test_scripts/test_four_v1_deploy_integration.py tests/test_scripts/test_host_inspection_activation.py`：25 passed（后续新增用例通过）
- `pytest tests/test_accounting/test_continuous_execution_facts.py -k compact`：4 passed；`tests/test_field127_budget.py` 新增 stale-reported 回归通过
- `tests/test_field127_attribution.py tests/test_accounting/test_classic_attribution.py tests/test_scripts/test_four_v1_deploy_integration.py`：44 passed, 1 skipped
- 生产验证：`compact_classic_cursors_failed=0`、`execution_facts cycle_duration_ms≈1.6s`、`attribution≈11s`、`risk VERIFIED_WITH_ACCEPTED_HISTORY`、`SIMULATION_OK`、`trading-log-retention success`、`server-inspection 当前版本完整执行`。

## 9. 仍需人工确认/观察

1. **REV8 操作性缺口审批记录已获用户确认**（2026-12-30，五段精确区间见 §3.1）；仍不扩大其他容缺范围。
2. **今日 10:06 / 10:16 AI Tuner 日巡检内存峰值**观察（当前 08:40 尚未到点；需确认此前 OOM 是否真正解决）。
3. 一月真实结算需在月末执行前再次确认风险仍为 `VERIFIED`/`VERIFIED_WITH_ACCEPTED_HISTORY` 且 `JANUARY_SETTLEMENT_PIN=fea6...` 一致；模拟通过不等于真实结算已发生。
4. 宿主机巡检剩余业务告警（7 条旧登记接替实例、sampler json-file、14 天窗口至 01-12、历史日志错误）如需清理，应单独评估登记表/compose logging，不影响本次核心稳定性收口。
5. AI Tuner 后台 lane 仍有本地预算让路（约 17 条日志行/小时）；主采样与归因核心已无让路，未扩大额度。
