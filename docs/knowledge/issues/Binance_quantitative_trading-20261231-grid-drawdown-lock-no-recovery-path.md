---
id: Binance_quantitative_trading-20261231-grid-drawdown-lock-no-recovery-path
类型: issue
项目: Binance_quantitative_trading
标题: 网格回撤锁进入无恢复路径：等待分支挡住用户流 + 全表历史峰值永久锁死
日期: 2026-12-31
标签: [bug, grid, 回撤锁, risk_cycle, 用户流, 历史峰值, fail-closed, schema迁移]
任务标识: grid_risk_cycle_unlock_2026-12-31
状态: 已部署（schema 6 已迁移），生产未触发解锁
审查: 待审查
---

# 网格回撤锁进入无恢复路径

## 现象

- ETHUSDT 独立子账户网格执行器进入 `engine_state.state=LOCKED`，`lock_reason=risk: drawdown_usdt`。
- 现场数据：历史峰值 `303.35221400`，权益 `273.28803709`，回撤 `30.064 USDT`，越过 `GRID_MAX_DRAWDOWN_USDT=30`（绝对限额口径见[显式 USDT 风险限额](./2026-12-05-grid-explicit-usdt-risk-limits.md)）。
- 后续出现新的震荡信号也不会解除锁定；执行器停在锁定态，长时间无新轮次。人工解锁若只改状态，下一轮风险判定立刻再锁。

## 根因

1. **等待分支挡住用户流**：`_waiting_for_operator` 在 `LOCKED` 且无 active epoch、`can_recover` 为假时返回真，`run_forever` 因此停在 `tick()` 循环里，`stream_task` 永不启动，`stream.ready` 永不成立。凡是要靠「用户流就绪」才能成立的动作（技术锁恢复、任何基于新鲜信号的判断）都被这一层循环困住。
2. **历史峰值只增不减**：schema 5 的风险峰值取 `equity_checkpoint.baseline_verified=1` 的全表最大 `peak_equity`（外加 continuity 峰值），没有任何降档或分段路径。即使人工把状态改为 `FLAT`，下一轮 `assess_risk` 仍用同一条历史峰值重算同一条 `30.064` 回撤并再次 `LOCKED`，人工解锁在数学上无效。
3. **两条叠乘即无恢复路径**：没有代码路径能同时满足「流就绪」与「峰值不再超限」，于是只剩下被明令禁止的手段（删账本、改游标、重启进程）。

## 修复

1. **风险周期（schema 6）**：新增 `risk_cycle` 表与 `equity_checkpoint.cycle_id` 列；峰值口径改为当前周期峰值（`cycle.initial_peak` 与周期内 checkpoint 峰值取最大，且不低于当日基线），旧周期峰值/回撤/`lock_reason`/触发信号只归档只读（仅 INSERT）。
2. **受限自动解锁**：仅纯回撤锁（`lock_reason` 与 `grid_lock_origin.reason` 同为 `risk: drawdown_usdt`，缺失 fail-closed）进入 `_maybe_auto_unlock_risk_cycle`；要求无 active epoch、无普通/条件挂单、无保护、旧轮次 `CLOSED`、`stream.ready`、读恢复已 drain、逐笔对账摘要一致、账户身份一致、`EXIT_LOCKED` 且原因恰为回撤、日亏 < 15 USDT、锁后存在新鲜可执行且可行、K 线新鲜的信号。
3. **等待分支放行纯回撤锁**：`_waiting_for_operator` 排除纯回撤锁，使 `stream_task` 能启动、`stream.ready` 能成立；其余锁的等待语义不变。
4. **信号屏障**：`risk_cycle_unlock_cutoff_ms = max(锁定时刻, 触发信号时间-1, 既有 cutoff)`，只放行触发信号，锁前/锁中旧信号全部挡住；既有 83 条历史决策不重放，游标不推进。
5. **原子解锁原语**：`unlock_risk_cycle` 在单事务内归档周期、置 `FLAT`、写 cutoff、写审计（`grid_risk_cycle_unlock:<cycle_id>`），任一校验失败整笔回滚，不留部分写入。
6. **可观测与可关停**：解锁成功发飞书通知，通知失败不回滚；`GRID_AUTO_UNLOCK_RISK_CYCLE` 默认 `true`，`false` 为 kill switch，非法取值启动报错。

