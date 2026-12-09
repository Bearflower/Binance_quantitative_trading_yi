# HRS 历史读取预算告警治理——需求分析与任务拆解

- 日期：2026-12-09
- 阶段：需求分析（前置关卡第 1 环）
- 范围类型：**核心业务逻辑**（涉及权益门禁 / 交易准入证据链，后续必须走强制测试 + 幻觉测试 + 覆盖率验证）
- 状态：**A/B/C 已实现，测试 HRS 三组 + contract 合计 84 passed / 75 skipped（skipped 为本地无 PostgreSQL），未部署、未 push**（等用户复审）
- 落地位置：`strategies/hrs/equity_service.py`、`strategies/hrs/api_client.py`、`shared/accounting/{economic_ledger,report_reader}.py`（`proven_tail_start_ms`）、`docker-compose.yml`、`tests/test_strategies/test_hrs_budget_alert_governance.py`（新增，42+ 用例）

---

## 0. 一句话概述

HRS 权益刷新每轮从经典切点全量重读约 30 次历史请求，逼近 IP 权重上限后被本地预算 `-1003` 判定"证据不完整"，且该本地 `-1003` 被通用重试器当成交易所可重试错误反复重试，产生 21 条/24h 告警噪声。本次做"治本 + 降噪"：用游标覆盖水位做 fail-closed 增量重读（A）、修正超时与重试语义（B）、为签名 GET 在连接建立后重签 timestamp/signature（C，不是"预热"）。

---

## 1. 需求目标与验收标准

> 数字口径：告警条数来自服务器近 24h 实测（180 条 warning 中的 21 条 `[-1003] budget exhausted`）；每轮请求数、刷新周期为方向性目标，标注"待架构阶段按窗口粒度核算"，不凭空断言。

