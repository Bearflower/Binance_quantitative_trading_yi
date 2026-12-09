# AI Tuner 告警噪音修复需求分析

- 日期：2026-12-09
- 范围：仅需求分析，不涉及代码实现
- 性质：核心业务逻辑（涉及交易成交归属与对账），后续编码环节须强制执行测试

---

## 一、问题描述

线上容器 `ai-tuner` 近 24 小时产生两类告警噪音，均非交易所真实故障，需要在不破坏既有正确行为的前提下消除：

1. **告警①（nightly_exit 补录）**：69 条 `warning`，message 为 `条件单成交待核实`，字段 `error='no eligible protective order owner'`。反复是同一批老成交：
   - ETHUSDT `order_id=8389766326413274532`
   - XRPUSDT `order_id=169188040851`
   - 成交时间均为 `2026-11-25 04:53:18 UTC`（切点 `1795582464000` / `04:54:24 UTC` 之前约 1 分钟，属 PM 段）

2. **告警②（request_budget / shared.utils 重试）**：5 条 `error`（共 74 条 error 记录中的一部分，其余来自其它来源），message 为 `重试次数已达上限`（`shared.utils`），字段 `error='[-1003] AI 请求预算等待超时；保留数据缺口，下次采样重试'`，`error_type=BinanceAPIError`，`function=_request_once`，`attempts=3`。

---

## 二、现状证据

### 2.1 告警①涉及代码路径

- 补录入口 `nightly_exit_repair`：[nightly_exit.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L107-L117)，对 `GAPS` 扫出的每条成交调 `repair_order`，任何异常统一 `log.warning('条件单成交待核实', ...)`。
- `repair_order` 的两类失败共用一个 `ValueError` 出口：[nightly_exit.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L59-L81)：
  - `'ambiguous protective order'`（L76，保护单归属异常/歧义）
  - `'no eligible protective order owner'`（L81，无保护单 owner）
- `GAPS` 查询的回看下限子查询：[nightly_exit.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L9-L21)，三处 `FROM {state_table} WHERE account_id=$1` / `FROM {state_table}_gaps WHERE account_id=$1`，实际传入的 `$1` 是 `rec.account_id`（`nightly_exit_repair` 中 `rec.db.fetch_all(query, rec.account_id)`），而非当前模式活动游标 `rec.progress_id`。

### 2.2 游标口径现状