## 验证

- 本机测试：新增 `tests/test_grid_execution/test_risk_cycle_unlock.py` 34 项，`test_risk_tracker.py` / `test_store.py` 补充 13 项，合计 47 个用例；`tests/test_grid_execution` 实跑 `740 passed, 1 skipped`（2026-12-31）。
- 覆盖：v5→v6 迁移（全新库 / v5 升级保留历史 / 幂等 / 未知版本拒绝）、解锁成功与回滚矩阵、cutoff 只放行触发信号、`_waiting_for_operator` 放行纯回撤锁、读恢复 drain（含不彻底）、失败退避、读不可用上抛、通知失败不回滚、解锁后技术锁不得二次自动解锁、重启后识别周期并挡旧信号、新周期内重新累计回撤。
- 代码位置：[main.py](../../../strategies/grid/execution/main.py) 的 `_is_auto_unlock_lock` / `_waiting_for_operator` / `_maybe_auto_unlock_risk_cycle`；[store.py](../../../strategies/grid/execution/store.py) 的 `_ensure_risk_cycle_schema` / `unlock_risk_cycle` / `signal_cutoff_ms`；[risk_tracker.py](../../../strategies/grid/execution/risk_tracker.py) 的周期峰值分支；[position_recovery.py](../../../strategies/grid/execution/position_recovery.py) 的 `verify_identity`。
- 部署与生产核对（2026-12-31）：`b6ea618b`（feat，Actions run `52871597524`，`deploy_id=00015002`）部署成功，但维护禁用态未拉取新 grid 镜像，生产账本仍 v5；`d51a68e5`（fix：禁用态先 `docker pull` 再跑账本迁移，Actions run `52873474803`，`deploy_id=00015101`）部署成功后，`trading-grid:latest` 为 `sha256:5b9f2ca4…`（2026-12-31 00:38:55 UTC 构建），账本 `/root/trading_system/data/grid/grid_execution_classic_89160896.sqlite3` 已 `version=6`，`risk_cycle` 表与 `equity_checkpoint.cycle_id` 存在；`engine_state` 仍 `LOCKED` / `risk: drawdown_usdt`（`updated_at_ms=1797975092995`），`risk_cycle` 0 行、无 `risk_cycle_unlock_cutoff_ms`、峰值仍 `303.35221400`。
- 剩余缺口：grid 五个交易组件仍禁用、`grid-executor` 容器未运行，**自动解锁未触发，无真实解锁样本**；生产侧 `303.35221400` / `273.28803709` 与 83 条决策为现场事实，文档侧未独立复跑生产库。

## 适用范围与修订

- 适用：ETHUSDT 独立子账户网格执行器（`strategies/grid/execution/`）与合作信号账本（`grid-strategy` 经 `DecisionStore` 读同一 SQLite）。
- 不适用：网格实时行情、看板回撤口径（看板是资金段分段口径，与执行器峰值口径是两套独立定义，本条不改看板）。
- 修订：2026-12-31 首次沉淀；无替代条目。

## 教训

- 「锁定只能人工解」需要同时检查**解锁后的下一次判定**是否还会落到同一条锁；否则人工解锁只是重放同一条结论（AI 归纳，仅供参考）。
- 「等待人工」的主循环若与「判定所需证据」共用同一条就绪条件，容易构成自锁：等待流就绪、又要求流就绪才退出等待（AI 归纳，仅供参考）。

## 关联

- 决策：[网格回撤锁改为风险周期解锁](../decisions/Binance_quantitative_trading-20261231-grid-risk-cycle-auto-unlock.md)
- 前置口径：[显式 USDT 风险限额](./2026-12-05-grid-explicit-usdt-risk-limits.md)
- 部署口径：[ETHUSDT 独立子账户订单网格执行器](../../deployment/grid-order-executor.md)
- 每日变更：[2026-12-31](../changelog/2026-12-31.md)
