# 全系统 API 请求审计与启动预算修复（2026-12-30）

> 审计对象：生产提交 `0445055b`（Actions Run `52549377504`）
> 审计时间：2026-12-30 08:40–09:05（北京时间）
> 约束：只读审计 + 针对性修复；**未提高本地预算上限 1800、未降低风控/采样标准、未改变交易规则、未解除网格锁定、未影响其他项目**。

## 1. 结论摘要

1. WebSocket 改造已生效：K 线日常行情走 WebSocket，REST 只用于断连补齐与 5 分钟抽样校验。
2. **仍然存在大量 REST 请求**：账户、持仓、成交、资金流水、风险采样、收益归因、挂单/条件单、历史成交采集全部依赖 REST。
3. 本次额度异常**主要是本地预算保护机制自身造成的让路**，不能认定为币安真实额度耗尽：
   - 临近窗口出现 27 次 `共享出口额度不足`、178 次 `BudgetYieldError` 本地主动放弃（AI Tuner）；
   - 生产预算库快照：本地估算窗口消耗 `1180`、交易所回报 `X-MBX-USED-WEIGHT-1M=797`、`blocked=0`、`facts=375`、`attribution=387`。
4. **最大单一非必要 REST 消耗**：`aggtrade-collector` 以 10 秒周期 REST 轮询 `aggTrades`，每页本地按未知端点兜底计 **40** 权重，约 **240 权重/分钟**，占普通可用预算（600）的 40%。
5. **重复查询明显**：
   - `classic_observation_shadow`（AI Tuner，1 分钟周期）与收益归因/主采样**重复做账户身份核验**（`/api/v3/time` + `/api/v3/account` + `/sapi/v1/account/info` + `/sapi/v1/account/apiRestrictions`）；后两个 SAPI 端点落入未知端点兜底，每次身份核验本地计 **86 权重**；两条链路合计约 **172–187 权重/分钟**。
   - `/fapi/v3/account` 快照被原生风险采样（2 次/分）与 observation shadow（1 次/分）分别读取。
   - `entry_activity` 每分钟按 clientOrderId 逐单回查订单（当前 `attempted=0`，但历史积压时会逐个请求）。
6. **激进版重启根因**：冷启动复核 `verify_cutover_ledger → signed_spot_uid_sha256` 的 `GET /api/v3/account` 被本地预算 `_Capacity` 拒绝；该异常未被捕获，`initialize()` 抛到 `main()` 退出，触发 Docker 重启，23:24 连续重启 6 次。已加入**启动退避重试**修复。
7. `-1021` 不是时钟偏差：04:00/05:00 `allAlgoOrders` 的 `signed_age_ms≈7514/7497ms` 与 `request_elapsed_ms` 基本相等，说明是单次请求本身慢于 `recvWindow=5000ms`；已有重试成功恢复，不修改 `recvWindow`（现有测试约束 `<=5000`）。
8. 历史容缺审批依据补记：用户已明确同意仅接受 REV7/REV8 新增的**五段精确区间**，一月分配审批绑定至 REV8（`pin=fea6f138...`）；本报告仅记录授权，不扩大容缺范围。

## 2. 审计方法

- 静态：扫描各服务/策略代码中的 REST 端点、调用点、预算权重表与调度周期。
- 动态：生产服务器只读查询 `docker logs --since 24h` 关键词计数、`/root/trading_system/data/egress123/egress.db` 滚动窗口快照、`sample-timing.jsonl`、`entry-activity-latest.json`、`account-risk-latest.json`、`systemctl/journalctl`。
- 生产代码与本地仓库 `0445055b` 一致（此前抽查 57 项文件指纹全一致）。

## 3. 各服务 API 请求清单

