---
id: Binance_quantitative_trading-20261209-ai-tuner-alert-noise-nightly-exit
类型: issue
项目: Binance_quantitative_trading
标题: ai-tuner 两类告警噪音——遗留 PM 游标致切点前成交反复告警，本地预算让路被当可重试错误记 error
日期: 2026-12-09
标签: [bug, ai_tuner, 告警分级, 游标口径, 重试语义, 对账]
任务标识: fix-2026-12-09-ai-tuner-alert-noise
状态: 已修复并发布（355abb24 / Run 48203132489；deploy job 因既有 income-attribution 步骤失败，非本次引入）
审查: 待审查
---

# ai-tuner 两类告警噪音——遗留 PM 游标致切点前成交反复告警，本地预算让路被当可重试错误记 error

## 现象

线上 `ai-tuner` 容器近 24 小时产生两类告警噪音，均非交易所真实故障：

1. **69 条 `warning`**，message 为 `条件单成交待核实`，字段 `error='no eligible protective order owner'`。反复命中同一批成交：
   - ETHUSDT `order_id=8389766326413274532`
   - XRPUSDT `order_id=169188040851`
   - 成交时间均为 `2026-11-25 04:53:18 UTC`，早于 PM→经典切点 `1795582464000`（`04:54:24 UTC`）约 1 分钟，属 PM 段。
2. **5 条 `error`**（74 条 error 记录中的一部分），message 为 `重试次数已达上限`（`shared.utils`），字段 `error='[-1003] AI 请求预算等待超时；保留数据缺口，下次采样重试'`、`error_type=BinanceAPIError`、`function=_request_once`、`attempts=3`。

## 根因

### 根因①：GAPS 回看下限用错游标标识

`pnl_reconcile_state` 表残留旧 PM 游标行（`account_id='default'`，`last_reconciled_ts=2026-11-25 03:32`）。账户切到经典模式后，**活动游标 key 已变为** `classic:1795582464000:default`，但 [nightly_exit.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L26-L40) 的 `GAPS` 子查询仍以 `account_id=$1` 读取 state 表，于是回看下限被永久固定在切点之前。切点前那两笔成交是**人工平仓**（`actualOrderId` 为空、无任何保护单触发），结构上不可归属；`repair_order` 每次都落入 `'no eligible protective order owner'` 分支，被 `nightly_exit_repair` 统一以 warning 记录。

### 根因②：本地预算让路复用 -1003 且无不可重试标记

