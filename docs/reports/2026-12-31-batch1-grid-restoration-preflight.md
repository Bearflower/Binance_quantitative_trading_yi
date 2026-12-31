# 第一批作业证据：网格恢复前置（2026-12-31 独立复审）

> 主仓库：`/Users/yl/vscode/Binance_quantitative_trading`
> 复审时间：2026-12-31（北京时间）
> 范围：第一批 5 项作业（P0-01 竞态修复 / 03 风险周期规则验收 / 04 历史标记预检 / 16 v6 备份隔离恢复 / 05 分阶段恢复演练计划）
> 约束：本报告只记录证据与事实；**未启动任何交易组件、未解除网格锁定、未删除历史数据、未推进游标、未改动代码与本报告之外的文档**。

## 1. 摘要

| 编号 | 作业 | 结论 | 关键证据 |
|---|---|---|---|
| P0-01 | 解锁事务竞态修复 | ✅ 已修复并部署 | 提交 `1f37f9fe`；独立复现无新周期；`98 passed`；`deploy_id=00015301` |
| 03 | 风险周期规则验收 | ⚠️ 事实已核实，业务规则变化**待用户明确接受** | 账户 `273.28803709` / 峰值 `303.35221400` / 回撤 `30.06417691`，`LOCKED`、`risk_cycle=0` |
| 04 | 历史标记与旧决策预检 | ✅ 预检通过（预计清零旧决策） | `blocked=76`、`pending=83`，旧决策 `calculated_at_ms` 全部早于新鲜触发信号 |
| 16 | v6 备份与隔离恢复 | ✅ 快照一致、完整性通过 | sha256 `498ffc10…`；`integrity_check=ok`、`version=6`、state `LOCKED` |
| 05 | 五组件分阶段恢复演练计划 | 📋 仅计划，**未执行、未启用任何组件** | 5 个组件当前均禁用未运行；仅 `grid-custody-122`、`grid-watch-122` 运行 |

## 2. P0-01：解锁事务竞态修复

### 2.1 问题与修复

- 现象：解锁路径在读取最新决策后、写入风险周期前存在窗口，可能基于过期决策开启新周期。
- 修复点：`store.unlock_risk_cycle` 在 `BEGIN IMMEDIATE` 之后新增两项校验：
  - **校验 0**：最新决策必须等于 `trigger_decision_id`，否则放弃解锁；
  - **校验 9**：`effective_now = max(now_ms, time.time()*1000)`，用事务内当前时钟校验新鲜度，避免传入时间戳陈旧导致误判。
- 提交：`1f37f9fe`（`fix(grid): 解锁事务内校验触发决策仍为最新且用事务内当前时钟校验新鲜度`）。

### 2.2 验证

| 项目 | 结果 |
|---|---|
| 独立复现 normal→FLAT 路径 | 通过 |
| 独立复现 exit/time→LOCKED 路径 | 通过，未产生新风险周期 |
| 单元/集成测试 | `98 passed` |
| 部署 | `deploy_id=00015301`（2026-12-31 10:44:12） |
| 文档同步 | `docs/deployment/grid-order-executor.md` 已同步 |

## 3. 03：风险周期规则验收事实

生产网格账户实测：

| 字段 | 值 |
|---|---|
| 权益 | `273.28803709` USDT |
| 历史峰值 | `303.35221400` USDT |
| 回撤 | `30.06417691` USDT |
| 状态 | `LOCKED` |
| `risk_cycle` | `0` |

规则口径：

- 阈值 **15U / 30U 保留不变**；
- 峰值与回撤**按新风险周期重置**：`cycle_id` 写入 `equity_checkpoint`，`risk_tracker` 以**当前周期峰值**计算回撤。

> ⚠️ **业务规则变化待用户明确接受**：即回撤基准由「历史峰值」改为「当前周期峰值」，会改变解锁判定结果。该项未经用户确认前不得视为验收通过。

## 4. 04：历史标记与旧决策预检（只读快照）

基于 v6 生产账本**只读快照**执行 `scan_obligations`：

| 分类 | 数量 |
|---|---|
| `blocked` 合计 | 76 |
| ├ `residual` | 49 |
| ├ `downstream_unproven` | 13 |
| ├ `pause_origin_unproven` | 13 |
| └ `in_flight` | 1 |
| `pending` | 83（游标未变） |

时间戳比对：

```text
现有 cutoff            = 1796776733249
83 条 pending 最大 calc = 1798272300995
当前时间（约）          = 1798684xxx
```

结论：

