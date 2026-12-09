---
id: Binance_quantitative_trading-20261209-income-attribution-pinned-release-blocker
类型: issue
项目: Binance_quantitative_trading
标题: 部署固定发布步骤 income-attribution 失败导致 deploy job 恒红
日期: 2026-12-09
标签: [部署, CI, income-attribution, 账户切换, 审计]
任务标识: deploy-income-attribution-pinned-release-blocker_2026-12-09
状态: 已修复并上线验证（2026-12-09，Run 48215938455 全绿；full 路径移除 pause/resume）
审查: 已审查
---

# 部署固定发布步骤 income-attribution 失败导致 deploy job 恒红

## 现象

GitHub Actions 部署流程的 `🚀 SSH 服务器部署`（deploy job）在固定发布步骤 `income-attribution` 处以 exit 1 结束，导致 deploy job 长时间恒红。失败发生在「▶️ 执行远程部署脚本」步骤，容器在此之前已完成 recreate 并通过健康检查，代码实际已落地，但部署脚本未写入 `DEPLOY_SUCCESS` 审计行。

## 关键日志证据

- 失败 step：`▶️ 执行远程部署脚本`。
- 失败命令：
  `/bin/sh /root/trading_system/.releases/income-attribution/013582c0c86a2d1827bfef1d5fe68e294b98c403/scripts/run_income_attribution.sh --current-month`
- 调用链：由 `cutover_income_timer.py` 的 `resume(folder, args.sha)`（第 135 行）经 `subprocess.run([...], check=True)`（第 94 行）发起调用。
- 报错：`reconciliation failed: 经典实盘交易缺少账户身份、切点或数据库`。
- 失败前日志：`{"scope": "all", "changes": [], "applied": false}`；随后为数据库管理器初始化；币安客户端 `base_url=https://fapi.binance.com testnet=False use_unified_account=False`；结束于 `数据库连接池已关闭`。
- 同一步骤的第二种入口失败（Run `48208026843` / `47c98791`）：`ValueError: 运行中 HRS 的实际构建版本或镜像摘要未核对`，抛出于 `cutover_income_timer.py:90`。服务器实测运行中 `trading_system-hrs` 的 `HRS_IMAGE_REVISION=aab546ecf4a052f5c9aa47889ac24ead45ed2781`，镜像 `GIT_SHA=aab546ec`、`DEPLOY_ID=00012F01`，与本次部署 SHA `47c98791` 不一致。

## 复现范围

同一 deploy job、同一位置、同一报错，已在以下 Run 复现：

| Run | 提交 | 时间（UTC） |
|-----|------|-------------|
| `48038466867` | `3df920e4` | 2026-12-08 10:28:59Z |
| `48199684771` | `423dc4ba` | 2026-12-09 01:10:20Z |
| `48203132489` | `355abb24` | — |
| `48206343480` | `f8abe7ad` | — |
| `48208026843` | `47c98791` | 2026-12-09 02:00:20Z（报错不同：HRS 构建版本/镜像摘要未核对） |

（`48206503352`/`aab546ec` 的 deploy 另有独立失败点：新增步骤「同步宿主巡检脚本」的 heredoc 未闭合致 exit 2，已在远程部署脚本之前中断，该提交改动未部署；其后由 `47c98791` 修复该 CI 语法错误，两者性质不同，不并入本条目根因。）

## 影响

- 容器在报错前已 recreate 并通过健康检查，代码实际已落地，**功能不因此回退**。
- 但部署脚本以 exit 1 结束，`DEPLOY_SUCCESS` 审计行不写入，Run 永远红。
- 直接后果：失去「Run 全绿＝上线成功」的判定能力，且该恒红掩盖其它真实失败（例如上述 `aab546ec` 的 heredoc 失败曾一度被同色掩盖）。

## 待验证假设与建议

以下为**待验证假设**，不代表已确认根因：

- 核对账户切换 cutover 标记、账户身份、数据库在宿主 `.deploy_tmp/account-mode-*` 与运行环境中是否就绪。
- 评估 `resume` 在缺失前置（账户身份/切点/数据库）时是否应跳过并显式告警，而非 `check=True` fail-closed。
- 确认该固定发布步骤是否每次 full 模式都应执行，抑或可按账户状态条件化跳过。
- **新证据（`47c98791`）**：`resume` 第 88–90 行要求运行中 HRS 容器的 `HRS_IMAGE_REVISION` 必须等于本次部署完整 SHA，且镜像只有唯一 GHCR RepoDigest；当前 HRS 仍为 `aab546ec`，增量/并发构建未把 HRS 重建到本次 SHA → 校验失败。需确认该校验应绑定「本次部署 SHA」还是「HRS 实际镜像 SHA」。

## 修复（2026-12-09，已上线验证）

采用「从完整发布移除、交由专用发布承担」的门控方案：

- `scripts/remote_deploy_runtime.sh`：删除 `full` 模式在部署前后的 `cutover_income_timer.py pause/resume` 调用；`cutover-host-watchers.pyz --check/--apply`、`check_staged_classic_writers` 与首次经典发布标记 `CLASSIC_ROLLOUT_DONE` 保持不变（标记改为在完整发布成功收尾时写入）。
- `.github/workflows/deploy.yml`：同步步骤不再向宿主暂存 `scripts/cutover_income_timer.py`（迁移、权限契约与宿主巡检制品照旧）。
- 收益归属定时器的镜像绑定与审计由专用 `income-attribution` 发布（`scoped_income_attribution_release.py`：镜像 digest 渲染 + 健康检查）承担，不削弱专用发布的强校验。
- 新增静态守护测试：`tests/test_scripts/test_funding_deploy_runtime.py` 断言远程脚本与 workflow 不再引用该定时器脚本。

上线验证：push `d9314842` 触发 Run `48215938455`，`detect`、12 个构建 job 与 `🚀 SSH 服务器部署` 全绿；远程脚本输出 `模式: full` 并以 `🎉 CI/CD 部署完成！` 收尾，不再出现 `cutover_income_timer.py resume` 失败。

## 状态说明

原为未解决遗留项，已观察到同一固定发布步骤的两种入口失败——账户身份/切点/数据库前置缺失，以及运行中 HRS 构建版本/镜像摘要与部署 SHA 不一致。2026-12-09 完成上述门控修复并经 Run `48215938455` 验证 deploy job 恢复全绿。

## 来源

[当日变更](../changelog/2026-12-09.md)、[execution-facts 误报修复报告](../../reports/2026-12-09-execution-facts-log-false-positive.md)、[execution-facts 误报修复交接](../../handoffs/2026-12-09-execution-facts-heartbeat-false-positive.md)。