| 服务/容器 | 主数据路径 | 代表性 REST 端点（本地权重） | 频率 | 近 24h 本地拒绝日志 |
|---|---|---|---|---|
| `trading_system-kline` | **WebSocket** 行情；REST 仅补齐+抽样 | `/fapi/v1/klines`、`aggTrades` 补齐；每 5 分钟抽样校验 | WS 实时；样例 5 min | 无 |
| `trading_system-aggtrade-collector` | **REST 轮询**（可改 WS） | `GET /fapi/v1/aggTrades`（未知兜底 **40**） | **10 秒/页**，约 240 权重/分 | 175 次 `共享出口额度不足` |
| `trading_system-btc_eth` | WS 行情 + REST 账户/保护 | `/fapi/v3/account`(5)、`positionRisk`(5)、`accountConfig`(5)、条件单(保护 lane 放行) | 启动核验 + 周期运行 | 无/少量 |
| `trading_system-btc_eth_aggressive` | 同上 | 同上 | 启动核验（23:24 部署时集中） | **12 次**（6 次重启） |
| `trading_system-new_coin` | 同上 | 同上 | 启动核验 + 周期 | 无 |
| `main-risk-sampler`（原生风险采样） | REST 独立核验 | `/fapi/v3/account`(5)×2、`income`(30)/页×2 窗口、身份核验（5+86） | 每 60 秒 | 3 次 `跨服务配额让路`（06:10） |
| `ai-tuner`（收益归因/证据） | REST 为主，本地库复用 | `signed_spot_uid_sha256`（1+5+**40**+**40**）、`accountConfig`(5)、`positionRisk`(5)、`userTrades`(5)、`order`(未知兜底 **40**)、`allAlgoOrders`(40) | 归因约 11 秒/分；observation/entry 1 分钟 | 27 次额度不足、150 次配额让路、4 次回报未落库、178 次主动放弃 |
| `trading_system-execution-facts` | REST 增量补采 + 本地库 | `income`(30)、`userTrades`(5) | 30 秒/批，预留 500 | 34 次额度不足（多数在冷启动） |
| `ai-tuner-funding-schedule` | REST | `fundingRate` 等（未知兜底 40） | 资金费率时点 | 2 次额度不足（06:00） |
| 影子容器（`mtcps-xau-shadow` / `calibrated-shadow`） | 只读 REST | 与 MTCPS 同构、只写 `research` | 每小时/定时 | 无 |

> 预算库快照（审计时某次只读采样）：`usage_sum_cost=1180`、`reported(X-MBX-USED-WEIGHT-1M)=797`、`lanes: facts=375, attribution=387`、`policy: ceiling=1800, reserve=200, blocked=0`。
> 滚动窗口内可见 `aggtrade-collector` 每 ~10 秒一条 `cost=40` 的行，持续占用普通预算。

## 4. 重复请求与可优化点

### 4.1 确定存在的重复

1. **身份核验重复（最高性价比）**
   - 主采样归因：`signed_spot_uid_sha256(require_classic_read=True)` + `verify_trading_mode`；
   - 原生风险：再次 `verify_trading_mode`；
   - AI Tuner `classic_observation_shadow`：再次 `verify_trading_mode` + `signed_spot_uid_sha256`。
   - 其中 `/sapi/v1/account/info` 与 `/sapi/v1/account/apiRestrictions` 不在权重表，各自被计 **40**，使 1 次 UID 核验本地成本达 **86**。
   - 可复用方向：在同一进程内缓存已核验身份（短期 TTL/失败即失效），或由证据层共享 UID 指纹，只保留周期一致性复核；**不取消风险核验本身**。
2. **账户快照重复**
   - 原生风险采样每分钟读 `/fapi/v3/account` 两次用于前后一致性；
   - `classic_observation_shadow` 每分钟另读一次 `/fapi/v3/account`。
   - 可复用方向：observation shadow 复用同期风险采样证据，或降到低频独立复核。
3. **订单回查重复**
   - `entry_activity` 按 `clientOrderId` 逐单查询，`order` 落入未知兜底 40；当前 `attempted=0`（候选 49 条，2ms 完成），历史积压时才触发。建议引入限流/批量与本地缓存。
