# ETHUSDT 独立子账户订单网格执行器

本执行器读取 V2.5.5 网格信号，使用独立 PM 或经典 USDⓈ-M 子账户的 ETHUSDT 永续合约普通订单执行**单向净仓中性网格**。它不调用币安内置网格模块，不改变市场状态、网格参数和重建规则。Compose `grid-executor` profile 默认不启动，`GRID_EXECUTION_MODE` 默认 `off`。PM 不提供本项目可用的测试网路径，本执行器只接受 `off` 或 `live`。

## 2026-11-11 的 PM 发布记录

- 网格信号代码已通过专用 `grid-pm-oneway` CI 定向发布；[运行记录](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/43000314975) 成功，生产 pin 为 `4faafd876832e6b87dd7265a37a6fe203eb3d019`。只有 `grid-strategy` 容器身份改变，执行账本已迁移至 schema 5；执行器容器不存在。
- 子账号 PM 已切至**单向持仓**，ETHUSDT 为 `CROSSED`、5 倍杠杆；仓位、普通挂单和条件单均为空。币安对 10 倍请求返回 `-4421`；普通用户新子账号有 5 倍上限，故经用户确认按 5 倍推进。
- 300 USDT 仍位于该子账号现货钱包；PM `accountEquity=0`、`totalAvailableBalance=0`。现有 API 的 `permitsUniversalTransfer=false`，尚未提交划转或订单。
- 服务器私密风控配置：最大保证金 240 USDT、最大名义本金 2400 USDT、单日亏损 15 USDT、最大回撤 30 USDT、最多 7 笔挂单、账户杠杆 5 倍；`GRID_EXECUTION_MODE=off`。在 5 倍和 240 USDT 保证金上限下，实际名义敞口还受约 1200 USDT 的更紧约束。

当时的账户资金不足以开网格。执行器要求单向持仓 `dualSidePosition=false`，且 PM 有足额可用抵押权益；模式不符或资金不足时锁定新增敞口。执行器不会自动切换持仓模式、改变杠杆、划转现货资金或补足限额。

## 本地验证

- 合并最新主线后的网格、共享、定向发布、相关策略与归因回归：`1001 passed, 1 skipped`（2026-11-11）。
- 模拟交易所周期覆盖建网格、成交与相邻格配对、暂停、退出及自动重建。PM 契约测试覆盖 `/papi` 路由、单向模式门禁、空仓 `positionRisk=[]`、PM 权益字段、条件单取消回执及按时间窗口回补成交。
- 本地模拟和只读 API 核验不能证明真实写接口已通过。

## 实盘启用前的账号与参数

专用子账号仅运行这一套 ETHUSDT 网格；不得存在无法归属的 ETHUSDT 普通单、条件单或仓位。账号已切换为单向持仓，ETHUSDT 保持 `CROSSED` 且杠杆与 `GRID_EXPECTED_LEVERAGE=5` 一致。300 USDT 当前仍在现货钱包，须先转入同一子账号的 PM 钱包并只读确认 `accountEquity` 与 `totalAvailableBalance` 非零；这不是转入普通 U 本位合约钱包。切换模式和资金划转不由执行器代做。

生产配置需显式提供 `GRID_SUBACCOUNT_API_KEY`、`GRID_SUBACCOUNT_API_SECRET`、`GRID_MAX_MARGIN_USDT`、`GRID_MAX_NOTIONAL_USDT`、`GRID_MAX_DAILY_LOSS_USDT`、`GRID_MAX_DRAWDOWN_USDT`、`GRID_MAX_OPEN_ORDERS`、`GRID_EXPECTED_LEVERAGE`；所有资金与亏损限额必须是独立确定的正值，不能从策略建议保证金推导。密钥仅经服务器私有环境注入，不写入代码、日志或文档。

