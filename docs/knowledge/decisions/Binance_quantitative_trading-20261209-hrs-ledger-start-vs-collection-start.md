---
id: Binance_quantitative_trading-20261209-hrs-ledger-start-vs-collection-start
类型: decision
项目: Binance_quantitative_trading
标题: HRS 账本起点与 API 采集起点解耦，复用历史以游标覆盖证明 fail-closed；游标单写者（PM 例外）
日期: 2026-12-09
标签: [HRS, 覆盖证明, 游标单写者, proven_tail, fail-closed, 历史读取预算, PM账户]
任务标识: hrs-history-budget-alert-governance-2026-12-09
状态: 已采纳（代码已实现，未部署）
审查: 待审查
---

# HRS 账本起点与 API 采集起点解耦，复用历史以游标覆盖证明 fail-closed；游标单写者（PM 例外）

## 背景

HRS 权益刷新需要看全历史（`start_ms` 账本起点），但若每轮都从账本起点全量重读历史 API，会逼近 IP 权重上限并触发本地预算 `-1003` 告警（详见[问题条目](../issues/Binance_quantitative_trading-20261209-hrs-history-budget-alert-governance.md)）。同时 `trading.execution_fact_cursor` 已有独立连续采集器（`execution-facts-collector`，30s 周期）推进水位；HRS 若同时写游标会与其竞争并造成表膨胀。

## 备选方案

| 方案 | 做法 | 取舍 |
|------|------|------|
| A | 降低刷新频率 / 增大预算上限 | 只是缓解，不解决全量重读，且拖慢门禁刷新。**否决**。 |
| B | HRS 直接信任采集器游标、不做额外证明 | 简单，但采集器落后/停机时会静默用不完整历史，违反证据完整性。**否决**。 |
| C | 账本起点与 API 采集起点解耦 + 游标覆盖证明 fail-closed + 报告 `proven_tail` | 既降载又不牺牲证据完整性；PM 保留旧行为。**选中**。 |

## 决策

采用方案 C，契约如下：

1. **账本起点不变**：`start_ms`（ledger/`_commit` 视角）永远从账本起点读全历史（仅 DB 读，不发 API）。
2. **API 采集起点收敛**：经典账户（cutover 非 None）`collection_start = max(start_ms, end - fresh_window)`，`fresh_window` 来自 `HRS_EQUITY_FRESH_WINDOW_MINUTES`（默认 1440 分钟，范围 1..10080，非法回退 1440 + warning）。账本起点与采集起点之间的 `[start_ms, collection_start)` 复用已落库事实，前提是先证明覆盖。
3. **覆盖证明 fail-closed**：`_prove_history_coverage` 用 `coverage_watermark` 读 `execution_fact_cursor`；income 按 `income_windows`、fills 按「当前持仓 ∪ 区间内已落库 fill 的 symbol（过滤空/UNKNOWN）」逐项断言 `watermark >= collection_start`；不足抛 `EvidenceBlocked('source_collection_incomplete')`，不静默跳过。
4. **报告尾段 `proven_tail`**：`coverage_gaps` / `read_monthly_economic_report` 增加 `proven_tail_start_ms`（默认 None 不变）。经典账户传入 `snapshot['collection_start_ms']`，声明 `[collection_start,end]` 由本轮 API 新鲜采集完整覆盖，报告不再要求该段有采集器水位；`historical_report` 保持严格（不传）。
5. **游标单写者 + PM 例外**：`_FreshSink.save_cursor` 在经典账户 no-op（游标由连续采集器单写者推进，HRS 只读 `coverage_watermark`）；PM 账户（cutover=None，无独立采集器写者）委托写游标，即 HRS 自己是唯一写者。`load_cursor` 恒 None（保持每轮新鲜重读语义）。
6. **PM 旧行为**：PM 传 `collection_start=None` 给下游守卫 → 跳过覆盖守卫、不收敛 API 下界，恢复全量从 `start_ms` 开始。

## 理由

- **降载且不丢证据**：API 只重读近期新鲜窗口，更早历史靠"可证明的复用水位"；证明不了就拒绝（fail-closed），不会静默用不完整历史。
- **单一游标写者**：经典账户避免 HRS 与连续采集器双写同一 `(source, account_id, income_type, symbol, window_start_ms)` 键造成竞争与表膨胀；PM 无采集器，HRS 委托写是唯一合理选择。
- **`proven_tail` 是显式声明而非放宽**：它只把"本轮 API 已完整覆盖的尾段"从覆盖门中排除，前段 `[start_ms, collection_start)` 仍严格证明；默认 None 保证既有调用方行为不变。
- **PM 零回归**：PM 路径完全保留旧行为，降低对在役 PM 账户的风险。

## 后果

- 收益：稳态每次 refresh 的历史 GET 由约 30 次收敛到 `4 + S + P`（income 4 类 + collect 内 symbols + 末尾持仓显式重读），不再逼近 `x-mbx-used-weight-1m >= 1800`；`hrs_equity_not_ready` / `scan_boundary_timeout` 不因本项恶化。
- 契约扩散：新增任何"复用历史"逻辑必须走覆盖证明；新增报告读取需显式决定是否传 `proven_tail_start_ms`（默认严格）。
- 技术债：尾段 fill-only symbol 依赖采集器已落库事实；总超时上限未恢复；采集器停机期间 fail-closed 会持续拒绝复用（预期行为，等下一轮重试）。
- 影响面：改动 `strategies/hrs/` + `shared/accounting/` + `docker-compose.yml`，CI 触发全量重建（10 镜像）。

## 适用范围与修订

- 适用模块：`strategies/hrs/equity_service.py`（`_collect`、`_prove_history_coverage`、`_require_fill_coverage`、`_FreshSink`）、`shared/accounting/economic_ledger.py`（`coverage_gaps`）、`shared/accounting/report_reader.py`（`read_monthly_economic_report`）。
- 修订/替代：无替代条目；本条为新增契约。若后续取消"经典/PM 双模式"或改为 HRS 不再独立采集，需重新评估游标单写者与 `proven_tail` 口径。

## 关联与证据

- 需求：[2026-12-09-hrs-history-budget-alert-governance](../../plans/2026-12-09-hrs-history-budget-alert-governance.md)；架构：[architecture](../../plans/2026-12-09-hrs-history-budget-alert-governance-architecture.md)。
- 问题条目：[HRS 历史读取预算告警治理](../issues/Binance_quantitative_trading-20261209-hrs-history-budget-alert-governance.md)。
- 代码：[equity_service.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/equity_service.py#L258-L330)、[economic_ledger.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/economic_ledger.py#L254-L280)、[report_reader.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/report_reader.py#L92-L98)。
- 测试证据：`tests/test_strategies/test_hrs_budget_alert_governance.py`（`_prove_history_coverage` 水位足/不足、`_FreshSink` 游标写入口径）、`tests/test_strategies/test_hrs_equity_service.py`（`_collect` 签名）。
- 相关决策：[先事实后游标事务边界](../decisions/Binance_quantitative_trading-20261016-fact-before-cursor-transaction-boundary.md)、[本地预算让路 retryable=False](../decisions/Binance_quantitative_trading-20261209-local-budget-yield-retryable-false.md)。
