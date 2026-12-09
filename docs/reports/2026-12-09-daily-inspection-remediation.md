# 2026-12-09 每日巡检异常修复

状态：代码修复与本地验证完成；本文档任务只做只读核对与文档记录，不改代码、不提交、不部署。工作区仍保留本次修复的未提交改动。

## 背景

2026-12-09 每日巡检暴露四类软件层异常：

1. HRS 四模式账本读取失败，报 `CalledProcessError`。
2. HRS 验收报告生成失败，报 `ReportEvidenceLimitExceeded`。
3. 生产容器日志巡检误报「缺少容器: income-attribution」。
4. XAU 发布回执缺失，导致已完成的 CI 同名重建被识别为身份变化。

本轮只修复巡检、报告与发布证据链的软件缺陷，不改变交易策略、资金分配、风险门禁或历史事实。另有四项属于客观历史缺口或需等待自然窗口/下一次发布核验，不能通过代码修复，见文末。

## 逐项根因证据与修复

### 1. HRS 四模式账本读取失败（CalledProcessError）

**根因**：修复前 `ai_tuner/ops/hrs_observation.py` 把验收容器的身份硬编码为固定值：

- 修复前版本 `ai_tuner/ops/hrs_observation.py:98-99`：
  - `REPORT_RUNTIME_ID = '8c22e262...'`
  - `REPORT_RUNTIME_STARTED_AT = '2026-12-07T10:07:53.309808876Z'`
- 修复前版本 `ai_tuner/ops/hrs_observation.py:147-148`：`verify_report_runtime` 要求
  `row['Id'] == REPORT_RUNTIME_ID` 且 `state['StartedAt'] == REPORT_RUNTIME_STARTED_AT`。

部署重建容器后，容器 ID 与启动时间必然变化，学习/验收流程读取四模式账本时在校验阶段抛错，表现为 `CalledProcessError`（或包装后的运行时漂移错误）。

**修复内容**：