`GRID_AUTO_UNLOCK_RISK_CYCLE` 是风险周期自动解锁开关，默认 `true`（见「自动运行门禁」与「风险周期」两节）；只有需要人工接管全部风险锁时才设为 `false`，此时它起 kill switch 作用。取值不是 `true`/`false`（大小写与首尾空白归一后）时执行器启动即报错，不做静默兜底。

`GRID_EXECUTOR_DEPLOY_ENABLED` 保持 `false`，直到资金和限额均确认，且有人值守的小额实盘验收通过。已发布的 `executor.json` 只保存默认关闭的 Compose profile，不创建执行器容器；后续启用须另行受控发布。验收应记录脱敏订单事实，验证 PM `GTX` 挂单、真实成交配对、PM `STOP_MARKET closePosition` 保护、撤单竞争、`BOTH/reduceOnly` 平仓、PM 用户流和 REST 对账、重连后的成交补录。任一写请求结果未知时，按客户端订单号查询，不能直接重发。

## 自动运行门禁

确认目标镜像与 SQLite schema 版本（当前 **v6**，见「账本 schema 5→6 迁移与回滚」）、子账号身份、账户模式、PM 可用权益、风险硬限额和完整小额验收结果后才可启用自动运行。风险锁定后需人工核实订单、仓位、保护及权益事实，并记录解锁原因；唯一例外是「纯回撤锁」的风险周期解锁（下一小节），其余风险锁都不会因新的震荡信号自动解除 `LOCKED`。不得靠删账本、改游标或重启进程绕过锁定。

本项目知识库记录过两类直接相关事故：PM `positionRisk` 可能混入其他策略仓位，故账户数据不得直接等同于本策略所有权；V2.5.5 的“张”与 ETH 单位曾造成 100 倍可行性误判，交易数量必须统一按 ETH 和交易所实时过滤器校验。

### 纯回撤锁的自动风险周期解锁（2026-12-31 修订）

只有同时满足下列全部条件，执行器才会自动解锁；任一项不满足即保持 `LOCKED`，不 ack 信号、不推进执行游标、不产生部分写入：

1. **锁身份为纯回撤锁**：`engine_state.state=LOCKED`、`lock_reason` 精确等于 `risk: drawdown_usdt`，且 `schema_meta.grid_lock_origin.reason` 同为 `risk: drawdown_usdt`；`grid_lock_origin` 缺失或读取器不可用一律 **fail-closed**（保持锁定）。
2. 无 active epoch（`active_epoch_id()` 为空）。
3. 无普通/反向挂单（`order_intent` 无活动状态行）、无保护单（`protection` 无活动状态行，保护即 PM 条件单）。
4. 最新轮次存在且状态为 `CLOSED`（空仓且从未开过网格同样保持锁定）。
5. 用户流就绪（`stream.ready`）；读恢复已结束，且锁定期落盘的读恢复事件被 drain 干净（drain 不彻底则退避重试，不解锁）。
6. 账本逐笔对账摘要一致（解锁原语内二次比对，期间变化即整体回滚）。
7. 账户身份与账本绑定一致（与既有技术锁恢复共用 `verify_identity`，不一致按未归属活动中止）。
8. 风险判定为 `EXIT_LOCKED` 且 `reasons` 恰为 `("drawdown_usdt",)`；日亏严格低于 `GRID_MAX_DAILY_LOSS_USDT`（15 USDT），权益、峰值与当日基线均为有限正值。
9. 存在锁后**新鲜**的可执行开仓信号：`calculated_at_ms` 严格晚于锁定时刻与既有信号 cutoff，并通过信号可用性校验（状态可开仓、`executable=true`、`feasibility.feasible=true`）与 K 线新鲜度校验。
10. 原语自带的一致性校验：`engine_state.updated_at_ms` 与锁定时刻一致、触发信号 rowid 严格新于执行游标、恢复时刻严格晚于锁定时刻；`GRID_AUTO_UNLOCK_RISK_CYCLE` 必须为 `true`（缺省即 `true`）。原语新增必填参数 `now_ms`，并含两道事务内屏障（2026-12-31 加固）：
    - **校验 0（写锁后重申最新决策）**：`BEGIN IMMEDIATE` 拿到写锁后的**第一条**操作即重查 `SELECT decision_id FROM decisions ORDER BY rowid DESC LIMIT 1`，该值必须仍等于传入的 `trigger_decision_id`；不等（或表空）即 `RuntimeError` 整体回滚。它闭合「`_finalize_unlock_gate` 通过之后、`BEGIN IMMEDIATE` 之前」被另一连接插入新 `NORMAL_STRONG_TREND` / 退出类决策的窗口。
    - **校验 9（用事务内实际时钟复核）**：`INSERT risk_cycle` 之前以 `effective_now = max(now_ms, int(time.time()*1000))` 重跑 `grid_signal_usable` 与 `grid_candles_current`，取代原先只用调用方 `now_ms` 的口径。它闭合「gate 通过之后、调用原语之前」墙钟前进使 15m K 线超 30min 有效期仍被放行的窗口；生产时钟推进到过期即被拦截，而测试用合成 `now_ms`（未来时间）直调原语时 `effective_now` 仍取 `now_ms`，不会被真实时钟误杀。
    任一项不满足即 `RuntimeError` 整体回滚（不留部分写入）。