4. **历史成交采集高权重轮询**
   - `aggtrade-collector` 10 秒 REST 轮询是当前最大普通预算消耗；Binance 提供 `aggTrade` WebSocket 推送，适合改为 WS 增量 + REST 启动/断流补齐。
   - 未改造前可将 `incremental_interval_seconds` 从 10 调整为 60，预计释放约 **200 权重/分钟**（仍需确认下游对 60 秒延迟的接受度；网格当前锁定不交易）。

### 4.2 权重表兜底过严

`shared/egress_budget.py::weight` 对未识别端点默认 **40**，以下实际高频 GET 均落入兜底：`order`、`algoOrder`、`aggTrades`、`fundingRate`、`openInterest`、`leverage`、`info`、`apiRestrictions`、`allAlgoOrders`（未限定 scope 时）。这会把真实交易所权重放大数倍至数十倍，造成“币安还有额度、本地先拒绝”。

建议（不改变 1800 上限）：逐一对照 Binance 官方文档补充**明确且保守**的权重映射，并加入表驱动测试；对不确定端点保持 40 兜底。

### 4.3 预算预留评估

- 当前：`ceiling=1800`，`NATIVE_RESERVE=200`，`ATTRIBUTION_RESERVE=500`，`FACTS_RESERVE=500`。
- 当专项尚未使用时，普通任务可用空间公式为 `1800 - 200 - (500 - attribution已用) - (500 - facts已用)`，最低可降到 **600**。
- 实测归因+facts 通常已消耗 300–400 权重，剩余普通空间约 180–300；再叠加 `aggtrade` 240/分与 identity 重复 170/分，必然出现周期性本地拒绝。
- 结论：**预留本身有保护意义，暂不建议直接取消或降低**；先做“减少重复 + 明确权重 + 启动退避”，再观察普通预算余量。若仍需调整，应基于连续观测数据再评估（例如 facts 预留按实际单批峰值而非固定 500）。

### 4.4 错峰调度评估

- AI Tuner 的 `entry_activity` 与 `classic_observation_shadow` 已相差约 5 秒，但两者都在同一个 60 秒窗口内，仍会与主采样/归因/facts 叠加。
- 全量部署时三个策略容器在同一秒开始 `verify_trading_mode` + `verify_cutover_ledger`，与 kline/aggtrade 启动请求叠加，形成冷启动风暴。
- 本轮修复：启动核验遇到 `Deferred` 时不退出，采用 **1–2 秒初始随机抖动 + 指数退避（上限 15 秒）**，自动错峰并最终通过；不发送额外交易请求、不修改预算上限。

## 5. 本轮代码修复

1. `shared/binance_account_mode.py`
   - 新增 `retry_on_egress_deferred(operation, *args, **kwargs)`：仅捕获 `shared.egress_budget.Deferred`（含 `_Capacity`），指数退避 + 随机抖动重试；其他异常原样抛出。
2. 启动链路接入（仅增加等待，不改变业务/风控规则）：
   - `strategies/btc_eth/main.py`：`verify_trading_mode`、`verify_cutover_ledger`、`_ensure_position_protection`；
   - `strategies/btc_eth_aggressive/main.py`：同上（直接修复 23:24 六连重启）；
   - `strategies/new_coin/main.py`：`verify_trading_mode`、`verify_cutover_ledger`。
3. `shared/egress_budget.py`
   - `_serialized_admit` 在“其他协程正落库回报”时，在本次准入排队预算内等待 `_PENDING` future 完成并复核；不再把极小竞态直接判为 `共享回报未落库`；真实冷却/超时仍按原语义拒绝。
4. `deployment/host-inspection/server_check.sh`
   - 飞书发送失败返回 `2`（程序/送达失败）；
   - 巡检完成且有业务告警时返回 `0`，在日志与飞书报告中保留全部告警，实现“systemd failed = 程序失败，业务告警不伪装成程序崩溃”。