| 编号 | 目标 | 可度量验收标准 | 数字来源/口径 |
|------|------|---------------|--------------|
| A1 | 降低每轮历史读取量 | 稳态每轮 `refresh` 发起的 fapi 历史 GET（income/userTrades/fills）次数显著下降，**不再触发** `x-mbx-used-weight-1m>=1800` 导致的 61s 阻塞（这是 `-1003` 的直接诱因） | 实测诱因：`observe()` 在 weight>=1800 时 `blocked_until=now+61`（[historical_read_budget.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/historical_read_budget.py#L50-L53)）；每轮约 30 次历史请求来自 `_collect` 全量重读（见 §5 影响面） |
| A2 | 复用历史必须可证明 | 复用已落库事实前，`coverage_watermark` 对每个 (income 类型 / 持仓币种 fills) 游标区间的水位必须 `>=` 本轮需要的起点；证明不了 → 保留缺口并走 `EvidenceBlocked('source_collection_incomplete')` 拒绝，**不得静默跳过** | 复用既有 `EvidenceBlocked('source_collection_incomplete')`（[equity_service.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/equity_service.py#L252)）与 [coverage_watermark](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/account_cutover.py#L49-L75) |
| B1 | 消除本地预算耗尽的告警噪声 | 近 24h `[-1003] HRS history request budget exhausted` warning **从 21 条降至 0 条**（本地耗尽不再被 `retry_on_failure` 重试、不再打 warning/error） | 实测：retry 日志 10 条（shared.utils）+ export_execution_facts 11 条 |
| B2 | 真实交易所限流仍告警 | 真实交易所 `429` / `-1003 Too many requests` / `418` 仍保留冷却（`observe` 阻塞）与告警，**不得被误判为本地耗尽而静默** | [historical_read_budget.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/historical_read_budget.py#L39-L53) 的 `observe` 语义保持不变 |
| B3 | 去掉重复超时套娃 | 历史请求只保留**一层**等待/超时语义，同一 75s 不再被 `_request` 与 `_request_once` 叠加两遍 | [api_client.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/api_client.py#L45-L85) 两层 `wait_for(...,75)` |
| C1 | 签名 GET 连接建立后重签 | 冷 DNS/TCP/TLS 建连耗时不再耗尽 5s recvWindow：`HrsSignedRequest` 在 aiohttp `ClientRequest.send` 连接建立后才重签 timestamp+signature；重签只对 GET、同源、query 含 `signature`+`timestamp` 且无重复 key 生效，其余原样发送（行为不变） | 既有结论见 `docs/reports/2026-12-06-uid-reconnect-signing.md`、`docs/knowledge/issues/2026-12-04-uid-first-signature-cold-connection.md`；复用 [equity_bridge.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/equity_bridge.py#L37-L94) 的"连接后重签"模式（非额外预热请求） |
| 门禁 | `hrs_equity_not_ready` 不恶化 | 修复后同等 24h 窗口 `hrs_equity_not_ready`（39 条）与 `scan_boundary_timeout`（32 条）**计数不增加** | 实测基线，非本次主目标 |
| 刷新 | 刷新周期不劣化 | 降低历史读取量后，权益刷新周期回到 `refresh_seconds` 附近（compose 默认 60s），门禁有效期 120s 内能完成至少一次刷新 | [refresh](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/equity_service.py#L1797-L1863)、`refresh_seconds` 校验 `0<x<=120`（L141-143）、门禁 expiry 120s（L1157） |

**关于"每轮历史请求数上限"的明确口径**：不硬性规定一个绝对数字（它会随持仓币种数变化），而是以"不再触发 weight>=1800 的 61s 阻塞"作为可观测的等价指标；具体稳态请求数由架构阶段按"近期窗口 + 增量补齐"的窗口粒度算出并写入该环节的验收。

---

## 2. 范围边界

### 2.1 做什么（本次已确认范围）

- **A 治本**：把 `_collect` 的"全量强制重读"改为"近期窗口新鲜重读 + 更早历史复用落库事实"，复用前提是游标覆盖水位可 fail-closed 证明。
- **B 降噪**：去掉重复 75s 套娃；本地预算耗尽不再按可重试错误重试、不再持续 warning；真实交易所 429/-1003/418 保留冷却与告警。
- **C 重签**：`HrsSignedRequest`（闭包注入 `session._request_class`）在 aiohttp `ClientRequest.send` 连接建立后调用 `_resign_signed_get` 重签 timestamp+signature；仅 GET、同源、query 含 signature+timestamp 且无重复 key 才重签，非 GET/跨域/无签名/重复 key 返回 None 原样发送；不扩 recvWindow、不缓存身份。

### 2.2 不做什么（硬约束，写入文档）

1. **不修改资金 / 风控 / 交易口径**；`inception_segment_drawdown_latched` 导致的 `ready=true, allowed=false` 与本任务无关，**不得借机修改风控口径**。
2. **不放宽** `entropy` 之类无关参数。
3. **不扩大 recvWindow**（沿用 2026-12-04 冷连接口径）；**不缓存身份**。
4. **不改** `historical_read_budget.py` 的常量（`MAX_WAIT_SECONDS` / `SOFT_IP_WEIGHT` / `WEIGHT_PER_SECOND`）与语义——除非绕过不了；若必须改，须同步更新 `deployment/hrs-entry-protocol/plan.json` 哈希并列为审批点（见 §5 风险）。
5. 新增时间窗/阈值**禁止硬编码**，必须走环境变量或配置，并在 `docker-compose.yml` 给出默认值。
6. 只能在**本地离线**测试，**不得在服务器跑回测**。
7. 健康/门禁语义不变：证据不完整拒绝入场的既有路径保留。
8. 本次**不 push、不部署**，完成后等用户复审。

---

## 3. 现状根因链（已读源码确认，非猜测）

```
_FreshSink.load_cursor() 恒返回 None（equity_service.py L74-84）
  → ExecutionFactExporter._load_cursor 读不到持久游标（export_execution_facts.py L1054）
  → _collect 每轮从经典切点（2026-11-25T05:32Z 附近）到当前约 2 个 7 天窗口全量重读
     4 类 income × 窗口数 + 每持仓币种 fills × 窗口数 + 末尾再显式重读 fills（L241-250）
     ≈ 每轮约 30 次历史请求
  → 逼近 IP 权重上限，x-mbx-used-weight-1m>=1800
  → observe() 令 blocked_until=now+61（historical_read_budget.py L50-53）
  → admit() 在 now+wait>deadline(now+75) 时抛本地 BinanceAPIError(-1003,...)（L55-68）
  → 该 -1003 不在 _NON_RETRYABLE_ERROR_CODES（binance_api.py L29），且无 retryable 标记
  → retry_on_failure 按 read.max_retries 重试并打 warning/error（utils.py L142/L133）
  → 21 条/24h 告警噪声
```

**实现后收口（2026-12-09）**：上述链条被三处切断——A 用 `collection_start` 收敛 API 采集下界（稳态历史 GET ≈ `4 + S + P`，不再逼近 1800）；B 去两层 `wait_for` 且本地 -1003 转 `HrsLocalBudgetExhausted(retryable=False)`（info、不重试、code 仍 -1003）；C 在连接建立后重签 timestamp/signature（不是预热请求）。真实交易所 -1003/429/418 的冷却与告警保持不变。

---

## 4. 影响面清单

### 4.1 代码文件（按改动可能性，具体以架构/编码环节为准）

| 文件 | 当前事实 | 本次倾向 |
|------|---------|---------|
| [strategies/hrs/equity_service.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/equity_service.py) | `_FreshSink`、`_collect`、`_prove_history_coverage`、`_require_fill_coverage`、`_opening_fill_prefixes`、`_new_coin_lifecycle`、`refresh` | **已改**：A 项增量重读 + 覆盖水位 fail-closed + 报告尾段 `proven_tail_start_ms`；symbol 口径见 §4.1 补注 |
| [strategies/hrs/api_client.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/api_client.py) | `_request`、`_request_once`、`_admitted_history`、`HrsLocalBudgetExhausted`、`HrsSignedRequest` | **已改**：B 项去两层 75s 套娃 + 本地耗尽转不可重试子类；C 项注入 `_request_class` 重签 |
| [strategies/hrs/historical_read_budget.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/historical_read_budget.py) | `admit`/`observe` 抛本地 -1003 | **未改**（不碰 plan.json 哈希门禁），本地 -1003 在 `api_client._admitted_history` 捕获层转 `HrsLocalBudgetExhausted` |
| [scripts/export_execution_facts.py](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/export_execution_facts.py) | `ExecutionFactExporter`、`_load_cursor` | **未改**（A 项方案最终落在 HRS 侧，未注入游标读取源） |
| [scripts/collect_execution_facts.py](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/collect_execution_facts.py) | `collect_window` | **未改**（HRS 侧复用其 `collect_window` 调用，未改其内部） |
| [shared/accounting/account_cutover.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/account_cutover.py) | `coverage_watermark`(L49-75) | 复用（只读），不改 |
| [shared/accounting/economic_ledger.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/economic_ledger.py) | `coverage_gaps`(L254-280) | **新增** `proven_tail_start_ms` 关键字参数（默认 None 行为不变）：声明 `[proven_tail_start_ms, end)` 已由 API 完整覆盖，覆盖门只证明其前段 |
| [shared/accounting/report_reader.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/report_reader.py) | `read_monthly_economic_report`(L92-98) | **新增** `proven_tail_start_ms` 透传给 `coverage_gaps`（默认 None 不变） |
| [shared/accounting/equity_bridge.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/equity_bridge.py) | `_sign_identity_at_transport`/`signed_spot_uid_sha256`(L37-94) | C 项参考其"连接后重签"模式（HRS 侧闭包内实现，未提炼公共助手） |
| [shared/binance_api.py](file:///Users/yl/vscode/Binance_quantitative_trading/shared/binance_api.py) | `_request_read`(L491-506)、`_NON_RETRYABLE_ERROR_CODES`(L29) | **未改**（本地耗尽在 HRS 侧子类处理，不动通用层，避免影响其它策略） |

> **symbol 范围（实现后口径）**：覆盖证明中 income 用 `income_windows(proof_start, collection_start)`（SPECIAL 类从 2026-09-10 起）；fills 的 symbol 取「当前持仓 ∪ `[proof_start, collection_start)` 内 `execution_fact_fill` 出现过的 symbol」，并过滤空值/`UNKNOWN`。不足即抛 `EvidenceBlocked('source_collection_incomplete')`，不静默跳过。

> 注意：`strategies/hrs/Dockerfile` 是 `COPY . /app/` 整体复制（见部署规则），任何项目文件变更都会重建 hrs 镜像；且 `execution-facts-collector` / `income-attribution` / `hrs-acceptance-reporter` 复用同一个 `trading-hrs` 镜像，改动会连带重建这些容器——影响面须显式评估。

### 4.2 测试文件

| 文件 | 说明 |
|------|------|
| [tests/test_strategies/test_hrs_budget_alert_governance.py](file:///Users/yl/vscode/Binance_quantitative_trading/tests/test_strategies/test_hrs_budget_alert_governance.py) | **新增（主证据）**：42+ 用例覆盖 `_prove_history_coverage` 水位足/不足、`HrsLocalBudgetExhausted(retryable=False)`、`_resign_signed_get` 非 GET/跨域/无签名/重复 key 返回 None 等 |
| [tests/test_strategies/test_hrs_historical_read_budget.py](file:///Users/yl/vscode/Binance_quantitative_trading/tests/test_strategies/test_hrs_historical_read_budget.py) | L143-159 哈希门禁**未破**；契约更新：去外层 `wait_for` 后改用例语义（本地耗尽由 `admit` deadline + `HrsLocalBudgetExhausted` 表达） |
| `tests/test_strategies/test_hrs_equity_service.py` | 3 处 `_collect` 调用签名更新为 `_collect(start_ms, collection_start, end_ms, snapshot)` |
| `tests/test_strategies/test_hrs_equity_refresh_timing.py` / `test_hrs_scan_boundary.py` | 刷新周期/门禁不劣化回归（未改语义） |

### 4.3 部署配置

- [docker-compose.yml](file:///Users/yl/vscode/Binance_quantitative_trading/docker-compose.yml)：`hrs-strategy` 段新增 `HRS_EQUITY_FRESH_WINDOW_MINUTES=${HRS_EQUITY_FRESH_WINDOW_MINUTES:-1440}`（已落地并补注释）；`execution-facts-collector` 不动。
- `deployment/hrs-entry-protocol/plan.json`：**未改**（`historical_read_budget.py` 未动，哈希门禁保持）。
- 影响范围：变更落在 `strategies/hrs/`、`shared/accounting/`（`economic_ledger.py` / `report_reader.py` 的 `proven_tail_start_ms`）、`docker-compose.yml`、`tests/` → **`shared/` 或 `docker-compose.yml` 变更会触发 CI 全量重建（10 镜像）**，提交说明须注明。

### 4.4 文档

- 本需求文档（`docs/plans/`）。
- 后续架构设计、编码完成后的 `docs/` 更新（`code-document-curator` 环节），以及 `docs/knowledge/` 沉淀（issue/decision + changelog + INDEX）。

---

## 5. 任务拆解（架构 → 编码 → 测试 → 审查 → 文档）

> 每个子任务给出可执行动作与可验证产物；涉及资金/交易准入的证据链均标「核心业务逻辑」，强制测试不可跳过。

### 阶段 1：架构设计（backend-architect）— 已完成

- [x] **1.1 A 项增量重读方案**：`start_ms`（账本起点）不变，`collection_start = max(start_ms, end - fresh_window)`；经典账户走覆盖证明，PM（cutover=None）保持全量旧行为。
- [x] **1.2 B 项超时/重试语义**：去掉两层 `wait_for`，保留 `historical_read_budget.admit` 自带 75s deadline（锁等待不计入）；本地 -1003 在 `_admitted_history` 捕获转 `HrsLocalBudgetExhausted(retryable=False)`；真实 -1003/429/418 在 try 外原样冒泡。
- [x] **1.3 C 项重签接入**：`HrsSignedRequest` 闭包注入 `session._request_class`，连接建立后 `_resign_signed_get` 重签；非 GET/跨域/无签名/重复 key 返回 None 原样发送。
- [x] **1.4 配置项与门禁影响**：仅新增 `HRS_EQUITY_FRESH_WINDOW_MINUTES`（默认 1440，范围 1..10080，非法回退 1440 + warning）；未改 `historical_read_budget.py`。

### 阶段 2：编码实现（python-engineer）— 已完成

- [x] **2.1 A 项编码**：`_prove_history_coverage` 覆盖证明 + `_collect` 签名 + `_require_fill_coverage` + 报告尾段 `proven_tail_start_ms`（经典传 `snapshot['collection_start_ms']`，PM 为 None）。
- [x] **2.2 B 项编码**：`api_client.py` 去两层 `wait_for` + `HrsLocalBudgetExhausted`；`historical_read_budget.py` 未改。
- [x] **2.3 C 项编码**：`HrsSignedRequest` + `_install_signed_request`（未提炼公共助手，收敛在 `strategies/hrs/`）。
- [x] **2.4 配置落点**：`docker-compose.yml` 补 `HRS_EQUITY_FRESH_WINDOW_MINUTES` 默认值。

### 阶段 3：测试（强制）— 已完成

- [x] **3.1 代码检测**：硬编码 / 重复代码 / 幽灵参数 / 单函数行数。
- [x] **3.2 幻觉测试**：import、方法签名、配置 key、路径、异常路径、异步上下文、硬编码逐项核对。
- [x] **3.3 功能测试**：HRS 三组 + contract 合计 **84 passed / 75 skipped**（skipped 为本地无 PostgreSQL）；新增 `tests/test_strategies/test_hrs_budget_alert_governance.py`（42+ 用例）。
- [x] **3.4 覆盖率验证**：核心逻辑/边界/错误处理按离线用例覆盖；`test_hrs_historical_read_budget.py` 哈希门禁与锁释放回归保持通过。

### 阶段 4：审查与文档对照 — 已完成

- [x] **4.1 深度审查**：fail-closed 不静默跳过；本地/真实 -1003 用子类区分；重签不阻断。
- [x] **4.2 文档对照**：本文件 + 架构文档 + `docs/knowledge/` + 部署配置 + 数据库设计。

### 阶段 5：文档更新（code-document-curator）— 已完成

- [x] **5.1 更新/新增**：架构/部署/数据库设计说明、`docs/knowledge/` issue/decision/changelog/INDEX 沉淀。

---

## 6. 风险与回滚

| 风险 | 说明与缓解 |
|------|-----------|
| **R1 plan.json 哈希门禁** | [test_scoped_release](file:///Users/yl/vscode/Binance_quantitative_trading/tests/test_strategies/test_hrs_historical_read_budget.py#L143-L159) 对 `historical_read_budget.py` 做 sha256 断言。**本轮未改该文件，门禁未破**；`equity_service.py` 不受哈希比对约束。 |
| **R2 双采集器游标一致性** | `execution-facts-collector`（30s，单写者）与 HRS `refresh` 都涉及 `trading.execution_fact_cursor`。**结论**：`_FreshSink.save_cursor` 在经典账户（cutover 非 None）no-op（游标由连续采集器单写者推进）；PM（cutover=None，独自身份）才委托写。HRS 只读 `coverage_watermark`。 |
| **R3 证据完整性 fail-closed** | 复用历史必须可证明，不足抛 `EvidenceBlocked('source_collection_incomplete')`，不静默跳过（含空游标、跨切点、page_complete=False）。 |
| **R4 本地 -1003 与真实 -1003 混淆** | 本地耗尽由 `budget.admit` 抛、在 try 内转 `HrsLocalBudgetExhausted(retryable=False)`（info 级、不重试）；真实 -1003/429/418 在 try 外，保留冷却与告警。 |
| **R5 刷新周期 vs 门禁 120s** | A 项降量后每轮历史 GET 由约 30 次收敛到 `4 + S + P`；门禁仍 120s，验收盯 `hrs_equity_not_ready` 不恶化。 |
| **R6 镜像连带重建** | 本次同时改 `shared/accounting/` 与 `docker-compose.yml` → **必然触发 CI 全量重建（10 镜像）**；hrs 镜像 `COPY . /app/`，提交说明须标注。 |
| **R7 尾段 fill-only symbol** | 见 §9 已知假设：尾段 symbol 依赖连续采集器已落库的 fill 事实。 |
| **回滚** | 本次未 push；后续 push 后异常按 deployment.md 回滚：`docker compose stop trading_system-hrs` 或 `git revert` 后重 push。 |

---

## 7. 待确认事项 — 结论（已定）

1. **A 项"近期窗口"时长**：确定为 `HRS_EQUITY_FRESH_WINDOW_MINUTES`，默认 **1440 分钟（24h）**，范围 1..10080，非法回退 1440 + warning。调小更激进降量但更依赖连续采集器水位；调大更保守但 API 负载更高。
2. **`_FreshSink` 去留**：**保留但按账户区分写游标**——经典账户（cutover 非 None）`save_cursor` no-op（连续采集器单写者推进）；PM（cutover=None）委托写（HRS 自身是唯一游标写者）。`load_cursor` 恒 None（保持新鲜重读）。
3. **本地 -1003 标记落点**：落在 `api_client._admitted_history` 捕获层，转 `HrsLocalBudgetExhausted(retryable=False)`；**未改 `historical_read_budget.py`**，plan.json 哈希门禁未破。
4. **非 fapi 签名接口是否需要 C 项**：C 项对「非 GET / 跨域 / 无签名 / 重复 key」天然返回 None（行为不变），覆盖所有签名 GET；未单独扩展非历史路径。

---

## 8. 已知假设与遗留（用户复审时须知晓）

1. **尾段 fill-only symbol 假设**：报告尾段 `[collection_start, end]` 声明由 API 新鲜采集完整覆盖，其 symbol 集合依赖连续采集器已把 `[proof_start, collection_start)` 的成交 symbol 落库到 `execution_fact_fill`；若某 symbol 仅在该尾段发生而采集器尚未落库，覆盖证明不包含该 symbol（属已知假设，非静默跳过——缺口由新鲜采集窗口即时补齐）。
2. **未恢复总超时上限**：删除两层 75s `asyncio.wait_for` 后，单次历史请求不再有"整个重试链"的总超时上限，仅保留 `admit` 的 75s deadline（锁等待不计入）；更长的总耗时由 `refresh` 周期与门禁 120s 自然约束。此为有意取舍（避免队列尾部被误判耗尽），但不等于恢复旧的双层超时。
3. **采集器 retention gap 与停机依赖**：水位证明确认「采集器已覆盖」，不等于「采集器一定持续在线」；采集器停机/保留期缺口期间，HRS 侧会 fail-closed 拒绝复用（等下一轮重试），不会静默用不完整历史。

---

> 本文件由需求分析产出，后续环节按 development-workflow 流程：架构设计 → 编码 → 代码检测 → 强制测试 → 审查与文档对照 → 文档更新 →（用户复审后）push 部署。
