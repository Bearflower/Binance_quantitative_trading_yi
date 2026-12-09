---
id: Binance_quantitative_trading-20261209-hrs-history-budget-alert-governance
类型: issue
项目: Binance_quantitative_trading
标题: HRS 权益刷新每轮全量重读历史触发 IP 权重限流与本地预算 -1003 告警噪声（A/B/C 治理）
日期: 2026-12-09
标签: [HRS, 历史读取预算, IP限流, -1003, 告警噪声, 覆盖证明, 重签, 证据链]
任务标识: hrs-history-budget-alert-governance-2026-12-09
状态: A/B/C 已实现，测试 84 passed / 75 skipped（本地无 PostgreSQL）；未部署、未 push
审查: 待审查
---

# HRS 权益刷新每轮全量重读历史触发 IP 权重限流与本地预算 -1003 告警噪声（A/B/C 治理）

## 现象

HRS 权益刷新（`strategies/hrs/equity_service.py`）近 24h 产生 21 条 `[-1003] HRS history request budget exhausted` 告警（180 条 warning 中的一部分）。本地预算耗尽的 `-1003` 被 `shared.utils.retry_on_failure` 当作交易所可重试错误，按 `read.max_retries` 反复重试并打 warning/error（retry 日志 10 条 + `export_execution_facts` 11 条）。

## 根因链（已读源码确认）

```
_FreshSink.load_cursor() 恒返回 None
  → ExecutionFactExporter._load_cursor 读不到持久游标
  → _collect 每轮从经典切点全量重读约 2 个 7 天窗口
     4 类 income × 窗口数 + 每持仓币种 fills × 窗口数 + 末尾显式重读 fills
     ≈ 每轮约 30 次历史 GET
  → 逼近 IP 权重上限，x-mbx-used-weight-1m >= 1800
  → historical_read_budget.observe() 令 blocked_until = now + 61
  → admit() 在 now+wait > deadline(now+75) 时抛本地 BinanceAPIError(-1003, ...)
  → 该 -1003 不在 _NON_RETRYABLE_ERROR_CODES，且无 retryable 标记
  → retry_on_failure 重试并打 warning/error
  → 21 条/24h 告警噪声
```

叠加因素：`api_client._request` 与 `_request_once` 两层 75s `asyncio.wait_for` 与 `admit` 自带 75s deadline 构成三层时间语义，队列尾部请求在锁上排队后内层只剩 15s，被误判为预算耗尽；冷连接（DNS/TCP/TLS）建连耗时可能耗尽 5s recvWindow 触发 `-1021`。

## 解决（A/B/C）

### A：账本起点与 API 采集起点解耦 + 覆盖证明

- 账本起点 `start_ms` 不变；经典账户 `collection_start = max(start_ms, end - fresh_window)`。
- `_prove_history_coverage`（纯只读）用 `coverage_watermark` 读 `trading.execution_fact_cursor`：income 用 `income_windows(proof_start, collection_start)`（SPECIAL 类从 2026-09-10 起）；fills symbol = 当前持仓 ∪ `[proof_start, collection_start)` 内 `execution_fact_fill` 出现过的 symbol（过滤空/UNKNOWN）。水位不足 → `EvidenceBlocked('source_collection_incomplete')` 拒绝，不静默跳过。
- 报告尾段闭环：`shared/accounting/economic_ledger.coverage_gaps` 与 `report_reader.read_monthly_economic_report` 新增 `proven_tail_start_ms`（默认 None 行为不变）；经典账户传 `snapshot['collection_start_ms']`，声明 `[collection_start,end]` 由 API 新鲜采集完整覆盖；`_commit_accepted_history` 的 `current_report` 也传；`historical_report` 保持严格。
- `_FreshSink.save_cursor`：经典账户 no-op（连续采集器单写者推进）；PM（cutover=None）委托写。
- `_opening_fill_prefixes` / `_new_coin_lifecycle`：经典 fills API 下界收敛到 `collection_start`，更早区间用 `_require_fill_coverage`（经典 SQL 下界 cutover）；PM 传 None → 旧行为。
- 配置：`HRS_EQUITY_FRESH_WINDOW_MINUTES`（默认 1440，范围 1..10080，非法回退 1440 + warning）。