11. **提交前最终复核（并发屏障）**：步骤 8–9 的 `_verify_flat` 与 `verify_identity` 是 await 交易所 IO，返回后由 `_finalize_unlock_gate` 以**新的** `now_ms` 逐项复核：最新决策仍为该触发决策且 `calculated_at_ms` 未变、信号仍可用、周期 K 线仍有效、`stream.ready` 仍成立、读恢复无在途任务与残留事件、引擎仍 `LOCKED` 且 `lock_reason` 与 `updated_at_ms` 仍等于锁定时刻、无 active epoch、`grid_lock_origin.reason` 仍为 `risk: drawdown_usdt`。任一不满足即直接返回，不写库、不 ack 信号、不推进 cutoff/游标，也**不设** 30 秒退避（条件恢复后下一 tick 即可重试）；通过后以 `recovered_at_ms` 作为恢复时刻写审计，并把该 `fresh_now_ms` 传给解锁原语做事务内二次核验（原语在写锁后先做校验 0 最新决策重查、再以 `effective_now` 做校验 9 信号新鲜度与 K 线复核，见上条「10.」）。该复核不重做 `trade_history` 对账，账本若在对账期间被污染由 `recovery_journal_digest` 变化触发原语校验失败。

`daily_usdt`、`account_transfer`、`UNKNOWN_LOCKED`、混合原因锁（多 reason 并列）、operator 锁与技术锁**不进入**自动解锁路径：前几类仍按原语义等待人工核实并记录解锁原因，技术锁仍走既有技术恢复（空仓核对 + 对账摘要 + 原子状态迁移），均不因周期化而放松。此前「后续震荡信号不会自动解除 `LOCKED`」的表述只对上述非回撤锁继续成立。

## 风险周期（risk_cycle，schema 6）

schema 6 起，风险峰值口径由「全表历史峰值」改为「当前风险周期峰值」。这是对**只由回撤触发**的锁提供可恢复路径，不删除证据、不放宽限额。

