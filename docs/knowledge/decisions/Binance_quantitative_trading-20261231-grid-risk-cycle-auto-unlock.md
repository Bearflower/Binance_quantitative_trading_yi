---
id: Binance_quantitative_trading-20261231-grid-risk-cycle-auto-unlock
类型: decision
项目: Binance_quantitative_trading
标题: 网格回撤锁改为风险周期解锁：仅纯 drawdown 锁自动开新周期，日基线不重置
日期: 2026-12-31
标签: [grid, 风控, 回撤锁, risk_cycle, 自动解锁, schema迁移, fail-closed]
任务标识: grid_risk_cycle_unlock_2026-12-31
状态: 已采纳（已部署，schema 6 已迁移；生产未触发解锁）
审查: 待审查
---

# 网格回撤锁改为风险周期解锁

## 背景

网格执行器账本 schema 5 的历史风险峰值是**全表历史峰值**（`equity_checkpoint.baseline_verified=1` 的最大 `peak_equity`），且只有单调上升、没有任何降档路径。2026-12 期间峰值记录为 `303.35221400`，权益回落到 `273.28803709`，回撤 `30.064 USDT` 越过 `GRID_MAX_DRAWDOWN_USDT=30`，执行器置 `LOCKED`、`lock_reason` 为 `risk: drawdown_usdt`。

这条锁在设计上是「人工核实后解锁」，但实现里还有两个结构性障碍叠在一起：一是 `_waiting_for_operator` 在 `LOCKED` 且无 active epoch 时让主循环停在等待分支，`stream_task` 永不启动、`stream.ready` 永不成立；二是旧峰值口径下即使人工作出解锁，下一次 `assess_risk` 仍会用同一条历史峰值重算同一条回撤，立刻再锁。因此这条锁在事实上**没有恢复路径**，只能靠人工改库或重启进程绕过，而这正是禁止动作。

具体现象与根因见[问题条目](../issues/Binance_quantitative_trading-20261231-grid-drawdown-lock-no-recovery-path.md)。

## 备选方案

- **A：保持全部人工解锁**，运维核实空仓与权益后手工解锁。放弃——旧峰值口径不改，解锁后下一次风险轮次立即用同一历史峰值重算同一回撤并再次锁定，人工动作没有持久效果；继续依赖改库/重启等于作废锁定语义。
- **B：调高 `GRID_MAX_DRAWDOWN_USDT`，或在解锁时把峰值重置为当前权益（无周期记录）**。放弃——前者是放宽硬限额，等于用配置绕过风控；后者会丢掉「旧峰值、旧回撤、旧锁因、触发信号」的证据，无法事后复核解锁是否合理。
- **C：引入风险周期（risk_cycle），把峰值口径周期化，只对纯回撤锁开放受限自动解锁**。采用。

## 决策

采用 C，要点如下：

1. **只对纯回撤锁开放**：`engine_state.state=LOCKED`、`lock_reason` 精确等于 `risk: drawdown_usdt`，且 `schema_meta.grid_lock_origin.reason` 同为该值；`grid_lock_origin` 缺失或读取器不可用一律 fail-closed。`daily_usdt`、`account_transfer`、`UNKNOWN_LOCKED`、混合原因锁、operator 锁与技术锁不进该路径，保持人工或既有技术恢复。
2. **解锁前置条件全部满足才动作**：无 active epoch、无普通/条件挂单、无保护、最新轮次 `CLOSED`、用户流 `ready`、读恢复已 drain、账本逐笔对账摘要一致、账户身份一致、风险判定 `EXIT_LOCKED` 且 `reasons` 恰为 `("drawdown_usdt",)`、日亏 < 15 USDT、锁后存在新鲜可执行且可行、K 线新鲜的开仓信号；原语内部再核 `updated_at_ms` 与锁定时刻一致、触发信号 rowid 新于游标、恢复时刻晚于锁定时刻。
3. **峰值口径周期化**：解锁时新建 `risk_cycle` 行，`initial_peak_equity = max(当前权益, 当日基线)`；取峰值只在该周期内（`cycle.initial_peak` 与 `equity_checkpoint.cycle_id` 属于该周期的 checkpoint 取最大，且不低于当日基线）。
4. **旧周期证据只归档**：`risk_cycle` 表只 INSERT（不 UPDATE/DELETE），保留旧峰值、旧回撤、旧 `lock_reason`、触发决策与时刻、对账摘要、账户身份；另写 `grid_risk_cycle_unlock:<cycle_id>` 审计。
5. **信号屏障收敛在触发信号**：`risk_cycle_unlock_cutoff_ms = max(锁定时刻, 触发信号时间-1, 既有 cutoff)`，只放行触发信号本身，挡掉全部锁前/锁中旧信号。
6. **日基线不放宽**：当日 15 USDT 日亏基线仍按北京时间日从 `equity_checkpoint` 取，不因新周期重置；本轮不重放既有 83 条历史决策。
7. **可观测与可关停**：解锁成功发飞书通知（新周期 ID、旧峰值、回撤、日亏、触发信号、cutoff），通知失败不回滚；`GRID_AUTO_UNLOCK_RISK_CYCLE` 默认 `true`，`false` 为 kill switch，非法取值启动报错。