### B：去超时套娃 + 本地预算耗尽不可重试

- 删除 `_request` / `_request_once` 两层 75s `asyncio.wait_for`；保留 `historical_read_budget.admit` 自带 75s deadline（锁等待不计入）。
- 本地 -1003 在 `_admitted_history` 捕获转 `HrsLocalBudgetExhausted(BinanceAPIError)`，`retryable=False`，info、不重试，`code` 仍 `-1003`。
- 真实交易所 -1003/429/418 在 try 之外原样冒泡，保留 `observe` 冷却与告警。
- `historical_read_budget.py` **未改**，`deployment/hrs-entry-protocol/plan.json` 哈希门禁保持。

### C：连接建立后重签（不是"预热"）

- `HrsSignedRequest`（闭包注入 `session._request_class`）在 aiohttp `ClientRequest.send` 连接建立后调用 `_resign_signed_get` 重签 timestamp+signature。
- 仅 GET、同源、query 含 `signature`+`timestamp` 且无重复 key；非 GET/跨域/无签名/重复 key 返回 None 原样发送（不抛错、不阻断）。
- 不扩 recvWindow、不缓存身份。

## 验证证据

- 测试：HRS 三组 + contract 合计 **84 passed / 75 skipped**（75 skipped 为本机无 PostgreSQL）。
- 新增 `tests/test_strategies/test_hrs_budget_alert_governance.py`（42+ 用例）：`_prove_history_coverage` 水位足/不足、`HrsLocalBudgetExhausted(retryable=False)`、`_resign_signed_get` 非 GET/跨域/无签名/重复 key 返回 None。
- `tests/test_strategies/test_hrs_historical_read_budget.py`：哈希门禁 `test_scoped_release...` 与锁释放回归保持通过；契约更新去掉外层 `wait_for` 前提。
- `tests/test_strategies/test_hrs_equity_service.py`：3 处 `_collect` 签名更新为 `(start_ms, collection_start, end_ms, snapshot)`。

## 遗留

1. **总超时上限未恢复**：删除两层 `wait_for` 后，单次历史请求不再有"整条重试链"的总超时上限，仅 `admit` 75s deadline；更长总耗时依赖 `refresh` 周期与门禁 120s 约束。
2. **采集器 retention gap / 停机依赖**：覆盖证明确认"采集器已覆盖"，不等于"采集器持续在线"；停机/保留期缺口时 HRS fail-closed 拒绝复用并等下一轮重试，不会静默用不完整历史。
3. **尾段 fill-only symbol 假设**：报告尾段 `[collection_start,end]` 声明由 API 完整覆盖，其 symbol 集合依赖采集器已把 `[proof_start,collection_start)` 的成交 symbol 落库；仅尾段发生的 symbol 不在覆盖证明内（由新鲜采集窗口即时补齐，非静默跳过）。
4. **DB 顺序扫描 `scan_boundary_timeout` 未优化**：本轮未处理历史表顺序扫描的性能问题。
5. **未做生产 24h 复测**：未部署、未 push，复测待复审后部署阶段执行。

## 关联

- 需求：[2026-12-09-hrs-history-budget-alert-governance](../../plans/2026-12-09-hrs-history-budget-alert-governance.md)；架构：[architecture](../../plans/2026-12-09-hrs-history-budget-alert-governance-architecture.md)。
- 决策：[HRS 账本起点 vs 采集起点与覆盖证明](../decisions/Binance_quantitative_trading-20261209-hrs-ledger-start-vs-collection-start.md)。
- 代码：[equity_service.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/equity_service.py#L258-L330)、[api_client.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/api_client.py#L23-L144)、[economic_ledger.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/economic_ledger.py#L254-L280)、[report_reader.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/report_reader.py#L92-L98)。
- 相关：[服务器磁盘/内存告警处置](../../reports/2026-12-08-server-alert-remediation.md)（`-1021` / `scan_boundary_timeout` / `-1003` 基线）、[UID 首次签名冷连接](../issues/2026-12-04-uid-first-signature-cold-connection.md)、[AI Tuner 本地预算让路 retryable 契约](../decisions/Binance_quantitative_trading-20261209-local-budget-yield-retryable-false.md)（同类"本地让路 vs 交易所 -1003"区分口径）。
