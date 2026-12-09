---
id: Binance_quantitative_trading-20261209-income-attribution-timer-binding-release-gate
类型: decision
项目: Binance_quantitative_trading
标题: 收益归属定时器的镜像绑定与切换期审计交由专用 income-attribution 发布，日常 full 不再重放
日期: 2026-12-09
标签: [部署, CI, income-attribution, 账户切换, systemd, 镜像摘要, 审计, fail-closed]
任务标识: deploy-income-attribution-pinned-release-blocker_2026-12-09
状态: 已采纳并上线验证（Run 48215938455 全绿）
审查: 已审查
---

# 收益归属定时器的镜像绑定与切换期审计交由专用 income-attribution 发布，日常 full 不再重放

## 背景

宿主 `income-attribution.timer` 每小时运行 `scripts/run_income_attribution.sh` 核对交易所收入归属。它必须固定使用**已审计的 HRS 镜像摘要**，而不是随 `trading-hrs:latest` 漂移。

原实现把绑定与切换期审计绑定在 `DEPLOY_MODE=full` 的完整发布里：`scripts/remote_deploy_runtime.sh` 在部署前调用 `cutover_income_timer.py pause`，部署后调用 `resume`。`resume` 会：

1. 校验宿主单元/包装脚本哈希与 systemd 路径；
2. 要求运行中 `trading_system-hrs` 的 `HRS_IMAGE_REVISION` 等于本次部署 SHA，且镜像只有一个 GHCR RepoDigest；
3. 以该摘要为 `ATTRIBUTION_IMAGE` 预演当月归属，核对账户 ID、经典模式、切点与窗口；
4. 写入 systemd override、`daemon-reload` 并恢复定时器原启用状态。

服务器 `.env` 长期保留 `BINANCE_CLASSIC_CUTOVER_MS` 后，**每次日常 full 部署都会重放这套切换期流程**。一旦 HRS 未按本次 SHA 重建（增量构建跳过）或切换证据不完整，`resume` fail-closed，deploy job 恒红（详见[问题条目](../issues/Binance_quantitative_trading-20261209-income-attribution-pinned-release-blocker.md)）。

## 备选方案

| 方案 | 做法 | 取舍 |
|------|------|------|
| A | 保留 full 内 pause/resume，缺失前置时改为跳过并告警 | 需在审计脚本里放宽 fail-closed，边界模糊，易掩盖真实证据缺口。**否决**。 |
| B | 用「首次经典完整发布」标记门控 pause/resume | 首次 resume 失败时标记不会写入，后续每次仍会重放 → 无法解除恒红。**否决**。 |
| C | 新增独立手动发布模式承载 pause/resume | 语义最清晰，但需同时改 deploy.yml、模式选择、渲染、远程脚本与测试。**未选**。 |
| D | 从日常 full 移除 pause/resume，绑定与审计交由专用 income-attribution 发布 | 改动最小；日常部署不再触碰定时器；专用发布已按镜像 digest 渲染并做健康检查。**选中**。 |

方案 D 的前提是核实专用发布路径：`mode=income-attribution` 在远程脚本中提前退出，执行 `scoped_income_attribution_release.py`，该脚本按 `image-digests.json` 的 `hrs` 摘要渲染 `income-attribution.service` 的 `ATTRIBUTION_IMAGE`，替换单元后启动服务与定时器，并核对看板派生账本与容器隔离。它与旧 `cutover_income_timer.py` 的单元哈希校验**互斥**（旧脚本只接受已审计的固定单元，且会写入会令专用发布拒绝的 override 目录），因此不能简单并入同一路径。

## 决策

1. **日常 full 不重放**：`scripts/remote_deploy_runtime.sh` 删除 full 模式的 `cutover_income_timer.py pause/resume`；保留 `check_staged_classic_writers`、`cutover-host-watchers.pyz --check/--apply` 与首次经典发布标记 `CLASSIC_ROLLOUT_DONE`（标记改为完整发布成功收尾时写入）。
2. **绑定与审计归属明确**：定时器的镜像绑定由专用 `income-attribution` 发布承担——按**不可变镜像 digest**渲染服务单元并做健康检查；真实切换窗口的 `pause`/`resume` 影子核对按[经典切换手册](../../deployment/binance-classic-cutover.md)手工执行。
3. **CI 不再分发旧脚本**：`deploy.yml` 的同步步骤不再向宿主暂存 `scripts/cutover_income_timer.py`；迁移 SQL、权限契约与宿主巡检制品照旧同步。
4. **回归守护**：`tests/test_scripts/test_funding_deploy_runtime.py` 断言远程脚本与 workflow 不再引用该定时器脚本。

## 理由

- **恢复「Run 全绿＝上线成功」**：日常 full 不再依赖切换期证据，deploy job 可稳定判定成功。
- **不削弱强校验**：专用发布仍以镜像 digest 渲染、健康检查与容器隔离校验完成绑定；切换期影子审计保留为显式操作，而不是被日常部署稀释。
- **职责分离**：日常代码发布与账户切换发布是两类变更，前者不应触发后者的 fail-closed 审计。
- **最小改动**：仅动 CI 门控与文档，不触碰网格锁仓、交易策略与审计脚本本体。

## 后果

- 收益：deploy job 恒红解除；Run 48215938455 的 detect、12 个构建 job 与部署 job 全绿，远程脚本以 `模式: full` 正常收尾。
- 代价：日常 full 不再自动 pause 定时器，也不再自动完成当月影子核对；需要切换期审计时必须走专用发布或按手册手工执行。
- 约束：后续若新增「日常部署顺便 pin 定时器」需求，应回到本决策重新评估，而不是在 full 路径恢复 pause/resume。

## 适用范围与修订

- 适用文件：`scripts/remote_deploy_runtime.sh`、`.github/workflows/deploy.yml`、`scripts/scoped_income_attribution_release.py`、`scripts/cutover_income_timer.py`（保留供手工使用）。
- 修订/替代：无替代条目。若未来引入独立的 `classic-cutover-pin` 手动模式，可将 pause/resume 迁入该模式，本条相应修订。

## 关联与证据

- 问题条目：[income-attribution 固定发布阻塞 deploy](../issues/Binance_quantitative_trading-20261209-income-attribution-pinned-release-blocker.md)。
- 手册：[Binance 经典账户切换](../../deployment/binance-classic-cutover.md)。
- 代码：[remote_deploy_runtime.sh](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/remote_deploy_runtime.sh#L48-L66)、[remote_deploy_runtime.sh 收尾](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/remote_deploy_runtime.sh#L979-L986)、[scoped_income_attribution_release.py](file:///Users/yl/vscode/Binance_quantitative_trading/scripts/scoped_income_attribution_release.py#L44-L69)。
- 测试：`tests/test_scripts/test_funding_deploy_runtime.py`（`test_full_deploy_no_longer_pins_income_attribution_timer`、`test_workflow_no_longer_stages_legacy_cutover_timer`）。
- 上线验证：提交 `d9314842`，Run `48215938455` 全绿。