5. 测试：`tests/test_strategies/test_startup_budget_retry.py`
   - 覆盖启动退避重试成功、真实异常透传、`_PENDING` 落库等待、真实冷却仍拒绝。

## 6. 诊断记录（不改动项）

- **`-1021`**：2026-12-30 04:00:04 / 05:00:06 UTC `ai-tuner` 请求 `/fapi/v1/allAlgoOrders` 返回 `-1021`；诊断字段 `signed_age_ms=7514/7497`、`request_elapsed_ms=7514/7497`、`recv_window_ms=5000`，重试第 1 次成功。说明非本机时钟漂移，而是单次请求耗时超过 `recvWindow`；保持 `recvWindow<=5000`（测试约束），依靠现有重试恢复并继续观察频率。
- **10:06 / 10:16 AI Tuner 内存峰值**：审计时点（09:05）尚未到点，保留为待观察项。
- **主采样连续 24 小时**：以 12-29 22:51:52 为起点，最早到 12-30 22:51:52 完成，期间不得出现新的 >300 秒间隔；审计时点为 `VERIFIED_WITH_ACCEPTED_HISTORY reasons=[]`。
- **巡检剩余业务告警**（不掩盖）：激进版 XRPUSDT 门禁 KeyError、aggtrade ClientOSError、execution-facts 个别 UserTrades 预算/SPECIAL_FUNDING_FEE、postgres 历史窗口报错、旧退役登记缺接替实例、sampler json-file、14 天日志窗口至 01-12 等；这些仍需按业务/技术债单独处理，本轮未删除日志、未改登记表、未改交易逻辑。

## 7. 历史容缺审批记录（用户已同意）

2026-12-30 用户明确同意：仅接受 REV7、REV8 新增的以下**五段精确区间**历史缺证风险，并授权将一月资金分配审批绑定更新至 REV8；**不扩大其他容缺范围**：

| 区间 | 时长 | 期间成交/收入流水 |
|---|---:|---|
| 2026-12-28 08:40:55 起 | 1120.333 秒 | 0 / 0 |
| 2026-12-29 10:32:35 起 | 592.784 秒 | 0 / 0 |
| 2026-12-29 17:18:56 起 | 1111.525 秒 | 0 / 0 |
| 2026-12-29 20:55:25 起 | 310.398 秒 | 0 / 0 |
| 2026-12-29 22:34:54 起 | 1017.502 秒 | 0 / 0 |

- 数据库版本：REV6 162 → REV7 166（+4）→ REV8 167（+1）。
- 一月结算绑定：`JANUARY_SETTLEMENT_PIN=fea6f138f2d5be5d0759d1412c4b6a868d780ba97d6732b76b3e8b5b5542420a`（与 REV8 一致）。
- 仍未执行真实一月结算；模拟通过 `SIMULATION_OK`、`risk_allowed=true`。

## 8. 验证与后续

- 本轮验证：`pytest tests/test_strategies/test_startup_budget_retry.py tests/test_egress_budget.py` → 18 passed；`tests/test_shared/test_egress_four.py` → 52 passed；`tests/test_scripts/test_host_inspection_activation.py` 通过；`bash -n server_check.sh` 通过。
- 后续建议顺序：
  1. 部署本修复并确认未来全量部署时三个策略不再因预算让路退出重启；
  2. 将 `aggtrade-collector` 改为 WebSocket 增量（或先调整轮询间隔并评估下游延迟）；
  3. 为 `order`/`aggTrades`/`apiRestrictions`/`info` 等补充官方权重映射；
  4. 减少身份核验与账户快照重复（缓存/证据复用）；
  5. 继续观察 10:06/10:16 内存峰值与主采样 24 小时窗口，处理巡检剩余真实业务告警。

## 9. 独立复审后的整改（2026-12-30 09:40）

独立审查（针对 `6c0802dd`）指出以下问题，本轮已修复：

