# HRS 历史读取预算告警治理——架构设计

- 日期：2026-12-09
- 阶段：架构设计（前置关卡第 2 环，backend-architect）
- 上游需求：[2026-12-09-hrs-history-budget-alert-governance.md](2026-12-09-hrs-history-budget-alert-governance.md)（范围 A 降载 + B 超时/重试语义 + C 冷连接签名）
- 状态：**A/B/C 已实现，测试 HRS 三组 + contract 合计 84 passed / 75 skipped（skipped 为本地无 PostgreSQL），未部署、未 push**（等用户复审）
- 约束遵循：禁止硬编码、禁止重复代码、不改资金/风控口径、不改 `historical_read_budget.py`（plan.json 哈希门禁保持）

> 所有行号、函数名、常量、SQL、异常语义均已逐一核对源码，未引用不存在的符号。**注**：§2.5 的 C 项在实现阶段由「抛 ValueError 阻断」改为「重复 key 返回 None 原样发送」；§2.5 与 §9 已按实际实现改写，原设计稿保留在历史版本中。

---

## 1. 方案总览与数据流

核心思想：**账本起点（start_ms）与 API 采集起点（collection_start）解耦**。ledger/`_commit` 必须看全历史，但 API 只对「近期新鲜窗口」全量重读，更早区间依赖连续采集器（`execution-facts-collector`，30s 周期）已落库的游标覆盖水位做 fail-closed 证明。

```
refresh(start_ms 账本起点, end_ms=now)
 │
 ├─ collection_start = max(start_ms, end_ms - HRS_EQUITY_FRESH_WINDOW_MINUTES*60*1000)
 │
 ├─ 1) 覆盖证明（纯只读，不发 API）
 │     [start_ms, collection_start) 区间：
 │     对 4 类 income(kind, symbol=None) + 持仓 symbol 的 fills，
 │     用 _CURSOR_SQL 读 execution_fact_cursor，
 │     用 coverage_watermark 断言水位 >= collection_start。
 │     不足 → 记录 gaps（最终 EvidenceBlocked('source_collection_incomplete') 拒绝）
 │
 ├─ 2) 新鲜采集（发 API，受历史读取预算控制）
 │     collect_window(exporter, db, collection_start, end_ms+1)
 │       ├─ 4 类 income × 窗口
 │       └─ 每个涉及 symbol 的 fills × 窗口（含末尾持仓 symbol 显式重读）
 │     事实落库 execution_fact_income / execution_fact_fill（经典账户 _FreshSink 只写事实、不写游标；PM 委托写游标）
 │
 ├─ 3) 账本（全历史，仅 DB 读，不发 API）
 │     _opening_fill_prefixes / _authenticate_order_owners / _funding_publication_evidence
 │     → _commit → _read_source(start_ms, end_ms) 读 execution_fact_* 全历史
 │     → ledger / gate / projection
```

数据流图（mermaid）：

```mermaid
flowchart LR
    A[refresh] --> B[start_ms 账本起点<br/>不变]
    A --> C[collection_start<br/>max(start_ms, now-新鲜窗口)]
    B --> D[覆盖证明<br/>coverage_watermark<br/>读 execution_fact_cursor]
    C --> E[新鲜采集<br/>collect_window<br/>income+fills]
    D -->|水位不足| F[gaps]
    E -->|error/page_incomplete| F
    F --> G[EvidenceBlocked<br/>source_collection_incomplete]
    D -->|水位足| H[_commit 账本<br/>_read_source 全历史<br/>仅 DB 读]
    E --> H
    H --> I[ledger/gate/projection]
```

---

## 2. 精确改动清单

### 2.1 配置项与 compose 落点

| 环境变量 | 默认值 | 读取位置 | compose 落点 |
|---------|--------|---------|-------------|
| `HRS_EQUITY_FRESH_WINDOW_MINUTES` | `1440`（24h） | `equity_service.py`（服务构造/模块级读取） | `docker-compose.yml` `hrs-strategy.environment` 段 |

- 代码侧读取：`int(os.getenv('HRS_EQUITY_FRESH_WINDOW_MINUTES', '1440'))`，默认值在需求文档与本设计中有据可查（24h 覆盖门禁 120s 数十倍 + 一个 7 天窗口以内）。
- compose 侧新增一行：