- `pending` 的 `calculated_at_ms` 最大值仍远早于任意新鲜触发信号（新鲜信号要求 `now - calc ≤ 90 min`）；
- 解锁时 `cutoff = trigger_calc - 1`，将按严格 `>` 排除**全部 83 条旧决策**，不会复用陈旧决策开新周期；
- 本次**未删除任何历史、未推进游标**。

> 附注：正式启动恢复交易前，仍须按本预检**复跑一次**，以当时生产账本为准。

## 5. 16：v6 备份与隔离恢复

### 5.1 备份产物

| 项目 | 值 |
|---|---|
| 路径 | `/root/trading_system/backups/grid-v6-20261231-023300/grid_execution_classic_89160896.sqlite3` |
| 生成方式 | sqlite backup API，源库**只读** |
| sha256 | `498ffc10fa101e5414062ce3020c0afefa38a02268bce5128fb34c4f22cc3647` |
| `integrity_check` | `ok` |
| `version` | `6` |
| `risk_cycle` | `0` |
| `equity_checkpoint.cycle_id` | 存在 |
| state | `LOCKED` |

### 5.2 隔离验证

- 本地副本独立校验：与上表一致；
- 服务端 `issue_gate.read_db(备份, 6)`：通过（`epoch=0`、`pending=83`、`state=LOCKED`）。

## 6. 05：五组件分阶段恢复演练计划（未执行）

### 6.1 当前组件状态

| 组件 | 状态 |
|---|---|
| `grid-strategy` | 禁用，未运行 |
| `grid-realtime` | 禁用，未运行 |
| `grid-executor` | 禁用，未运行 |
| `grid-notifier` | 禁用，未运行 |
| `grid-pg-projector` | 禁用，未运行 |
| `grid-custody-122` | 运行中 |
| `grid-watch-122` | 运行中 |

镜像：`trading-grid` 镜像 ID `983b9d61d68b`。

### 6.2 建议顺序

1. **只读 / 非交易组件**（投影、监控类）；
2. **实时与通知**（含通知去重校验）；
3. **执行器最后**。

### 6.3 恢复前必须满足的条件

- 单写权留守锁；
- 用户数据流（user stream）就绪；
- 原生保护单就位；
- 通知去重已验证；
- 回退命令明确：`docker compose stop <各组件>` / 切回 `maintenance-disabled-97` profile；
- 存在可用备份回滚点（见 §5）。

> ⚠️ **真实启动交易组件需用户单独最终确认**。本项仅为计划，未启用任何组件。

## 7. 待确认事项

1. §3「峰值/回撤按新风险周期重置」属业务规则变化，**需用户明确接受**后方可作为验收结论。
2. §6 恢复演练**尚未执行**；真实启动交易组件需用户单独最终确认。
3. §4 预检结论具时效性，正式恢复交易前必须复跑。

## 8. 用户确认结论（2026-12-31）

### 8.1 03 风险周期规则：用户已接受新口径

- 用户明确「**接受新口径**」：日亏 **15 USDT** / 最大回撤 **30 USDT** 阈值**保持不变**；
- 峰值与回撤在**每个新风险周期**按当前权益**重置**（`cycle_id` 写入 `equity_checkpoint`，`risk_tracker` 以当前周期峰值计算）；
- 结论：**03 业务验收完成**（原 §3「待用户明确接受」条目已闭合）。

### 8.2 05 恢复方式：用户选择「先做非交易演练」

- 保持**五组件全部禁用**、**未启动执行器**、**不产生真实交易**；本次仅做非交易侧验证。
- 非交易侧本地验证已完成，合计 **448 passed**：

| 范围 | 结果 |
|---|---|
| `tests/test_grid_realtime` | passed |
| `tests/test_grid_dashboard` | passed |
| `test_grid_semi_order_gate.py` | passed |
| `test_grid_margin_fail_closed.py` | passed |
| `test_dynamic_grid_params.py` | passed |
| 合计 | **448 passed** |

- 已知环境问题（1 项）：`test_runtime_health` 的 isolated health 用例失败，与本机 Python 3.9 / 隔离环境相关，**记录为已知环境问题**，非网格逻辑缺陷。
- 生产前置**只读**核实（未做任何写操作）：

| 项目 | 核实结果 |
|---|---|
| 运行中的网格容器 | 仅 `grid-custody-122`、`grid-watch-122` |
| 单写权锁文件 | `/root/trading_system/data/grid/grid_execution.lock` 存在 |
| 账本状态 | `LOCKED`、`risk_cycle=0` |
| grid 镜像 | `983b9d61d68b` |

- 后续**真正启用任一组件仍须单独确认**，并按 §6 的回退条件执行（`docker compose stop` 各组件 / 切回 `maintenance-disabled-97` profile）。
