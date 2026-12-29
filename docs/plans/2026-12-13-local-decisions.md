# 阶段 4 本地策略入口与等价验证

本次从四类策略入口分离了不需要访问交易所和数据库的判断。保留原有执行器、授权、委托意图、保护、未知结果核验及重启恢复路径。验证范围限于本地固定场景、现有回归和一次性 PostgreSQL 测试库，没有连接生产环境或发单。

## 接入位置与行为边界

| 入口 | 判断位置 | 保留的执行顺序与边界 |
| --- | --- | --- |
| 网格 | 沿用 `strategies/grid/execution/planner.py` 的 `build_plan` | 校验固定网格的价格和数量、跳过市价档、全计划金额及保证金、止损向外取整、整单超限拒绝。网格源码未改。 |
| MTPCS 原版与激进版 | `shared/strategy_decisions.py` | 先处理熔断，再按无仓或已清仓、反向、已分批止盈、需查浮盈分派。保留原拒绝日志字段和 `skip_reason`。激进版频率状态与风险政策仍最先检查，只有新开仓经过 STOP 证据闸门。 |
| HRS | `strategies/hrs/strategy.py` 内的 `_partition_signals` | 落库、超时过滤、组合熔断之后，先空后多各分桶一次。调用原有模式和来源判定，保持对象引用与桶内顺序。先处理实盘冲突，再处理影子，最后汇总。 |
| 新币 | `strategies/new_coin/entry_decisions.py` | 待结算和暂停先行，已交易优先于永久黑名单，两者均早于 UTC 换日。换日后再检查额度。首次报价与执行前复查共用固定高点，只有严格超过才触发反弹判断。保留影子记录、成交均价回填和成功后计数。 |

MTPCS 对无报价、入场价缺失或非正的原有浮盈判定仍返回放行。入场价不可用时继续跳过行情读取。这里仅保留既有策略语义，其他授权、持仓和保护检查仍然执行。新币执行器返回成交未知时，入口继续透传其原因，不写成功状态。

## 回放与回归

固定场景在 `tests/test_strategies/test_decision_equivalence.py`。基准为 `8b07cfec2883fad56153f6e487306f884bb54fd7` 的四份策略入口，网格使用未修改的计划器。初版 39 项在修改前后分别跑通。补充日志字段、HRS 分类调用顺序及非正参照后，使用本地 Git 对象在独立 Python 进程中载入旧入口，最终同一套 41 项在基准和现版本各通过 41 项。测试预期直接指定动作、原因、参数、输出和状态，日常运行无需 Git 历史。

```bash
python -m pytest -q tests/test_strategies/test_decision_equivalence.py
```

Python 3.11 下，固定场景覆盖两个新增判断模块全部 47 条可执行语句和 18 条分支，HRS 分桶函数全部可执行行均有命中。覆盖数字只针对所述函数和模块。

扩大回归共通过 **1624 项，无跳过**。测试进程仅允许连接临时 PostgreSQL 16 的本机回环随机端口，两个测试库分别使用 `HRS_TEST_POSTGRES_DSN` 和 `ENTRY_ACTIVITY_TEST_DSN`。HRS 的权限测试要求表所有者为 `postgres`，首次使用 `tester` 时该断言失败。以 `postgres` 初始化新的隔离集群后全套通过，未放宽断言，测试集群已关闭并清理。以下为测试选择范围，仅适用于上述一次性测试库。

```bash
python -m pytest -q -rs --tb=short \
  tests/test_strategies/test_{decision_equivalence,aggr*,btc_eth*,mtpcs*,hrs_decision_capture,hrs_replay_core,hrs_admission_wiring,hrs_safety_review_regressions,hrs_entry_capture,new_coin*,shadow*,close_failure_keeps_hard_stop,fill_fact_consistency,daily_reservation_reconciliation}.py \
  tests/test_grid_execution tests/test_newcoin_hrs_fixes tests/test_mtpcs_fixes \
  tests/test_aggressive_frequency_readiness.py tests/test_hrs_close_completeness_review.py
```

## 身份与验收范围

- HRS 分桶留在原有 `GUARD_FILES` 所覆盖的文件中，没有新增外部判断依赖。修改后的策略文件摘要已变化，旧证书不能证明新代码已获准。未修改证书或授权清单。
- 两份 MTPCS 入口在本轮修改前已与 `shadow/entry_ledger.py` 的研究冻结摘要不同。冻结身份和拒绝混用的校验均保留。上述回放不向旧研究账本追加样本。
- 本次验证覆盖策略入口、固定计划与关联执行恢复回归。没有进行生产历史样本全量比对、真实交易所验证、发布或恢复交易。