- `IncomeReconciler` 已定义正确口径：[income_reconciler.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/income_reconciler.py#L93-L102)：
  - `progress_id = account_id if pm else f"classic:{cutover}:{account_id}"`（经典模式为 `classic:1795582464000:default`）
  - `fact_epoch = Range(None, boundary) if pm else Range(boundary, None)`（经典模式只处理切点之后）
- 但 `nightly_exit.py` 的 `GAPS` 查询未复用 `progress_id` / `fact_epoch`，仍以 `account_id='default'` 读取 state 表，读到残留的旧 PM 游标行（`last_reconciled_ts=2026-11-25 03:32`），把回看下限固定到切点之前。
- 对照：`income_reconciler._get_last_reconciled_ts` 已正确使用 `self.progress_id`（[income_reconciler.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/income_reconciler.py#L183-L193)）。

### 2.3 告警②涉及代码路径

- `request_budget._check_deadline` 主动抛本地构造异常：[request_budget.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/engine/request_budget.py#L120-L122)：`BinanceAPIError(-1003, 'AI 请求预算等待超时；保留数据缺口，下次采样重试')`，属「让路 / 保留缺口」，非交易所故障。
- `retry_on_failure` 未识别该异常为不可重试：[utils.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/utils.py#L84-L146)，按 `max_retries=3` 重试后 `logger.error('重试次数已达上限')`。
- `_NON_RETRYABLE_ERROR_CODES` 刻意不含 -1003：[binance_api.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/binance_api.py#L29-L30)，因为真实交易所返回的 -1003（`TOO_MANY_REQUESTS`）仍需重试。
- `BinanceAPIError` 结构：[binance_api.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/binance_api.py#L206-L211)，仅含 `code` 与 `message`，无「本地让路 / 交易所真实」来源区分。

### 2.4 已有对账证据（采信，不再排查）

- 两笔成交在 `trading.execution_fact_fill` / `trading.execution_fact_income` 存在，但 `trading.trade_records` 不存在。
- `docs/reports/classic-ledger-remainder-2026-11-25.md` 明确记为「两笔人工平仓」（净额 +0.77592593 USDT），对应保护单未触发（`actualOrderId` 为空），结构上永远无法归属到保护单。

---

## 三、根因分析

### 根因①（告警①）

账户从 PM 切换到经典模式后，活动游标 key 变为 `classic:1795582464000:default`，而 `pnl_reconcile_state` 表仍残留旧 PM 游标行（`account_id='default'`）。`nightly_exit.GAPS` 回看下限子查询用 `account_id=$1`（`'default'`）而非 `progress_id`，回看下限被永久固定在 `2026-11-25 03:32`，使切点前的两笔 04:53:18 成交每 30 分钟被重新扫出。又因这两笔是人工平仓、无保护单触发，`repair_order` 每次都落入 `'no eligible protective order owner'` 分支，被 `nightly_exit_repair` 统一以 warning 记录。

### 根因②（告警②）

`request_budget._check_deadline` 抛出的本地让路异常复用交易所错误码 -1003，但 `retry_on_failure` 无法区分「本地构造的让路」与「交易所真实 -1003」，于是按 `max_retries=3` 重试并最终记 error。且 -1003 不能简单加入 `_NON_RETRYABLE_ERROR_CODES`（会破坏真实 -1003 的重试语义）。

---

## 四、需求条目

### R1（告警①）区分「无保护单 owner（人工平仓）」与「保护单归属异常/歧义」

**需求**：将 `repair_order` 中「无保护单 owner（结构性不可归属，如人工平仓、`actualOrderId` 为空、无任何保护单的 `actualOrderId` 匹配该成交）」与「保护单归属异常/歧义（`ambiguous protective order`、`ownership changed`、字段不一致等）」区分开，前者不再以 warning 反复告警，后者保持可见。

**验收标准**：
- 对「无保护单 owner（人工平仓）」场景，`nightly_exit_repair` 不再产生 `warning` 级 `条件单成交待核实`（降级为 debug/info，或明确跳过且不累计为 unresolved 告警噪音）。
- 对「保护单归属异常/歧义」及「owner 命中 `excluded_strategies`」场景，仍以 warning（或更高）可见，不得被一并静默。
- `repair_order` 的「无 owner」与「歧义」两类结果具有可区分的异常类型或标记，供调用方按需分级，避免依赖字符串匹配。
- 真实保护单归属补录路径（存在唯一 owner 且证据齐全 → 插入 `trade_records`）行为不变。

### R2（告警①）GAPS 回看下限基于当前账户模式活动游标

**需求**：`nightly_exit.GAPS` 的回看下限必须基于当前账户模式的活动游标 `rec.progress_id` 与 `fact_epoch`，不得被遗留 PM 游标行 / 遗留 gap 行拖回切点之前。

**验收标准**：
- `GAPS` 中 state 游标子查询（`pnl_reconcile_state` / `pnl_reconcile_state_gaps`）使用 `rec.progress_id`，与 `income_reconciler._get_last_reconciled_ts` 口径一致；事实表（`execution_fact_income` / `execution_fact_fill`）的 `account_id` 仍用真实账户标识 `rec.account_id`，二者不得混用。
- `GAPS` 查询对 `event_time_utc`（或成交时间）施加与 `fact_epoch` 一致的约束：经典模式只回看切点之后，PM 模式只回看切点之前，与 `income_reconciler` 的 `fact_epoch` 语义一致。
- 修复后，切点前（`2026-11-25 04:53:18 UTC`）的两笔人工平仓成交不再进入 `GAPS` 候选集（经典模式下），不再被每 30 分钟重复扫出。
- 不改变 `income_reconciler` 既有游标推进与 fact_epoch 逻辑。

### R3（告警②）本地预算让路不重试、不记 error

**需求**：`request_budget._check_deadline` 抛出的本地预算让路（-1003，`'AI 请求预算等待超时；保留数据缺口，下次采样重试'`）不重试、不记 error；同时不改变真实交易所 -1003 的重试语义。

**验收标准**：
- 本地让路异常在经 `retry_on_failure` 包装的读请求路径中只触发一次（不重试、不 `asyncio.sleep` 退避），并立即抛出。
- 本地让路异常不产生 `error` 级 `重试次数已达上限` 日志（可降级为 debug/info，保留数据缺口、下次采样重试的既有语义不变）。
- 区分依据必须可靠且不依赖「把 -1003 加入 `_NON_RETRYABLE_ERROR_CODES`」——真实交易所返回的 -1003（`TOO_MANY_REQUESTS`）仍按 `api_retry.read` 配置重试，行为不变。
- `_NON_RETRYABLE_ERROR_CODES` 集合本身不被修改（或即使有改动也不影响真实 -1003 的重试）。

### R4 禁止硬编码

**需求**：所有阈值（回看天数、`fact_wait_minutes`、`match_window_ms`、预算等待上限等）沿用 `ai_tuner/config.yaml` 的 `reconciler:` 段与 `api_retry` 配置，不得在代码中写死新的魔法值。

**验收标准**：本次新增/修改代码中不出现新的硬编码业务数值或中文文案以外的固定常量；可复用既有配置项或既有常量。

### R5 不改变既有正确行为

**需求**：本修复不得引入行为回归。

**验收标准**：
- 真实保护单归属仍可补录（`nightly_exit` 正常补录路径与 `income_reconciler` 校准路径不变）。
- 真实交易所错误（含真实 -1003）仍按既有配置重试。
- `ExecutionFactsPending`、`CutoverEvidencePending` 等既有分类语义与告警级别不变。
- `income_reconciler` 的游标推进、`fact_epoch`、`excluded_strategies` 排除逻辑不变。

---

## 五、边界与非目标

- **不在本次范围**：修复 PM 段历史覆盖缺口（`12:35:01.575` 至切点的 PM 原生覆盖尚缺）、跨模式权益桥证明、历史证据导入——这些是既有已登记的技术债，与告警降噪无关，不顺手处理。
- **不做**：把 -1003 加入 `_NON_RETRYABLE_ERROR_CODES`（会破坏真实 -1003 重试）。
- **不做**：删除两笔人工平仓的成交事实或收入事实（事实为不可变证据，仅调整告警呈现与扫描口径）。
- **不做**：改变 `retry_on_failure` 对既有不可重试错误码、HTTP 4xx 的处理语义。

---

## 六、影响范围

### 6.1 代码文件（预计涉及）

| 文件 | 关联需求 | 说明 |
|------|---------|------|
| `ai_tuner/reconciler/nightly_exit.py` | R1、R2 | 区分无 owner 与歧义；GAPS 游标改用 progress_id + fact_epoch |
| `ai_tuner/reconciler/income_reconciler.py` | R2 | 如需复用 progress_id / fact_epoch 口径或提取公共游标查询（最小改动，避免重复代码） |
| `ai_tuner/engine/request_budget.py` | R3 | 为本地让路异常提供可识别的不可重试特征 |
| `shared/utils.py` | R3 | `retry_on_failure` 识别不可重试标记，不重试、不记 error |
| `shared/binance_api.py` | R3 | 可能需传递来源标记；`_NON_RETRYABLE_ERROR_CODES` 不改 |

### 6.2 测试文件与测试点

**`ai_tuner/tests/test_nightly_exit.py`（新增/修改）**：
- `repair_order` 对「无保护单 owner（人工平仓）」：OWNERS 查询返回空、或所有 algo 订单 `actualOrderId` 均不匹配目标 order_id → 抛出可识别的「无 owner」异常（新类型/标记），非通用 `ValueError`。
- `repair_order` 对「ambiguous protective order」（actualOrderId 匹配但 claims 不唯一 / symbol / side / algoStatus / orderType 不符）→ 仍抛 `ValueError('ambiguous protective order')`，保持可见。
- `repair_order` 对「owner 命中 `excluded_strategies`」→ 保持可见（不静默）。
- `nightly_exit_repair` 对「无 owner」异常不 `log.warning`（降级/跳过），不累计为告警噪音；对「歧义/其他」异常仍 `log.warning`。
- `GAPS` 的 state 游标子查询使用 `rec.progress_id`（mock `db.fetch_all` 断言传入参数 = progress_id，或断言 SQL 模板与参数）。
- `GAPS` 施加 fact_epoch 约束：经典模式下切点前 `event_time_utc` 的成交被排除（构造切点前数据断言不进候选集）。

**`ai_tuner/tests/test_request_budget.py`（新增）**：
- `_check_deadline` 抛出的让路异常具有可识别的不可重试特征（类型或属性），供 `retry_on_failure` 区分。
- 该让路异常经重试装饰后只调用一次（不重试、不 sleep）。
- 该让路异常不触发 `logger.error`。
- 回归：真实 -1003 相关既有测试（如 `test_long_ban_blocks_without_waiting_or_dispatching`）仍通过。

**`tests/test_shared/test_retry_exception_diagnostics.py`（新增）**：
- `retry_on_failure` 对带不可重试标记的本地让路异常：不重试、立即抛出、不记 error、保留异常身份与消息。
- `retry_on_failure` 对普通 -1003（无本地让路标记）：仍按 `max_retries` 重试，最终记 error（保持既有语义）。
- 让路异常降级后的日志级别符合预期（非 error/warning 告警）。

---

## 七、风险与回滚

### 7.1 风险

1. **R1 误判风险**：若保护单记录因采集延迟暂时缺失（而非真无保护单），可能被误判为「人工平仓」而静默，导致真实缺失的保护单归属被漏掉。需确保「无 owner」判据可靠（如以「已确认无任何保护单 actualOrderId 匹配」为准，而非「OWNERS 查询为空」这一单一信号）。
2. **R2 口径风险**：`GAPS` 改游标口径可能影响其它依赖 `account_id` 的查询；需回归 `income_reconciler` 既有行为，确认事实表 account_id 与游标表 progress_id 的区分清晰。
3. **R3 区分可靠性风险**：若「本地让路 vs 真实 -1003」判据不可靠，可能把真实 -1003 误判为让路而不重试，导致采样数据缺口未被重试补齐；或反之继续产生 error 噪音。
4. **回归风险**：`shared/utils.py`、`shared/binance_api.py` 属于所有策略容器共用的核心模块，改动须评估对全部策略容器的影响（涉及重试语义，属核心交易链路）。

### 7.2 回滚

- 均为独立小改动，可单文件 revert；`shared/*` 回滚需同步重建相关镜像。
- 回滚后观察：真实保护单补录是否恢复、真实 -1003 是否仍重试、告警是否重新出现（用于判断修复是否过度静默）。

---

## 八、待拍板 / 待架构确认点

1. **「无保护单 owner（人工平仓）」的可靠判据**：是以「未发现任何保护单 `actualOrderId` 匹配该成交 order_id」为准，还是需要额外证据（如成交 order 的 `type` 为 `MARKET` / 非条件单、`actualOrderId` 为空的交易所回执）？担心「OWNERS 为空」与「保护单暂时缺失」难以区分。
2. **R3 区分机制的具体形态**：是新增异常子类型、给 `BinanceAPIError` 加来源/不可重试标记，还是让 `retry_on_failure` 接受「按异常特征判定不可重试」的回调？需架构环节确定不污染 `shared` 通用层的最小方案。
3. **降级后的日志级别与去向**：让路 / 无 owner 降级为 `debug` 还是 `info`？是否保留一次性（去重后）的可观测记录，避免完全不可见后无法排查真实缺失。

---

## 九、实现与验证状态（2026-12-09 追加）

- 状态口径：**已发布（提交 `355abb24`，Actions Run 48203132489）**；以下「测试通过」指本机 `/tmp/venv312/bin/python`（Python 3.12；项目目标 3.10）复跑结果，上线验证见本节末「上线验证与遗留」。
- 汇总：本次相关 5 个测试文件 **132 passed**（`test_nightly_exit.py` 24 / `test_income_reconciler.py` 35 / `test_request_budget.py` 29 / `test_evidence_jobs.py` 39 / `test_retry_exception_diagnostics.py` 5），`--collect-only` 计数一致。
- 覆盖率（实现方报告）：`nightly_exit` 98%（未覆盖为既有行 63/121）；`income_reconciler` 新增校验分支全覆盖。

| 需求 | 实现位置 | 测试证据（文件 + 用例 + 结果） | 状态 |
|------|---------|------------------------------|------|
| **R1** 区分「无保护单 owner（人工平仓）」与「归属异常/歧义」 | [nightly_exit.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L11-L24) 新增 `NoEligibleProtectiveOrder` / `ProtectiveOrderPending` / `ExcludedStrategyOwner` / `AmbiguousProtectiveOrder`；[repair_order 拆分为 `_load_owners` / `_missing_owner_exception` / `_match_owner` / `_insert_repair`](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L78-L179)；[`nightly_exit_repair` 分级](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L182-L210)：NoEligible→info 不计 unresolved、Pending→warning 不计 unresolved、其余→warning + unresolved | `ai_tuner/tests/test_nightly_exit.py`：`test_nightly_exit_repair_NoEligibleProtectiveOrder_is_info_not_warning`（warning 0 / `unresolved=0`）、`test_nightly_exit_repair_AmbiguousProtectiveOrder_still_warns`（warning 1 / `unresolved=1`）、`test_nightly_exit_repair_ProtectiveOrderPending_warns_but_skips_unresolved`（warning 含「保护单归属待定」/ `unresolved=0`）、`test_owners_empty_age_ge_grace_raises_NoEligibleProtectiveOrder`、`test_owners_nonempty_but_no_actual_order_match_raises_NoEligibleProtectiveOrder`、`test_owners_empty_age_lt_grace_raises_ProtectiveOrderPending`、`test_unique_owner_in_excluded_strategies_raises_ExcludedStrategyOwner`、`test_claims_not_unique_raises_AmbiguousProtectiveOrder`、`test_ownership_changed_raises_AmbiguousProtectiveOrder`、`test_missing_oid_raises_AmbiguousProtectiveOrder`；24 passed | 已实现并上线验证（Run 48203132489） |
| **R2** GAPS 回看下限改用活动游标 `progress_id` + `fact_epoch` 约束 | [GAPS 模板](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L26-L40)：state 子查询用 `$2`、事实表用 `$1`、新增 `i.event_time_utc <@ $3::tstzrange`、`max(i.event_time_utc)` + `GROUP BY`；[调用处传 `rec.account_id` / `rec.progress_id` / `rec.fact_epoch`](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L182-L186) | `test_gaps_query_passes_progress_id_and_fact_epoch`（断言 3 个位置参数与 SQL 含 `$2` / `$3::tstzrange` / `max(i.event_time_utc)` / `GROUP BY`）、`test_gaps_excludes_pre_cutover_events`（切点前成交不进候选集）；同文件 24 passed | 已实现并上线验证（Run 48203132489） |
| **R3** 本地预算让路不重试、不记 error，且不动真实 -1003 | [BudgetYieldError（`retryable=False`）](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/engine/request_budget.py#L27-L35) + [`_check_deadline` 改抛该子类](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/engine/request_budget.py#L132-L134)；[`retry_on_failure` 按 `retryable` 前置判断](file:///Users/yl/vscode/Binance_quantitative_trading/shared/utils.py#L90-L102)；[evidence_jobs 异常族分类](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/monitor/evidence_jobs.py#L105-L121) | `ai_tuner/tests/test_request_budget.py`：`test_check_deadline_raises_budget_yield_error_with_retryable_false`、`test_admit_deadline_raises_budget_yield_error`、回归 `test_long_ban_blocks_without_waiting_or_dispatching`；`tests/test_shared/test_retry_exception_diagnostics.py`：`test_retryable_false_exception_no_retry_no_error_log`（调用 1 次、info 1 次、error 0 次）、`test_bare_binance_minus_1003_still_retries`（调用 3 次、最终 error 1 次）；`ai_tuner/tests/test_evidence_jobs.py`：`test_classic_budget_yield_error_is_classified_as_binance_api_error`（`reasons == ['classic_risk_collection_failed:BinanceAPIError']`）；相关 29 + 5 + 39 passed | 已实现并上线验证（Run 48203132489） |
| **R4** 禁止硬编码 | [config.yaml `reconciler.no_owner_grace_minutes: 1440`](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/config.yaml#L780)；[income_reconciler 读取配置 + `<=0` 抛错](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/income_reconciler.py#L93-L98)；回看天数 / `fact_wait_minutes` / `match_window_ms` / 预算等待上限沿用既有 `reconciler:` 与 `api_retry` 配置，未新增业务魔法值 | `ai_tuner/tests/test_income_reconciler.py::TestNoOwnerGraceMinutesValidation`：`test_zero_raises_valueerror_with_keyword`、`test_negative_raises_valueerror_with_keyword`、`test_omitted_defaults_to_1440`、`test_positive_value_accepted`；该文件 35 passed | 已实现并上线（唯一新增可调参数已配置化） |
| **R5** 不改变既有正确行为 | 真实补录路径 `_insert_repair` 保留 lock / ownership changed / 重复检查 / `verify_fill` / INSERT 逻辑不变；未改 `_NON_RETRYABLE_ERROR_CODES`；`income_reconciler` 的 `progress_id` / `fact_epoch` / `excluded_strategies` 逻辑未改；`ExecutionFactsPending` / `CutoverEvidencePending` 分级未动 | `test_exact_parent_and_duplicate_guard`（真实补录/幂等路径）、`test_incomplete_evidence_blocks_insert`、`test_bare_binance_minus_1003_still_retries`（真实 -1003 仍重试）、`test_transient_reason_changes_share_one_continuous_incident` 与 `test_classic_collection_exception_keeps_safe_api_code_without_raw_error`（告警分级/安全字段不变）；5 文件 132 passed | 已实现并上线（`shared/` 改动已随全量重建落地） |
| **R1–R5 共同** | — | 已执行：`355abb24` 已 push 发布（Run 48203132489），ai-tuner / btc_eth / hrs / grid 等主容器 `GIT_SHA=355abb24` 且 healthy；新 `GAPS` 查询 `gap_rows=0`；ai-tuner 重启后 10 分钟 `[error` 0 条、`[warning` 0 条；deploy job 受既有 `income-attribution` 步骤失败影响（非本次引入）；两笔切点前成交作为不可变事实保留，仅调整扫描窗口与分级 | **已发布** |

上线验证与遗留：

- 发布：`355abb24 fix(ai-tuner): 修正夜间补录游标口径并区分本地预算让路`，已 push main；Actions Run `48203132489`（run 301）detect + 13 个 build job 全部 success。
- 容器：ai-tuner / btc_eth / hrs / grid 等主容器均 `GIT_SHA=355abb24` 且 healthy；容器内 `BudgetYieldError.retryable is False`；`/app/ai_tuner/reconciler/nightly_exit.py` 含 `no_owner_grace_minutes` 与 `progress_id`。
- 数据与日志：服务器只读复测新 `GAPS` 查询返回 `gap_rows = 0`；活动游标 `classic:1795582464000:default` 已推进到 `2026-12-09 00:58:18 UTC`，旧 `default` 行仍为 `2026-11-25 03:32`（不再被引用）；ai-tuner 重启后 10 分钟日志 `[error` 0 条、`[warning` 0 条。
- 遗留项：`🚀 SSH 服务器部署` job 失败于既有 `income-attribution` 固定发布步骤（`reconciliation failed: 经典实盘交易缺少账户身份、切点或数据库`），上一 Run `48199684771` 同位置同样失败，**非本次引入**，需单独立项处理。

补充说明：

- 生产侧计数（69 warning / 5 error）为修复前观测值；`355abb24` 上线后 ai-tuner 重启 10 分钟日志 `[error` 0 条、`[warning` 0 条，「条件单成交待核实」与 -1003 让路重试 error 均未再出现。遗留项见上「上线验证与遗留」。
- 本机 venv 全量 `ai_tuner/tests` 因缺 `jinja2` 无法收集（与本改动无关）；系统 `python3` 为 3.9.6，无法运行本项目（PEP 604 语法）。