```yaml
      - HRS_EQUITY_FRESH_WINDOW_MINUTES=${HRS_EQUITY_FRESH_WINDOW_MINUTES:-1440}
```

> 不新增重签开关：C 项对「非 GET / 跨域 / 无签名 / 重复 key」路径天然返回 None、原样发送，回退等价于现状行为，无需运行期开关即可安全回滚。

### 2.2 文件与函数改动（全部落在 `strategies/hrs/` + compose + tests）

| 文件 | 函数/类 | 改动类型 | 说明 |
|------|--------|---------|------|
| [equity_service.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/equity_service.py) | `_FreshSink(write_cursors)` | 修改 | 经典 `write_cursors=False` → `save_cursor` no-op；PM `write_cursors=True` → 委托写（见 2.3 / 2.3.2）；`load_cursor` 恒 None |
| 同上 | `_collect` | 修改签名 | `(self, start, end, snapshot)` → `(self, start_ms, collection_start, end_ms, snapshot)`；先水位证明再新鲜采集 |
| 同上 | `_prove_history_coverage`（新增） | 新增 | 纯只读水位证明，返回 gaps 列表 |
| 同上 | `_opening_fill_prefixes` | 修改签名 | 增加 `collection_start` 参数；`export_fills` 下界收敛 + fail-closed |
| 同上 | `_authenticate_order_owners` / `_new_coin_lifecycle` | 修改签名 | 透传 `collection_start`；`_new_coin_lifecycle` 内 `export_fills` 下界收敛 |
| 同上 | `refresh` | 修改 | 计算 `collection_start`，传入上述函数 |
| [api_client.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/api_client.py) | `_request` | 修改 | 去掉外层 `asyncio.wait_for`（B） |
| 同上 | `_request_once` | 修改 | 去掉内层 `asyncio.wait_for`（B） |
| 同上 | `_admitted_history` | 修改 | 捕获 `admit` 本地 -1003 → `HrsLocalBudgetExhausted`（B） |
| 同上 | `HrsLocalBudgetExhausted`（新增） | 新增 | 继承 `BinanceAPIError`，`retryable=False` |
| 同上 | `_require_fill_coverage`（新增） | 新增 | 经典下界早于 collection_start 时用游标证明覆盖；collection_start=None（PM）直接跳过 |
| 同上 | `HrsSignedRequest` / `_resign_signed_get`（新增） | 新增 | `aiohttp.ClientRequest` 子类，连接建立后重签；重复 key 返回 None（C） |
| 同上 | `_install_signed_request`（新增） | 新增 | 闭包注入 `session._request_class`（C） |
| [docker-compose.yml](file:///Users/yl/vscode/Binance_quantitative_trading/docker-compose.yml) | `hrs-strategy.environment` | 修改 | 新增 1 行环境变量 |

### 2.3 `_FreshSink.save_cursor` 结论：经典 no-op / PM 委托写（按账户区分）

```python
class _FreshSink:
    """强制新鲜重读；事实写入保留，游标推进按账户区分。"""
    def __init__(self, db, *, write_cursors: bool = False):
        self.sink = PostgresExecutionFactsSink(db)
        self.write_cursors = write_cursors

    async def load_cursor(self, *args):
        return None  # 保持新鲜重读语义

    async def save_cursor(self, cursor):
        if not getattr(self, 'write_cursors', False):
            return None  # 经典账户：不写游标，交给连续采集器单写者推进
        return await self.sink.save_cursor(cursor)  # PM：HRS 是唯一写者，委托写

    def __getattr__(self, name):
        return getattr(self.sink, name)
```

理由（有据）：
1. **双写者竞争（R2）**：`execution-facts-collector`（单写者，30s 周期）与 HRS `refresh` 均读/写 `execution_fact_cursor`。HRS 侧写游标会与连续采集器对同一 `(source, account_id, income_type, symbol, window_start_ms)` 键竞争推进，且 HRS 的 `window_start_ms` 随 `collection_start` 每轮漂移，产生大量 `ON CONFLICT ... DO UPDATE` 新键行。
2. **表膨胀**：实测该表已有 1.7 万 income / 4.6 万 userTrades 行；HRS 每轮写游标是持续膨胀源之一。
3. **不影响 fail-closed**：`_run_export_loop` 的 `_commit_transaction` 里，经典账户 `save_cursor` no-op 不抛异常 → `_save_cursor_checked` 返回 `[]`，不会把 `page_complete` 置 False；事实（`upsert_fills/upsert_income`）仍正常落库，这才是 `_read_source` 与 `coverage_watermark` 的数据来源。经典账户游标推进完全交给连续采集器，HRS 只读水位证明；PM 例外见 §2.3.2。
4. **不影响 `_opening_fill_prefixes`/`_new_coin_lifecycle`**：它们的 `export_fills` 用同一个 `_FreshSink`，目的本来就是「重读 fills 并 upsert 到 `execution_fact_fill`」，不依赖游标写。

#### 2.3.1 `proven_tail_start_ms`（报告尾段闭环，实现补记）

上面只解决"事实写入"，但报告层的 `coverage_gaps` 仍会把 `[collection_start, end]` 当成"需要游标证明"的区间——该段本就由本轮 API 新鲜采集覆盖，不应要求采集器水位。为此新增 `proven_tail_start_ms`：

- `shared/accounting/economic_ledger.coverage_gaps(..., proven_tail_start_ms=None)`：`proof_end = min(end_ms, max(start_ms, proven_tail_start_ms or start_ms))`；对 income 用 `income_windows(start_ms, proof_end)`、对 fills 用 `start_ms → proof_end`；`proof_end <= start_ms` 时返回 `[]`（整窗由 API 覆盖）。默认 None 行为完全不变。
- `shared/accounting/report_reader.read_monthly_economic_report(..., proven_tail_start_ms=None)`：原样透传。
- `equity_service` 在 `_commit_accepted_history` 的 `current_report` 与 `_read_source` 读报告处，**经典账户传 `snapshot['collection_start_ms']`**，声明 `[collection_start, end]` 由 API 新鲜采集完整证明；`historical_report` 仍保持严格（不传，走完整游标证明）。

#### 2.3.2 PM 账户旧行为（cutover=None）

- `refresh` 中 `cutover = account_cutover_ms(self.account)`：`cutover is not None`（经典）→ `collection_start = max(start_ms, end - fresh_window)`，并把**非 None** 传给下游守卫；`cutover is None`（PM）→ `collection_start = start_ms`，且 `_downstream_collection_start = None`。
- `_require_fill_coverage` / `_opening_fill_prefixes` / `_new_coin_lifecycle` 收到 `collection_start=None` 时**直接跳过覆盖守卫、不收敛 API 下界**，恢复"全量从 start_ms 开始"的旧行为。
- `_FreshSink(write_cursors=True)`：PM 无独立连续采集器，HRS 自己是唯一游标写者 → 委托写游标；经典账户 `write_cursors=False` → `save_cursor` no-op。

### 2.4 B 项：去套娃 + 本地耗尽独立异常

现状两层 `wait_for`（外层 `_request` 包整个 `super()._request` 重试链，内层 `_request_once` 包「锁等待 + admit + HTTP」），加上 `admit` 自带 75s deadline，共三层时间语义。队列尾部请求在锁上排队 60s 后，内层 wait_for 只剩 15s，被误判为预算耗尽。

改法：

1. `_request`：删除 `asyncio.wait_for(operation, ...)`，改为 `return await operation`（保留 `history_weight` 早退分支）。
2. `_request_once`：删除 `asyncio.wait_for(self._admitted_history(...), ...)` 及其 `except asyncio.TimeoutError` 分支，改为 `return await self._admitted_history(...)`。
3. `_admitted_history`：把 `budget.admit` 单独 try，捕获本地 -1003：

```python
async def _admitted_history(self, method, endpoint, params, signed, weight):
    url = self.base_url + (self._get_endpoint(endpoint) if signed else endpoint)
    budget = self.historical_budget(url)
    async with budget.lock:
        try:
            await budget.admit(weight, url)   # 自带 75s deadline，锁等待不计入
        except BinanceAPIError as exc:
            if exc.code == -1003:
                # 固定文案（非 exc.message），保留 budget 关键字以兼容既有测试断言
                raise HrsLocalBudgetExhausted(
                    'HRS history request budget exhausted (local); evidence remains incomplete'
                ) from exc
            raise
        return await super()._request_once(method, endpoint, params, signed)
```

4. 独立异常类：

```python
class HrsLocalBudgetExhausted(BinanceAPIError):
    """本地历史读取预算耗尽（admit 主动让路），非交易所限流，不可重试。"""
    retryable = False
```

区分机制（R4）：**本地 -1003 只可能由 `budget.admit` 抛出**，且边界上 `super()._request_once`（真实交易所响应 -1003/429/418）在 try 块之外，天然分离：
- 本地 -1003 → `HrsLocalBudgetExhausted(retryable=False)` → `retry_on_failure` 命中 `getattr(e,'retryable',True) is False` → `info` 级、不重试、直接抛（[utils.py L95-102](file:///Users/yl/vscode/Binance_quantitative_trading/shared/utils.py#L95-L102) 已原生支持）。
- 真实 -1003/429/418 → 仍走 `super()._request_once` 的 `_raise_with_rate_limit_cooldown`，`observe` 冷却不变，`retry_on_failure` 照常重试 + warning，不误伤（B2）。

> 不改 `historical_read_budget.py`：`MAX_WAIT_SECONDS`/`admit`/`observe` 语义原样保留，plan.json 哈希门禁不受影响。

### 2.5 C 项：连接建立后重签（`HrsSignedRequest`）

复用 [equity_bridge.py `_sign_identity_at_transport`](file:///Users/yl/vscode/Binance_quantitative_trading/shared/accounting/equity_bridge.py#L37-L64) 的「在 `ClientRequest.send` 里、连接已建立后重签」模式，**不额外发预热请求**（"预热"是旧提法，实际是"连接建立后重签"）。

实现落点 `api_client.py`：

1. `_init_session` 首次创建 session 时调用 `_install_signed_request()`（重复调用不会重复建类）。
2. `_install_signed_request` 用**闭包捕获** `captured_client = self` 与 `captured_origin = yarl.URL(self.base_url).origin()`，在函数内定义 `class HrsSignedRequest(aiohttp.ClientRequest)`：
   - 静态方法 `_resign_signed_get(client, method, url)`：纯函数，返回新 URL 或 `None`。判定顺序——`method != 'GET'` → None；`url.origin() != captured_origin` → None；`list(url.query.items())` 后 `len(dict) != len(pairs)`（**重复 key**）→ **返回 None 原样发送，不抛 ValueError**；query 无 `signature`/`timestamp` → None；否则 `pop('signature')`、`params['timestamp'] = int(time.time()*1000)`、`params['signature'] = client._generate_signature(params)`，`return url.with_query(params)`。
   - `async def send(self, connection)`：先 `new_url = self._resign_signed_get(captured_client, self.method, self.url)`，`new_url is not None` 时 `self.url = new_url`，再 `return await super().send(connection)`。
3. 注入：`self.session._request_class = HrsSignedRequest`。

关键语义（按实际实现）：

| 场景 | 行为 |
|------|------|
| 非 GET（POST/DELETE/写） | `_resign_signed_get` 返回 None → 原样发送，签名沿用 `_request_once` 已生成值 |
| 跨域（重定向） | origin 不等 → None，原样发送 |
| 无 `signature` 或 `timestamp`（public GET） | None，原样发送 |
| **query 有重复 key** | **None，原样发送**（保持现状，不阻断请求；不抛错） |
| 正常签名 GET | 连接建立后以新 timestamp+signature 重签，其余参数顺序与 `_generate_signature` 逻辑原样复用 |

不扩 recvWindow、不缓存身份：重签仅更新时间戳与签名。

> 重复代码评估：`_sign_identity_at_transport` 有强 spot identity 特异性（白名单 endpoint、禁止跨域/写请求），与 HRS 的「所有 signed GET」语义不同；HRS 侧新增 origin 守卫 + 参数重复检测，不构成「连续 5 行以上相同」的重复代码（coding-standards 阈值）。本轮未下沉 `shared/accounting/signed_transport.py`。

---

## 3. fail-closed 判定矩阵

| 场景 | 判定 | 行为 |
|------|------|------|
| 游标缺失（某 income kind） | `coverage_watermark(...) < collection_start` | gaps 追加 `income:{kind}:{start_ms}-{collection_start}` → `EvidenceBlocked('source_collection_incomplete')` 拒绝 |
| 游标缺失（持仓 symbol fills） | 同上 | gaps 追加 `fills:{symbol}:...` → 拒绝 |
| `page_complete=False` | `coverage_watermark` 过滤掉非 True 行 → 水位不足 | 拒绝（不静默跳过） |
| 跨切点（cutover 落在 [start_ms, collection_start)） | `coverage_watermark` 按 `source`/`cutover` 分段拼接 | 拼接成功且水位足 → 通过；否则拒绝 |
| 水位不足（连续采集器落后） | `watermark < collection_start` | 拒绝，等下一轮 refresh 重试 |
| 持仓新增 symbol | 新 symbol 无游标 → `watermark = start_ms` | 拒绝，等连续采集器覆盖 |
| `collection_start == start_ms`（新鲜窗口 ≥ 账本起点） | 无历史区间 | 跳过证明，直接新鲜全量采集 |
| 新鲜窗口采集 error/`page_complete=False` | `collect_window` 返回 gaps | `EvidenceBlocked('source_collection_incomplete')` 拒绝（既有路径保留） |

关键保证：**任何证明不了的历史区间都不静默跳过**，统一收敛到既有 `EvidenceBlocked('source_collection_incomplete')` 拒绝，健康/门禁语义不变。

### 3.1 水位证明与 `collect_window` historical backfill 的关系

`collect_window` L226-265 的 backfill 仅在 classic 模式且 `cutover < start_ms` 时触发，且**只补 fills、不补 income**、每轮 `MAX_BACKFILL_WINDOWS=2` 且按 pending 集合轮转（offset）。设计关系：

- **水位证明（HRS 侧）是硬门槛**：income（4 类）+ fills 全部覆盖到 `collection_start` 才允许复用，纯只读、不发 API。
- **backfill（采集器侧）是尽力补齐**：只补 fills 缺口，不覆盖 income。稳态下连续采集器已把水位推到 `now` 附近，`coverage_watermark(cutover, collection_start)` 达标，backfill 的 `pending` 为空，不触发。
- 因此传入 `collection_start` 后 backfill 被「启用」，但不会每轮重读历史：它只在水位落后时对 fills 增量补 2 窗口；income 缺口由水位证明直接 fail-closed（不依赖 backfill 补 income）。

---

## 4. 对现有测试契约的影响

### 4.1 必须改（不是放宽，是语义修正）

| 测试 | 位置 | 为何必须改 | 新语义 |
|------|------|-----------|--------|
| `test_history_public_operation_timeout_does_not_reset_for_retries` | [test_hrs_historical_read_budget.py L82-92](file:///Users/yl/vscode/Binance_quantitative_trading/tests/test_strategies/test_hrs_historical_read_budget.py#L82-L92) | 依赖外层 `wait_for` 抛 TimeoutError；去掉外层后 `_request` 直接透传 `super()._request`，测试前提失效 | 改为断言「`_request` 不再有独立 75s 包整个重试链的超时；本地耗尽由 `admit` deadline + `HrsLocalBudgetExhausted(retryable=False)` 表达」 |
| `test_hrs_equity_service.py` 中 `_collect(start, end, snapshot)` 调用（L216/L780/L1063） | [test_hrs_equity_service.py](file:///Users/yl/vscode/Binance_quantitative_trading/tests/test_strategies/test_hrs_equity_service.py) | `_collect` 签名增参 | 改为 `_collect(start_ms, collection_start, end_ms, snapshot)`，并补水位证明/拒绝断言 |

### 4.2 需验证（大概率不改，仅确认语义不破）

- [test_hrs_historical_read_budget.py L143-159](file:///Users/yl/vscode/Binance_quantitative_trading/tests/test_strategies/test_hrs_historical_read_budget.py#L143-L159) `test_scoped_release...`：**哈希门禁不破**（不改 `historical_read_budget.py`；equity_service 仅断言 64 位字符串，L154-155 只对 historical_read_budget 做 sha256 断言）。
- [test_hrs_historical_read_budget.py L162-173](file:///Users/yl/vscode/Binance_quantitative_trading/tests/test_strategies/test_hrs_historical_read_budget.py#L162-L173) `test_history_timeout_releases_budget_lock_without_dispatch`：`admit` 抛 `HrsLocalBudgetExhausted`（message 含 `budget`，`match='budget'` 仍命中；`base.assert_not_awaited()` 仍成立，因为 `admit` 抛后 `super()._request_once` 不执行；`async with budget.lock` 自动释放）。

### 4.3 必须新增

| 新增测试 | 覆盖点 |
|---------|--------|
| A：水位覆盖 → 复用（income 4 类 + fills） | `coverage_watermark >= collection_start` 时不再 API 重读历史 |
| A：水位不足 / 空游标 / 跨切点 / `page_complete=False` → `EvidenceBlocked` | fail-closed 判定矩阵全覆盖 |
| A：`_FreshSink.save_cursor` no-op 不写 `execution_fact_cursor` | 事实仍落库、游标零写入 |
| B：本地 -1003 → `retryable=False` + info 级 + 不重试 | `retry_on_failure` 不重试 |
| B：真实 -1003/429/418 → 冷却 + warning 保留 | B2 不误判 |
| B：去套娃后锁等待不计入 admission deadline | 队列尾部不误判 |
| C：冷连接重签不破坏现有签名；非 GET/跨域/无签名不重签 | C1 不阻断 + 签名正确性 |

---

## 5. 每轮稳态历史请求数估算（方向性，窗口粒度核算）

口径：`history_weight` 只统计 `/fapi/v1/income`、`/papi/v1/um/income`（weight 30）、`/fapi/v1/userTrades`、`/papi/v1/um/userTrades`（weight 5）四类 GET；funding rate history、markPriceKlines 不计入（不触发 `-1003`），但计入刷新耗时。

设新鲜窗口 W（默认 24h），持仓/成交涉及 symbol 数 N（含 collect_window 内 symbols S 与末尾持仓显式重读 P，二者有重叠）：

| 请求来源 | 稳态每轮次数 | 说明 |
|---------|-------------|------|
| income 4 类 | `4 × ceil(W / 7d)` = 4 | W=24h < 7d，1 窗口 |
| fills（collect_window 内 symbols） | `S × ceil(W / 7d)` = S | |
| fills（末尾持仓显式重读） | `P × ceil(W / 7d)` = P | |
| **合计（受 budget 控制）** | **≈ 4 + S + P** | 对比现状 ≈ 30（账本起点 14 天 → 2 窗口 + 显式重读） |

- 现状每轮 ≈ 30 次的来源：`_collect` 从经典切点（约 2 个 7 天窗口）全量重读 4 类 income × 2 窗口 + 每 symbol fills × 多窗口 + 末尾显式重读。
- 改后：24h 窗口仅 1 个 7 天窗口，历史区间只读游标水位（0 次 API），每轮历史 GET 收敛到 `4 + S + P`（典型 3~6 个 symbol 时 ≈ 10 次量级，远低于 30）。
- 验收指标等价：**不再触发 `x-mbx-used-weight-1m >= 1800` 的 61s 阻塞**（`-1003` 直接诱因），刷新周期回到 `refresh_seconds`（默认 60s）附近，`hrs_equity_not_ready`/`scan_boundary_timeout` 计数不增加。

---

## 6. 风险、回滚、镜像重建

### 6.1 风险

| 风险 | 缓解 |
|------|------|
| R1 plan.json 哈希门禁 | 不改 `historical_read_budget.py`；`equity_service.py` 不在 sha256 比对范围 |
| R2 双写者游标竞争 | `_FreshSink.save_cursor` no-op，游标推进完全交连续采集器，HRS 只读水位 |
| R3 证据完整性 fail-closed | 水位不足统一 `EvidenceBlocked`，不静默跳过，专项测试锁定 |
| R4 本地/真实 -1003 混淆 | `admit` 边界捕获转 `HrsLocalBudgetExhausted(retryable=False)`；真实 -1003 在 try 之外，冷却/告警保留 |
| R5 刷新周期 vs 门禁 120s | 降量后刷新耗时收敛，盯 `hrs_equity_not_ready` 不恶化 |
| R6 镜像连带重建 | 见 6.3 |
| R7 冷连接重签引入异常 | 非 GET/跨域/无签名不重签，回退现状；参数重复 fail-closed |

### 6.2 回滚

- 代码回滚 `git revert`（本次不 push；后续一旦 push 异常，按 deployment.md：`docker compose stop trading_system-hrs` 或 `git revert` 后重 push）。
- C 项天然可回退（不重签即现状行为）；A/B 项靠代码回滚。

### 6.3 是否触发全量镜像重建

- 改动文件（实际）：`strategies/hrs/equity_service.py`、`strategies/hrs/api_client.py`、`shared/accounting/economic_ledger.py`、`shared/accounting/report_reader.py`（`proven_tail_start_ms`）、`docker-compose.yml`、`tests/`。
- `trading-hrs` 的 Dockerfile 是 `COPY . /app/` 整体复制，任何项目文件变更都重建 hrs 镜像；`execution-facts-collector`/`income-attribution`/`hrs-acceptance-reporter` 复用同一镜像，会连带 recreate。
- **`shared/` 与 `docker-compose.yml` 均变更 → CI diff 判定「全部重建」**（deployment.md §2.2）。本次**必然触发全量重建（10 镜像）**。提交说明须标注影响容器范围。
- 未改 `scripts/`、`historical_read_budget.py`；`plan.json` 哈希门禁保持。

---

## 7. 实施顺序与验证命令

### 7.1 编码子任务（python-engineer，按序）

1. **A1**：`equity_service.py` 新增新鲜窗口读取 + `collection_start` 计算 + `_prove_history_coverage` + `_collect` 改签名（水位证明 + 新鲜采集）。
2. **A2**：`_FreshSink.save_cursor` no-op；`_opening_fill_prefixes`/`_new_coin_lifecycle` 的 `export_fills` 下界收敛 + fail-closed；`refresh` 传 `collection_start`。
3. **B1**：`api_client.py` 去两层 `wait_for` + `HrsLocalBudgetExhausted` + `_admitted_history` 捕获转换。
4. **C1**：`api_client.py` `HrsSignedRequest` + `_init_session` 注入。
5. **D1**：`docker-compose.yml` 补环境变量默认值。

### 7.2 验证命令（本地离线，禁止服务器回测）

```bash
python -m compileall strategies/hrs/
python -m pytest tests/test_strategies/test_hrs_historical_read_budget.py -q          # 哈希门禁 + 锁释放回归
python -m pytest tests/test_strategies/test_hrs_api_client.py -q                      # B/C 项
python -m pytest tests/test_strategies/test_hrs_equity_service.py -q                  # A 项（_collect 签名变更）
python -m pytest tests/test_strategies/test_hrs_equity_refresh_timing.py \
                 tests/test_strategies/test_hrs_scan_boundary.py -q                   # 刷新周期/门禁不劣化
```

---

## 8. 影响面分析

- **容器**：`trading-hrs`（+ 复用该镜像的 `execution-facts-collector`、`income-attribution`、`hrs-acceptance-reporter`）；因 compose 变更，全量重建（见 6.3）。
- **数据库表**：只读 `trading.execution_fact_cursor`（水位证明）；事实表 `execution_fact_income`/`execution_fact_fill` 继续 upsert；**不再新增游标行**。
- **共享模块**：复用 `coverage_watermark`/`_CURSOR_SQL`/`INCOME_SOURCES`/`FILL_SOURCES`/`INCOME_TYPES`/`retry_on_failure`，均只读复用，不改。
- **需同步文档**：`docs/knowledge/`（issue：本地/真实 -1003 区分口径；decision：账本起点与采集起点解耦 + `_FreshSink.save_cursor` no-op）+ 当日 changelog + INDEX；`docs/reports/2026-12-06-uid-reconnect-signing.md`、`docs/knowledge/issues/2026-12-04-uid-first-signature-cold-connection.md` 的冷连接结论与 C 项一致，无需改写（仅引用）。

---

## 9. 待确认事项 — 结论（已定）

1. **新鲜窗口默认 1440 分钟（24h）**：已采用，可用 `HRS_EQUITY_FRESH_WINDOW_MINUTES` 调整（1..10080，非法回退 1440 + warning）。调小更激进降量、更依赖采集器水位；调大更保守、API 负载更高。
2. **C 项是否提炼公共助手**：**未提炼**，保持 `strategies/hrs/api_client.py` 内闭包实现；未下沉 `shared/accounting/signed_transport.py`（避免触发额外 shared 变更）。
3. **`_funding_publication_evidence` / `_historical_marks` 的历史请求**：**保持现状**（funding rate / markPriceKlines 不在 budget、触及资金口径，本轮不收敛）。
4. **C 项参数重复处理**：由设计稿的「抛 ValueError fail-closed」改为**返回 None 原样发送**（不阻断请求），已按实现更新 §2.5。

> 本文件为架构设计，不写实现代码；后续按 development-workflow：编码 → 代码检测 → 强制测试 → 审查与文档对照 → 文档更新 →（用户复审后）push 部署。