- [hrs_observation.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/ops/hrs_observation.py#L142-L165) 改为「验收容器镜像 == 在役 `trading_system-hrs` 容器镜像」：
  - 先 inspect 在役 `trading_system-hrs`，取 `Image` 作为本次发布基准（L241-L245）；
  - 再校验验收容器运行在同一镜像上，保留只读根、非特权、无额外 capability/security option、单网络、单 bind 挂载、环境变量白名单、`RestartCount == 0` 等安全校验（L151-L163）；
  - 报告执行前后各复核一次验收容器（L289-L293），并再次确认在役 hrs 容器镜像未变（L297-L299），避免跨发布混用证据。
- 保留 sealed packet 四个文件哈希（L101-L106、L257-L264）、验收容器内 Python 解释器哈希（L266-L269）、非特权 `--user 65532:65532` exec（L284-L286）。
- 环境变量白名单保留 `HRS_ACCEPTANCE_MAX_SOURCE_PAYLOAD_BYTES`（L108-L110），避免修复过滤器时误删报告配置。

### 2. HRS 验收报告 ReportEvidenceLimitExceeded

**根因**：

- [acceptance_report.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/acceptance_report.py#L46-L50) 代码默认单条来源载荷上限为 `4 * 1024 * 1024`（4 MiB），配置硬上限为 `8 * 1024 * 1024`（8 MiB）。
- 超限路径在 [acceptance_report.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/acceptance_report.py#L1092-L1107) 抛 `ReportEvidenceLimitExceeded('report_source_payload_budget_exceeded')`；异常类型定义在 L58-L59。
- 修复前 [docker-compose.yml](file:///Users/yl/vscode/Binance_quantitative_trading/docker-compose.yml#L117-L127) 的 `hrs-acceptance-reporter` 未设置该环境变量，实际按 4 MiB 执行。
- 本轮 `scan_start` 单条 payload 已达约 5.13 MB（其中 `financial_context` 约 4.68 MB、`equity_source_archives` 约 3.46 MB），超过 4 MiB，报告生成失败。

**修复内容**：

- [docker-compose.yml](file:///Users/yl/vscode/Binance_quantitative_trading/docker-compose.yml#L127) 为 `hrs-acceptance-reporter` 增加：
  `HRS_ACCEPTANCE_MAX_SOURCE_PAYLOAD_BYTES=${HRS_ACCEPTANCE_MAX_SOURCE_PAYLOAD_BYTES:-8388608}`。
- 默认值 8 MiB 只作用于该验收容器；[acceptance_report.py](file:///Users/yl/vscode/Binance_quantitative_trading/strategies/hrs/acceptance_report.py#L1050-L1056) 的代码默认仍是 4 MiB，且无论环境变量如何配置，硬上限仍是 8 MiB；非法值抛 `ValueError('report_source_budget_configuration_invalid')`。

### 3. 日志巡检误报「缺少容器: income-attribution」

**根因**：

- 修复前 `ai_tuner/ops/log_retention_check.py` 用全量 profiles 的服务清单作为 `configured`（HEAD 版本 L124-L137），并以 `configured - actual` 判定缺失（HEAD 版本 L242-L246）。
- [docker-compose.yml](file:///Users/yl/vscode/Binance_quantitative_trading/docker-compose.yml#L73-L76) 中 `income-attribution` 只属于 `attribution` profile，默认不启动，于是被误判为「缺少容器」。

**修复内容**：

- [log_retention_check.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/ops/log_retention_check.py#L123-L142) 区分：
  - `required`：默认（无 profile）服务清单，必须存在；
  - `optional`：仅属 profile 的服务，未启用不计缺失。
- [log_retention_check.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/ops/log_retention_check.py#L257-L263) 的 `missing` 只对 `required` 判定。
- [log_retention_check.py](file:///Users/yl/vscode/Binance_quantitative_trading/ai_tuner/ops/log_retention_check.py#L317-L337) 的渲染增加「未启用的可选 profile 服务」行；optional 服务实际存在时仍照常检查健康、日志驱动和可查窗口（L264-L289）。
- `income-attribution` 停用原因：它只在 `attribution` profile 下启用；当前固定发布步骤 `run_income_attribution.sh --current-month` 连续失败（`reconciliation failed: 经典实盘交易缺少账户身份、切点或数据库`），因此默认不启动。本轮只消除巡检误报，不改变该服务未启用的现状。

### 4. XAU 发布回执缺失导致误判身份变化

**根因**：

- 修复前 `scripts/capture_xau_runtime.py::deployment_proof` 只接受旧人工释放分支：旧容器必须 `exited + RestartPolicy=no`，若已移除还要求 `.ops/container_retirements.json` 精确登记。
- CI 的 `docker compose up -d` 同名重建会自然移除旧容器，且没有 `activation.json`，原逻辑返回 `None`，XAU 证据采集把正常重建误判为未知身份变化。

**修复内容**：

- 新增 [capture_deploy_receipt.py](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/capture_deploy_receipt.py#L42-L65)：`before` 模式在 `compose up` 前采集 XAU 影子容器快照（`id/image/started_at/git_sha`，容器不存在写 `null`）。
- 新增 [capture_deploy_receipt.py](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/capture_deploy_receipt.py#L68-L151)：`after` 模式在健康检查通过后校验容器已重建、`/app/VERSION` 的 `GIT_SHA` 与本次 SHA 一致，并写 `activation.json`，字段含 `old_image`、`old_started_at`、`deployed_by='ci'`、`deploy_id`（L131-L142）。
- [capture_xau_runtime.py](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/capture_xau_runtime.py#L46-L79) 增加 CI 同名重建分支：
  - `before` 快照必须存在且非 symlink；
  - 快照 `id/image/started_at` 必须与 `activation.json` 的 `old_*` 完全一致；
  - 旧容器若仍存在必须 `exited + no-restart`；不存在时仅接受 Docker 的 `no such object`（L64-L68），其他错误不放行；
  - `before` 快照必须含有效 40 位 hex `git_sha`（L71-L75），静默回退会弱化身份链，因此直接拒绝。
- [remote_deploy_runtime.sh](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/remote_deploy_runtime.sh#L856-L860) 在 full 模式 compose up 前调用 `before`；[remote_deploy_runtime.sh](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/remote_deploy_runtime.sh#L914-L918) 在健康检查通过后调用 `after`。两者失败均只降级告警，不阻断部署。
- [deploy.yml](file:///Users/yl/vscode/Binance_quantitative_trading/.github/workflows/deploy.yml#L559-L560) 增加 `capture_deploy_receipt.py` 与 `capture_xau_runtime.py` 的 scp 同步。
- [deploy.yml](file:///Users/yl/vscode/Binance_quantitative_trading/.github/workflows/deploy.yml#L562-L591) 新增「同步宿主巡检脚本」step：同步 `ai_tuner/ops/hrs_observation.py` 与 `ai_tuner/ops/log_retention_check.py`，先备份 `*.bak-<sha>`，再 scp 并做 sha256 读回校验；该 step 排除 11 个受限模式（L563）。

## 验证结果

- 相关测试集 **57 passed**（实现方报告）。
- 涉及测试文件：
  - `tests/test_ai_tuner_mvp/test_hrs_mode_report_existing_observer.py`
  - `tests/test_ai_tuner_mvp/test_log_retention_check.py`
  - `tests/test_ai_tuner_mvp/test_xau_approved_transition.py`
  - `tests/test_scripts/test_capture_deploy_receipt.py`
- 新增/覆盖的关键断言包括：验收容器镜像不一致被拒绝、报告执行前后镜像变化被拒绝、在役 hrs 未运行/缺少 DATABASE_URL 被拒绝；optional 服务未启用不报 missing、已启用仍检查健康；CI 回执在 before 快照匹配且旧容器已移除时通过、旧容器仍运行时拒绝、快照缺失/symlink/字段不一致时拒绝。
- 语法检查：`bash -n scripts/remote_deploy_runtime.sh`、`.github/workflows/deploy.yml` YAML 解析、相关 Python 文件 `py_compile` 均通过。
- 本轮文档任务未执行 push、未部署、未改代码。

## 未修复项与原因

1. **25 个服务的 14 天日志窗口自然到 12-20/21**：这是 journald 实际留存时间不足，只能随自然时间推进达到 14 天，不能通过代码修复或回填历史 journal。
2. **2026-12-01 容差内缺首扫描**：属于历史缺口。事后行情回放不能当作当时实证，保持缺口记录。
3. **HRS 权益门禁因 inception 回撤锁暂停**：6% inception drawdown 锁仍阻止新增风险，不因本轮报告修复解锁。
4. **XAU 12-08 身份变化与重复小时 6→9**：需等下一次带 CI 回执的发布后核验，不能在本轮用推测补齐。
5. **本轮 12-08 发布（`3df920e`）不补录回执**：该次发布发生在回执机制上线前，按「待证」保留，不伪造 `activation.json`。
6. **`income-attribution` 固定发布步骤失败**：属于既有账户身份/切点/数据库缺口，需单独立项排查；本轮只修复巡检误报。
7. **工作区其他任务的未提交改动**：本轮文档任务未改写、未删除，只在相关文件末尾追加或新建独立报告。

## 上线注意事项

1. **宿主两个 ops 文件必须随 full 部署同步**：`ai_tuner/ops/hrs_observation.py` 与 `ai_tuner/ops/log_retention_check.py` 由 `deploy.yml` 的「同步宿主巡检脚本」step 以 scp + sha256 读回校验同步。仅重建容器不会更新宿主文件；full 部署会同步，受限模式不会。
2. **受限模式不覆盖宿主 ops 文件**：该 step 明确排除 `xau-review`、`ledger-risk-remediation`、`strategy-risk-successor`、`strategy-risk-followup`、`strategy-stop-followup`、`income-attribution`、`ai-tuner-trial`、`grid-pm-oneway`、`seven-code-gaps`、`dashboard-performance`、`grid-subaccount-dashboard` 共 11 个模式；这些模式发布后如需新巡检逻辑，必须按宿主同步 runbook 单独处理或等下一次 full 部署。
3. **HRS 验收载荷配置需要重建容器**：`HRS_ACCEPTANCE_MAX_SOURCE_PAYLOAD_BYTES` 通过 compose environment 注入，修改后需 recreate `hrs-acceptance-reporter` 才生效。未设置时仍按代码默认 4 MiB；设为非法值或超过 8 MiB 会报配置错误；运行期超限仍会报 `ReportEvidenceLimitExceeded`。
4. **XAU 回执只在 full 模式生成**：`capture_deploy_receipt.py` 的 before/after 仅在 `DEPLOY_MODE=full` 执行；before/after 失败只告警不阻断部署，因此不能把「部署成功」等同于「回执已生成」，仍需查看 `activation.json` 与 XAU 证据。
5. **12-08 发布不补录**：不要为 `3df920e` 手工写 `activation.json` 或 before 快照；按待证保留，下一次 full 发布再形成完整回执链。
6. **部署验证口径不变**：仍以容器健康、镜像 ID、`/app/VERSION`、关键文件哈希、真实业务证据为准；本轮文档不声称已部署或观察期已开始。