[request_budget.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/engine/request_budget.py#L132-L134) 的 `_check_deadline` 主动抛出 `BinanceAPIError(-1003, 'AI 请求预算等待超时；保留数据缺口，下次采样重试')`，属**本地主动让路**；但 [utils.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/utils.py#L90-L102) 的 `retry_on_failure` 无法区分本地让路与交易所真实 -1003，按 `max_retries=3` 重试后记 `error`。且 -1003 不能简单加入 `_NON_RETRYABLE_ERROR_CODES`，否则会破坏真实 `TOO_MANY_REQUESTS`（-1003）的重试语义。

## 解决

| 文件 | 改动 |
|------|------|
| `ai_tuner/reconciler/nightly_exit.py` | `GAPS` 的 state 游标子查询改用 `$2`（`rec.progress_id`），事实表仍用 `$1`（`rec.account_id`）；新增 `i.event_time_utc <@ $3::tstzrange`（`rec.fact_epoch`）过滤；`max(i.event_time_utc)` + `GROUP BY i.symbol, f.order_id, f.side` 聚合。新增 4 类异常：`NoEligibleProtectiveOrder`、`ProtectiveOrderPending`、`ExcludedStrategyOwner`、`AmbiguousProtectiveOrder`；`repair_order` 拆为 `_load_owners` / `_missing_owner_exception` / `_match_owner` / `_insert_repair`。`nightly_exit_repair` 分级：`NoEligibleProtectiveOrder`（人工平仓）→ info，不计 unresolved；`ProtectiveOrderPending`（owners 空且年龄 < 宽限期）→ warning，不计 unresolved；其余（含 `ExcludedStrategyOwner` / `AmbiguousProtectiveOrder` / 其他）→ warning 且 unresolved +1。 |
| `ai_tuner/reconciler/income_reconciler.py` + `ai_tuner/config.yaml` | 新增 `reconciler.no_owner_grace_minutes`（默认 1440 分钟，`<=0` 抛 `ValueError`），作为「保护单延迟写入」宽限期。 |
| `ai_tuner/engine/request_budget.py` | 新增 `BudgetYieldError(BinanceAPIError)`，类属性 `retryable=False`；`_check_deadline` 改抛它（`code=-1003`、message 不变）。 |
| `shared/utils.py` | `retry_on_failure` 先判 `getattr(e, 'retryable', True) is False` → `logger.info` 且立即抛出，不重试、不记 error；真实交易所 -1003 语义不变。 |
| `ai_tuner/monitor/evidence_jobs.py` | classic 风控采样失败的 `reasons` 改为**异常族分类**：`BinanceAPIError` 子类统一记 `classic_risk_collection_failed:BinanceAPIError`，使 `BudgetYieldError` 命中 `risk_incidents.transient_failure` 白名单（`collection_error_code` 含 -1003）。 |

## 验证

本机 `/tmp/venv312/bin/python`（Python 3.12；项目目标 3.10）复测本次相关 5 个测试文件：**132 passed**（`test_nightly_exit.py` 24 / `test_income_reconciler.py` 35 / `test_request_budget.py` 29 / `test_evidence_jobs.py` 39 / `test_retry_exception_diagnostics.py` 5；`--collect-only` 计数同为 132）。

- `ai_tuner/tests/test_nightly_exit.py`：
  - `test_nightly_exit_repair_NoEligibleProtectiveOrder_is_info_not_warning`：无 `条件单成交待核实` warning，`unresolved=0`。
  - `test_nightly_exit_repair_AmbiguousProtectiveOrder_still_warns`：warning 1 次，`unresolved=1`。
  - `test_nightly_exit_repair_ProtectiveOrderPending_warns_but_skips_unresolved`：warning 含「保护单归属待定」，`unresolved=0`。
  - `test_gaps_query_passes_progress_id_and_fact_epoch`：断言 `fetch_all` 三个位置参数依次为 `account_id` / `progress_id` / `fact_epoch`，SQL 含 `$2`、`$3::tstzrange`、`max(i.event_time_utc)`、`GROUP BY`。
  - `test_gaps_excludes_pre_cutover_events`：经典模式下切点前成交不进候选集。
  - 异常分派用例：`test_owners_empty_age_ge_grace_raises_NoEligibleProtectiveOrder`、`test_owners_nonempty_but_no_actual_order_match_raises_NoEligibleProtectiveOrder`、`test_owners_empty_age_lt_grace_raises_ProtectiveOrderPending`、`test_unique_owner_in_excluded_strategies_raises_ExcludedStrategyOwner`、`test_claims_not_unique_raises_AmbiguousProtectiveOrder`、`test_ownership_changed_raises_AmbiguousProtectiveOrder`、`test_missing_oid_raises_AmbiguousProtectiveOrder`。
- `ai_tuner/tests/test_income_reconciler.py`：`TestNoOwnerGraceMinutesValidation` 4 用例（0 / -5 抛 `ValueError`、缺省 1440、60 被接受）。
- `ai_tuner/tests/test_request_budget.py`：`test_check_deadline_raises_budget_yield_error_with_retryable_false`、`test_admit_deadline_raises_budget_yield_error`；回归 `test_long_ban_blocks_without_waiting_or_dispatching` 仍通过。
- `tests/test_shared/test_retry_exception_diagnostics.py`：`test_retryable_false_exception_no_retry_no_error_log`（调用 1 次、info 1 次、error 0 次）、`test_bare_binance_minus_1003_still_retries`（调用 3 次、最终 error 1 次）。
- `ai_tuner/tests/test_evidence_jobs.py`：`test_classic_budget_yield_error_is_classified_as_binance_api_error`（`reasons == ['classic_risk_collection_failed:BinanceAPIError']`）。

覆盖率（实现方报告）：`nightly_exit` 98%（未覆盖为既有行 63/121）；`income_reconciler` 新增校验分支全覆盖。

上线验证：已于 `355abb24` 发布并完成上线复测（见下节「发布与上线验证」）。两笔切点前成交仍保留在 `execution_fact_income` / `execution_fact_fill`（事实不可变），本次仅调整扫描窗口与告警分级。环境说明：系统 `python3` 为 3.9.6 无法运行本项目（PEP 604 语法）；本机 venv 全量 `ai_tuner/tests` 因缺 `jinja2` 无法收集，与本次改动无关。

## 发布与上线验证（2026-12-09）

- 提交与发布：`355abb24 fix(ai-tuner): 修正夜间补录游标口径并区分本地预算让路`，已 push main。Actions Run `48203132489`（run 301）：detect + 13 个 build job 全部 success。
- 部署 job：`🚀 SSH 服务器部署` job 失败，失败点是既有 `income-attribution` 固定发布步骤（`reconciliation failed: 经典实盘交易缺少账户身份、切点或数据库`）；上一 Run `48199684771` 同位置同样失败，**非本次引入**。
- 容器落地：ai-tuner / btc_eth / hrs / grid 等主容器均 `GIT_SHA=355abb24` 且 healthy；容器内 `BudgetYieldError.retryable is False`；`/app/ai_tuner/reconciler/nightly_exit.py` 含 `no_owner_grace_minutes` 与 `progress_id`。
- 数据侧复测（服务器只读）：新 `GAPS` 查询返回 `gap_rows = 0`；`pnl_reconcile_state_by_account` 中活动游标 `classic:1795582464000:default` 已推进到 `2026-12-09 00:58:18 UTC`，旧 `default` 行仍为 `2026-11-25 03:32`（不再被引用）。
- 运行日志：ai-tuner 重启后 10 分钟日志 `[error` 0 条、`[warning` 0 条。
- 遗留：deploy job 的 `income-attribution` 失败需单独立项处理，与本修复无关。

## 适用范围与修订

- 适用模块：`ai-tuner` 容器（经典模式与 PM 模式），依赖 `shared/utils.py` 的全部调用方。
- 当前适用版本：`355abb24`（Run 48203132489），镜像已落容器；deploy job 因既有 `income-attribution` 固定发布步骤失败，不影响本修复的容器落地。
- 修订/替代：无替代条目。若后续账户切点或 `progress_id` 命名规则变化，需同步复核 `GAPS` 三个位置参数的口径。

## 教训

（AI 归纳，仅供参考）

- **事实表用 `account_id`、进度表用 `progress_id`**：查询「已对账到哪」必须用当前模式的活动游标 key，不能用账户标识，否则遗留游标行会把窗口永久拖回切点之前。
- **本地语义不要只借用交易所错误码**：复用 -1003 可以保持日志与上层诊断兼容，但必须附带可识别的不可重试标记（属性/子类），而不是改错误码白名单。
- **结构化异常分级优先**：用异常类型区分「结构性不可归属（人工平仓）」「证据待定（宽限期内）」「归属歧义/排除策略」，比字符串匹配可靠。
- **告警分级要区分「永远无法归属」与「暂时缺证据」**：前者可降 info，后者应保留 warning 但不能计入 unresolved，避免永久噪音或过早静默。

## 关联

- 本地补充来源: 本轮无 handoff 文件
- 持久证据: [需求文档](../../plans/fix-2026-12-09-ai-tuner-alert-noise-requirements.md)；代码 [nightly_exit.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/nightly_exit.py#L11-L210)、[income_reconciler.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/reconciler/income_reconciler.py#L90-L107)、[request_budget.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/engine/request_budget.py#L27-L35)、[utils.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/utils.py#L90-L102)、[evidence_jobs.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/monitor/evidence_jobs.py#L105-L121)。
- 必要证据摘要: 69 warning / 5 error 计数取自线上 `ai-tuner` 日志；两笔成交时间与切点取自需求文档 §一/§二；测试计数为文档核验时本机复测结果（132 passed），生产侧已于 `355abb24` 上线复测（见「发布与上线验证」）。
- 相关: [本地预算让路 retryable 契约决策](../decisions/Binance_quantitative_trading-20261209-local-budget-yield-retryable-false.md)、[AI 请求 IP 预算告警](2026-12-03-ai-tuner-ip-budget.md)、[采集游标先于事实落库](Binance_quantitative_trading-20261016-execution-facts-cursor-before-fact-silent-drop.md)。