1. **等待落库期间取消仍扣费（P1-1）**：`shared/egress_budget.py::_serialized_admit` 在等待 `_PENDING` 回报落库完成后、扣费前，再次检查 `cancelled` 与 `deadline`；已新增并发反例测试。
2. **启动预算重试无总时限（P1-2）**：`shared/binance_account_mode.py::retry_on_egress_deferred`
   - 区分可恢复容量/排队错误与永久存储/配置错误，永久错误立即失败；
   - 增加总等待上限（默认 180s，可用 `STARTUP_EGRESS_MAX_WAIT_SECONDS` 配置）；
   - 超时发送独立飞书告警“策略启动未就绪”并抛出 `TimeoutError`，不再无限等待；
   - `_ensure_position_protection` 每次执行前重新加载交易所/数据库已有 OPEN 条件单，重试不会跳过已存在保护单；`_load_existing_open_orders` 在补单前执行，部分补单后再次进入会识别已有记录。
3. **权重按完整端点分类（P1）**：`shared/egress_budget.py::weight` 改为优先按完整路径查表：
   - `/fapi/v1/aggTrades` = 20（官方权重，替代原先兜底 40，aggtrade 本地估算约 120/分钟）；
   - `/api/v3/account` = 20，`/fapi/v3/account` = 5；
   - `/sapi/v1/account/info` = 1，`/sapi/v1/account/apiRestrictions` = 1；
   - `/fapi/v1/klines` 按 limit 分档；`openOrders/openAlgoOrders/allAlgoOrders` 按是否带 symbol 区分；
   - 未知端点仍保留 40 保守兜底。已更新 `binance_api`、kline 客户端、aggtrade 客户端调用点并补充测试。
   - 同时修正审计口径：`1180`（本地滚动窗口）与 `797`（交易所分钟回报）不能直接相减认定为重复扣费；需对齐同一时间范围和权重类别。
4. **飞书回执解析与固定临时文件（P1-3/P1-4）**：
   - 新增 `deployment/host-inspection/send_feishu_report.py`：stdin 读取报告，Webhook 从受保护 `server_check.conf` 读取，不写固定 `/tmp` 文件；
   - 回执使用严格 JSON 解析：`code`/`StatusCode` 任一非 0、类型异常或相互冲突均判失败，兼容带空格 JSON；已补参数化测试；
   - 部署脚本通过 scp 与 `activate.py` 安装该辅助文件。
5. **生产旧策略源码挂载（P1）**：
   - `ai-tuner` 不再挂载整棵 `./strategies:/app/strategies:rw`，改为仅挂载 5 个策略的 `tuning_overrides` 目录；
   - `main-risk-sampler` 移除 `./strategies:/app/strategies:ro`（采样器运行期不读取该目录）；
   - 策略配置与回放核心使用镜像内烘焙版本，避免宿主 9 月旧 `main.py` 覆盖新容器代码。

仍保留的后续项：aggtrade 改 WebSocket 增量、UID/账户查询跨服务复用、重复测试文件路径清理、磁盘 80% 增长排查、10:06/10:16 AI Tuner 内存峰值与主采样 24 小时观察。

## 10. 部署补充核验（2026-12-30 10:05）

- 09:47 部署（`f0aab7bd`）容器已更新并运行复查修复，但宿主机巡检激活因发布白名单缺少 `send_feishu_report.py` 失败；已补入 `scripts/release_inputs.py`。
- 09:58 部署在最早容量检查被拦截：生产根分区剩余 5.4 GiB，低于 full 部署 10 GiB 门槛（磁盘使用率升至 92%）。
- 已清理悬空镜像回收 12.11 GiB，根分区恢复约 17 GiB 可用（73%）；并从本次发布输入完成宿主机巡检激活：
  - `/root/inspection/server_check.sh`（新版本，无固定 `/tmp` 文件）
  - `/root/inspection/send_feishu_report.py`（严格 JSON 回执解析）
- 生产运行版本 `DEPLOY_ID=00014701`（含权重完整路径分类、取消后不扣费、启动等待上限与告警、旧源码挂载修复）。