## 理由

- 让「回撤锁」恢复**语义上的可恢复性**：恢复靠新周期与新鲜信号，不靠删账本、改游标或重启进程。
- 保留全部证据链：旧周期只追加不覆盖，解锁事实可用 `risk_cycle` + 审计行 + 飞书通知三方对齐。
- 收窄自动路径的攻击面：只承认纯回撤锁，混合原因（如回撤 + 日亏并列）直接排除，避免「用周期化顺手洗掉日亏锁或账户划转锁」。
- 不放宽任何硬限额：`GRID_MAX_DRAWDOWN_USDT`、`GRID_MAX_DAILY_LOSS_USDT` 与其余门禁不变，新周期只把「历史峰值」这一段口径切分。

## 后果与边界

- **峰值口径变为周期化**：风险峰值不再等于全表历史峰值，而是当前周期峰值。对账、复盘与看板解读必须用 `risk_cycle` 分段，不能拿旧全表峰值口径直接对比。
- **旧镜像回滚会再锁**：schema 5 代码不认识 `risk_cycle`、仍按全表历史峰值算，峰值会重新压回 `303.35221400` 并立即再次 `LOCKED`；回滚只用于恢复代码，不是解除锁定的手段。
- **`unlock_risk_cycle` 是受限原语**：它内部用受控 `UPDATE` 绕过 `set_engine_state` 的「`LOCKED` 需显式解锁」保护，仅供本自动路径与严格校验后调用；普通状态迁移仍必须走 `set_engine_state`。
- **仅覆盖 drawdown 锁**：日亏锁、账户划转锁、未知原因锁、operator 锁与技术锁的解锁流程与人工审计要求不变。
- **迁移是硬前置**：schema 5→6 必须先迁移后启动，且 `grid-strategy`（信号生产者复用 `DecisionStore`）与 `grid-executor` 同镜像同批，混版会启动失败；迁移本身不改既有 checkpoint、不推进游标、不改 `engine_state`/`lock_reason`。
- **已部署但未触发解锁**：`b6ea618b` 首发（`deploy_id=00015002`）因维护禁用态未拉取新 grid 镜像，生产仍 v5；`d51a68e5`（`deploy_id=00015101`）在禁用态分支补 `docker pull` 后，镜像与账本 v6 均已落地。当前生产仍 `LOCKED`、`risk_cycle` 0 行、grid 组件禁用，自动解锁尚无真实样本。

## 验证与证据

- 新增 `tests/test_grid_execution/test_risk_cycle_unlock.py` 34 项 + `test_risk_tracker.py` / `test_store.py` 补充 13 项，合计 47 个用例；`tests/test_grid_execution` 本机 `740 passed, 1 skipped`（2026-12-31）。
- 生产核对（2026-12-31）：`trading-grid:latest` = `sha256:5b9f2ca4…`（2026-12-31 00:38:55 UTC 构建）；账本 `/root/trading_system/data/grid/grid_execution_classic_89160896.sqlite3` 已 `version=6`，`risk_cycle` 表与 `equity_checkpoint.cycle_id` 存在；`engine_state` 仍 `LOCKED` / `risk: drawdown_usdt`（`updated_at_ms=1797975092995`），`risk_cycle` 0 行、无 `risk_cycle_unlock_cutoff_ms`、峰值仍 `303.35221400`。
- 代码位置：[store.py](../../../strategies/grid/execution/store.py) 的 `_ensure_risk_cycle_schema` / `migrate` / `unlock_risk_cycle`；[risk_tracker.py](../../../strategies/grid/execution/risk_tracker.py) 的周期峰值分支；[main.py](../../../strategies/grid/execution/main.py) 的 `_is_auto_unlock_lock` / `_waiting_for_operator` / `_maybe_auto_unlock_risk_cycle`；[position_recovery.py](../../../strategies/grid/execution/position_recovery.py) 的 `verify_identity`；[docker-compose.yml](../../../docker-compose.yml) 与 [.env.example](../../../.env.example) 的 `GRID_AUTO_UNLOCK_RISK_CYCLE`。
- 部署口径：[ETHUSDT 独立子账户订单网格执行器](../../deployment/grid-order-executor.md)（自动运行门禁、风险周期、schema 5→6 迁移与回滚、2026-12-31 本地验证与部署记录）。

**AI 归纳，仅供参考：** 「峰值只增不减 + 单一历史口径」和「锁只能人工解」叠在一起时，人工解锁在数学上无效——必须先让口径可周期化，再谈解锁。

## 关联

- 问题：[网格回撤锁无恢复路径](../issues/Binance_quantitative_trading-20261231-grid-drawdown-lock-no-recovery-path.md)
- 前置口径：[显式 USDT 风险限额取代旧百分比](../issues/2026-12-05-grid-explicit-usdt-risk-limits.md)（本条只重置峰值口径，绝对限额与「不得重置日基线」的要求不变）
- 相邻教训：[DB schema 迁移晚于 docker up -d](../issues/Binance_quantitative_trading-20261009-schema-migrate-before-up.md)
- 每日变更：[2026-12-31](../changelog/2026-12-31.md)