- 解锁时新建一条 `risk_cycle`：新周期 `initial_peak_equity = max(当前权益, 当日基线)`；读取峰值时只取该周期初始峰值与该周期内 checkpoint 峰值的最大值，并保证不低于当日基线（避免 `peak_below_baseline` 引出 `UNKNOWN_LOCKED` 永久死锁）。
- 旧周期的峰值、回撤、`lock_reason` 与触发信号**只归档只读**：`risk_cycle` 表只有 INSERT，没有 UPDATE/DELETE；审计另写 `grid_risk_cycle_unlock:<cycle_id>`，含触发决策、锁定/恢复时刻、cutoff、对账摘要与账户身份。
- 信号屏障：`risk_cycle_unlock_cutoff_ms = max(锁定时刻, 触发信号时间-1, 既有 cutoff)`，`signal_cutoff_ms()` 取 `stop` / `position_recovery` / `risk_cycle_unlock` 三类 cutoff 的最大值。因此只放行本次触发信号，锁定前与锁定期间的旧信号全部被挡住。
- **当日 15 USDT 日亏基线不重置**：`baseline` 仍按北京时间日从 `equity_checkpoint` 取，新周期只重置峰值口径。
- 账本中既有 83 条历史决策不重放、不改写；迁移与解锁都不动 `execution_cursor`、不改既有 checkpoint 行。
- 解锁成功后发飞书通知（新周期 ID、旧峰值、回撤、日亏、触发信号时间、cutoff）；通知失败只记 warning，**不回滚**已提交的解锁。
- `GRID_AUTO_UNLOCK_RISK_CYCLE` 默认 `true`；设为 `false` 即 kill switch，回到「全部风险锁人工解锁」；非法取值启动报错。

## 账本 schema 5→6 迁移与回滚

部署前先备份 SQLite 库（`.sqlite3` 与 `-wal` / `-shm` 一起备份，或先 checkpoint 再整库复制），确认备份可读后再迁移。

```sh
python -m strategies.grid.execution.store --db-path /app/data/grid_execution.sqlite3
```

- 迁移幂等：`CREATE TABLE IF NOT EXISTS risk_cycle`、幂等补 `equity_checkpoint.cycle_id` 列、最后把 `schema_meta.version` 置为 `6`。既有 v5/v6 库可重复执行；其他版本直接 `execution schema version mismatch` 退出。
- 迁移不改既有 `equity_checkpoint` 行、不推进 `execution_cursor`、不改 `engine_state` 与 `lock_reason`（`LOCKED` 保持 `LOCKED`）。
- **必须先迁移再启动/升级，且同批进行**：信号生产者（`grid-strategy` 复用 `DecisionStore`）与 `grid-executor` 同一镜像，新镜像只接受 v6、旧镜像只接受 v5，混版会直接启动失败。部署脚本 **step 3.5** 已在 `up -d` 之前用新镜像执行同一条迁移命令（含维护禁用态下一次性容器读写挂载的路径），这是既有 [schema-migrate-before-up](../knowledge/issues/Binance_quantitative_trading-20261009-schema-migrate-before-up.md) 教训的落地口径。
- 回滚步骤：停执行器 → 备份 v6 库 → 二选一（`UPDATE schema_meta SET value='5' WHERE key='version'`，或直接回滚到迁移前备份）→ 拉起旧镜像。`risk_cycle` 表与 `equity_checkpoint.cycle_id` 列可保留，旧代码忽略即可。
- 回滚代价：旧代码回到全表历史峰值口径，峰值重新压回历史峰值 `303.35221400`，账户会立刻再次 `LOCKED`（当日 15 USDT 日亏基线同样不重置）。回滚只用于恢复代码，不是解除锁定的手段。

**生产迁移已执行（2026-12-31）**：`ghcr.io/bearflower/trading-grid:latest` 已更新为 `sha256:5b9f2ca4…`（2026-12-31 00:38:55 UTC 构建）。生产账本（宿主路径 `/root/trading_system/data/grid/grid_execution_classic_89160896.sqlite3`，容器内路径以 `GRID_EXECUTION_DB` / `GRID_EXECUTION_HANDOFF_DB` 为准）已由部署脚本 step 3.5 迁移到 `schema_meta.version=6`，`risk_cycle` 表与 `equity_checkpoint.cycle_id` 列均存在；迁移后 `engine_state` 仍为 `LOCKED` / `risk: drawdown_usdt`（`updated_at_ms=1797975092995`），`risk_cycle` 行数 0，`risk_cycle_unlock_cutoff_ms` 尚未写入，历史峰值仍为 `303.35221400`。即迁移只扩结构，不改锁、不改峰值、不推进游标。

