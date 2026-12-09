---
id: Binance_quantitative_trading-20261209-local-budget-yield-retryable-false
类型: decision
项目: Binance_quantitative_trading
标题: 本地主动让路异常继承 BinanceAPIError 并声明 retryable=False，重试装饰器按属性跳过重试
日期: 2026-12-09
标签: [AI Tuner, 重试语义, 共享模块, 异常契约, 预算让路]
任务标识: fix-2026-12-09-ai-tuner-alert-noise
状态: 已采纳
审查: 待审查
---

# 本地主动让路异常继承 BinanceAPIError 并声明 retryable=False，重试装饰器按属性跳过重试

## 背景

`ai_tuner/engine/request_budget.py` 的 `_check_deadline` 在 AI 采样请求预算等待超时时，需要**主动放弃本次请求并保留数据缺口**（下次采样重试）。该语义此前借用交易所错误码 `-1003` 并抛裸 `BinanceAPIError(-1003, 'AI 请求预算等待超时；保留数据缺口，下次采样重试')`，导致 `shared/utils.retry_on_failure` 无法区分「本地让路」与「交易所真实 -1003（TOO_MANY_REQUESTS）」，按 `max_retries=3` 重试并最终记 `error`，产生 5 条 `重试次数已达上限` 噪音。同时，`-1003` 因真实限流需要重试，不能加入 `_NON_RETRYABLE_ERROR_CODES`。

## 备选方案

| 方案 | 做法 | 取舍 |
|------|------|------|
| A | 把 -1003 加入 `_NON_RETRYABLE_ERROR_CODES` | 最省事，但会同时关闭真实交易所 -1003 的重试，破坏限流恢复语义。**否决**。 |
| B | 新增**不继承** `BinanceAPIError` 的独立异常类型 | 语义最干净，但所有 `except BinanceAPIError` 调用方、以及 `evidence_jobs` 的异常族分类与告警白名单都需改动，波及面大。**否决**。 |
| C | 新增 `BinanceAPIError` 子类，类属性 `retryable=False`；重试装饰器按属性判定 | 保留 `code=-1003` 与既有 message、兼容上层诊断；错误码白名单不动；以异常类型/属性而非字符串区分来源。**选中**。 |

## 决策

采用方案 C，契约如下：

1. `ai_tuner/engine/request_budget.py` 新增 `BudgetYieldError(BinanceAPIError)`，类属性 `retryable = False`；`_check_deadline` 改抛该子类，`code=-1003`、message 文本保持不变。
2. `shared/utils.retry_on_failure` 在捕获异常后**先**判断 `getattr(e, 'retryable', True) is False`：命中则 `logger.info` 记录（`function` / `error` / `error_type`）并**立即抛出**，不进入重试、不退避、不记 `error`。
3. 缺省视为可重试（`getattr(..., True)`），因此既有一切异常——包括裸 `BinanceAPIError(-1003)`（真实 `TOO_MANY_REQUESTS`）——行为完全不变。
4. `ai_tuner/monitor/evidence_jobs.py` 的 classic 风控采样失败 `reasons` 使用异常族名，`BinanceAPIError` 子类统一为 `classic_risk_collection_failed:BinanceAPIError`，使本地让路仍按 -1003 命中 `risk_incidents.transient_failure` 白名单，保持既有降噪口径。

## 理由

- **边界清晰**：真实 -1003 仍由交易所返回，经正常 `BinanceAPIError` 路径按 `api_retry.read` 重试；本地让路是 AI 侧主动决策，用类属性显式声明不可重试，两条路径互不干扰。
- **最小侵入**：不修改 `_NON_RETRYABLE_ERROR_CODES`、不新增全局开关、不改调用方的 `except` 结构；`shared` 层只增加一个「属性优先」的前置判断。
- **可观测性保留**：降级为 `info` 而非静默，仍能看到「本地主动放弃、保留数据缺口」，不会因降噪而失去排查线索。
- **兼容既有诊断**：沿用 `-1003` 使日志与 `collection_error_code` 口径不变，`evidence_jobs` 异常族分类与告警白名单无需重写。

## 后果

- 收益：本地预算让路不再重试 3 次、不再产生 `error` 级 `重试次数已达上限`；「保留数据缺口、下次采样重试」语义不变；真实 -1003 重试行为不变。
- 契约扩散：今后任何「本地主动放弃」异常都**必须显式声明 `retryable=False`**，否则仍按可重试处理；若新增异常子类希望享受 -1003 降噪白名单，需继承 `BinanceAPIError` 并保持 `code` 语义。
- 技术债：`retryable` 为**约定式 duck typing**（无基类强制、无类型检查），依赖实现方自觉；`evidence_jobs` 的 reason 是异常族名，若未来需区分具体子类，需另加安全字段（本次不做）。建议后续在 `shared` 文档或异常基类中固化该属性。

## 适用范围与修订

- 适用模块：`shared/utils.py`（`retry_on_failure`）与所有使用该装饰器的容器；`ai_tuner/engine/request_budget.py`。
- 影响面提示：`shared/` 变更属于所有策略容器共用核心模块，回滚需同步重建相关镜像。
- 修订/替代：无替代条目；本条为新增契约。

## 关联与证据

- 需求：[AI Tuner 告警噪音修复需求](../../plans/fix-2026-12-09-ai-tuner-alert-noise-requirements.md) R3。
- 问题条目：[ai-tuner 两类告警噪音](../issues/Binance_quantitative_trading-20261209-ai-tuner-alert-noise-nightly-exit.md)。
- 代码：[request_budget.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/engine/request_budget.py#L27-L35)、[utils.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/utils.py#L90-L102)、[evidence_jobs.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/monitor/evidence_jobs.py#L105-L121)。
- 测试证据：`tests/test_shared/test_retry_exception_diagnostics.py`（`test_retryable_false_exception_no_retry_no_error_log`、`test_bare_binance_minus_1003_still_retries`）、`ai_tuner/tests/test_request_budget.py`（`test_check_deadline_raises_budget_yield_error_with_retryable_false`、`test_admit_deadline_raises_budget_yield_error`）、`ai_tuner/tests/test_evidence_jobs.py`（`test_classic_budget_yield_error_is_classified_as_binance_api_error`）。
- 相关：[AI 请求 IP 预算告警](../issues/2026-12-03-ai-tuner-ip-budget.md)。