**托管校验与快照审计口径（同步 v6）**：

- `deployment/grid-custody/issue_gate.py` 的 `GRID_CUSTODY_SCHEMA_VERSION` 默认值由 `5` 改为 `6`（`deployment/systemd/grid-custody-restore.env` 同步为 `6`），并在读库时新增结构核验：`risk_cycle` 表必须存在、`equity_checkpoint` 必须有 `cycle_id` 列，否则判为非 v6 结构直接失败。
- 表计数核验加入 `risk_cycle`，但对 **v5 时期冻结的 `pre.json` 基线**按兼容口径处理：对冻结基线**既有 key 逐键一致**；仅当基线缺该键、而现库多出 `risk_cycle` 时，才要求 `risk_cycle=0`（LOCKED 基线后不得写入已归档周期），避免把合法漂移误报为漂移。冻结基线已含该键时按常规逐键一致校验。
- `strategies/grid/execution/audit.py` 的 `inspect_journal` 允许 **v5 与当前 v6** 两种快照（隔离/历史快照仍可审计；v5 库无 `risk_cycle` 表，按存在性跳过），并把 `risk_cycle` 非空列为 blocker——存在已归档周期即说明该库不是干净的 LOCKED 基线。

## 2026-12-31 本地验证与部署记录

- 新增 `tests/test_grid_execution/test_risk_cycle_unlock.py` 34 项，`test_risk_tracker.py` / `test_store.py` 补充 13 项，合计新增/补充 47 个用例（实现摘要记为 55 项，本机按 `--collect-only` 与实跑核对为 47 项，以实测为准）。
- 覆盖：v5→v6 迁移（全新库、v5 升级保留历史、幂等、未知版本拒绝）、解锁原语成功与回滚矩阵（状态/原因不符、账户未结清、旧轮次缺失或未闭、坏触发信号、金额/时刻/摘要变化）、cutoff 挡旧信号只放行触发信号、flag 解析与非法值报错、`_waiting_for_operator` 放行纯回撤锁、读恢复事件 drain（含 drain 不彻底）、失败退避节流、读不可用上抛、通知失败不回滚、解锁后技术锁不得二次自动解锁、重启后识别周期并挡掉旧信号、新周期内重新累计回撤。
- 本机实测 `tests/test_grid_execution`：`740 passed, 1 skipped`（2026-12-31）。
- 部署记录（均已 push 并部署成功）：
  - `b6ea618b`（feat：网格自动新风险周期解锁）→ Actions run `52871597524`（`run_number=336`、`run_attempt=2`），`deploy_id=00015002`。当次维护禁用态未拉取新 grid 镜像，生产账本仍为 v5。
  - `d51a68e5`（fix：部署禁用态先拉取最新 grid 镜像再执行账本迁移，禁用态分支新增 `docker pull`）→ Actions run `52873474803`，`deploy_id=00015101`。此后 `trading-grid:latest` 更新为 `sha256:5b9f2ca4…`，账本迁移到 v6（见上节）。
- 部署后生产现状（2026-12-31 核对）：账本 `LOCKED` / `risk: drawdown_usdt`、`risk_cycle` 0 行、无风险周期 cutoff、历史峰值仍 `303.35221400`；grid 五个交易组件仍禁用、`grid-executor` 容器未运行，**自动解锁尚未触发，无真实解锁样本**。
- 结论边界：schema 6 与代码已上线，结构、开关与锁身份已核对；但「自动解锁」当前只有本地用例证据，不构成实盘解锁验收，日亏基线、风险限额与看门狗门禁均未因本次上线放宽。

## 子账户从 PM 切到经典合约

主账户模式与网格子账户独立配置。保留逻辑子账户名 `GRID_ACCOUNT_ID=grid_pm_ethusdt_01`，设置 `GRID_SUBACCOUNT_MODE=classic`。先保留 PM 执行、通知和资金费账本的备份，由账户持有人手动清仓并核对普通单、Algo 单与仓位，再用新的 `GRID_EXECUTION_DB` 运行现有 SQLite 迁移。信号生产者、执行器、通知器、投影器及看板采集器必须采用同一执行账本路径。经典通知库默认随新执行账本命名，也可通过 `GRID_NOTIFICATION_DB` 指定新路径。经典执行器初次绑定 USDT 钱包的 `accountAlias` 后，只消费新决策。

| 账本分段 | PostgreSQL account_id | 已成交订单的 pnl_source | 看板 account_scope |
|---|---|---|---|
| PM 历史 | grid_pm_ethusdt_01 | PM_USER_TRADES | grid_subaccount_pm |
| 经典起点及以后 | grid_pm_ethusdt_01:classic | FAPI_USER_TRADES | grid_subaccount_classic |

订单和成交关联均须保留上述 account_id，两个分段中的轮次号或客户端单号可能重复。跨切换报表先分别按各段的订单与逐笔成交、手续费和资金费核对，再汇总盈亏。看板的阶段和累计值从当前账本第一轮计算，划转、期初资金均不计入网格收益。

生产版本基线为执行器 `fc8fd997`、实时监听 `c6315a04`、信号与通知 `ac33f8d6`、看板采集 `af8ee812` 和 PostgreSQL 投影 `ab38fbc7`。复制运行实例实际的 `GRID_TRAILING_ENABLED` 和限额，新建实例默认关闭追踪。完整报告链使用 `grid-observers`（通知与投影）和 `grid-dashboard`（只读快照）两个可选 Compose profile。旧独立容器与新服务同名，交接须按新审查的发布方案完成。

投影启动前核查现有 `trading.trade_records.algo_id` 以及 `2026-11-12-grid-pm-order-projection.sql` 中的两列及唯一索引，执行数据库权限审计。迁移由迁移角色操作，投影运行角色为 `trading_user`。既有 PM 限定发布脚本固定旧账本、镜像或环境，不能用于经典切换。


### 经典网格的保证金与回撤结转

保留冻结期间的独立 PM 执行库备份、签名 PM 空仓钱包、签名经典空仓入金快照、主账户对该子账户的双向划转查询和子账户保证金转现货回执。核对同一 UID、划转编号、币种、金额、方向、日期和切点。旧账本须为 FLAT 且无未结轮次、订单、保护或风险锁。将材料打包为只读的摘要文件集，单独核准 manifest 的 SHA256。

在切换的北京时间当天，为新的经典执行库和通知库绑定真实钱包身份，保持执行器冻结。以候选网格镜像及同一子账户的经典只读客户端运行下列命令。提供该子账户的 GRID_ACCOUNT_ID、新 GRID_EXECUTION_DB、与实盘相同的 GRID_EXECUTION_LOCK，以及经核对的证据目录。

```sh
python -m strategies.grid.execution.classic_continuity --manifest /evidence/manifest.json --sha256 "$GRID_CLASSIC_RISK_CONTINUITY_SHA256"
```

导入程序查询真实权益、资金流水、挂单、仓位和切点后的 ETHUSDT 委托与成交。首次执行要求经典账本没有任何执行或权益历史。通过后仅在该账本登记结转依据。日内基线与历史峰值均按旧绝对损失和旧损失比例中较严格的一项换算，日内风险按原北京时间规则换日，历史峰值跨日保留。新权益检查点由执行器在实际取样时生成。将同一摘要固定在执行器的 GRID_CLASSIC_RISK_CONTINUITY_SHA256 环境变量中。切换当日的两笔指定划转必须与全部实际划转逐条相符，后续新增、缺失或被修改的划转仍会锁定新增敞口。
