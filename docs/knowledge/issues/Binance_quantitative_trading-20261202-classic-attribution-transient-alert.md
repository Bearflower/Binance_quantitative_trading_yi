# 经典账户归因短暂阻断与缺失恢复通知

日期：2026-12-02（北京时间）。

## 证据与根因

`trading.classic_account_risk_point` 不可变记录：16:01:13 正常、16:02:09 `BLOCKED_DATA / post_cutoff_fill / XRPUSDT`、16:03:13 恢复 `VERIFIED_WITH_ACCEPTED_HISTORY`。12:33:07 的 ARIAUSDT 也曾出现同类阻断。最大采样回撤约 0.942%，低于 5% 预算。

`verified_position_at_cutoff` 在原始事实共同采集截止与当前持仓快照之间读到新成交，不能直接用之后的持仓证明之前的归属，因此本轮应保持阻断，等下一轮采集追平再验。切换经典账户后实际归因入口是 `EvidenceJobs.sample_risk`，旧 PM `income-attribution.service` 停用不是故障原因。

原告警只展示通用门禁码 `current_income_attribution_pending`，掩盖具体原因和交易对；恢复分支仅更新通知指纹，接收者看不到恢复。原文还把本轮证据待追平描述为需要人工复审且自动分配继续冻结，未区分既有审批和其他独立门禁。

## 修复边界

通知暴露已存在的归因原因码及交易对，不公开原始证明。相同原因去重，原因改变重新通知；`post_cutoff_fill` 提示下一轮自动重验。曾成功发送阻断告警后，恢复会发送一次恢复通知，投递失败保留旧指纹以便重试。初次正常启动不发恢复通知。

不修改会计证据、持仓推演、回撤计算、120秒时效限制、5%预算、历史豁免或自动分配审批。

## 验证

本地 126 passed, 1 skipped；跳过项是既有 `ENTRY_ACTIVITY_TEST_DSN` 专用数据库测试。已覆盖通知去重、原因变化、PM/经典恢复、恢复发送失败重试、结构化拒绝原因及不泄露证明。编译和 diff 检查通过。生产权限审计 1357 个对象、issues=[]。

部署通过当前精确 GHCR 基础镜像最小覆盖 AI Tuner 与 HRS 的 `evidence_jobs.py`。HRS 不运行 Tuner 调度器，校验应采用文件语法检查加实际 HRS 模块导入，不能要求 HRS 安装 Tuner 专用 apscheduler。上线结果见交接及发布记录。

## 上线结果

源码 `b28a70d4d593f7e305a0d05d283a45e4a73aa104` 已经 main → [GitHub Actions 46839463960](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/46839463960) → GHCR → 服务器切换。两个容器五层验证通过，DEPLOY_ID=`00000201`，源码 MD5=`c976aac1a9d0ecad41469ca6cfa8557e`。发布后 16:18:23 再审计 1357 对象仍无权限问题，K 线监控健康，其他运行容器身份和启动时间保持不变。

新 AI Tuner 16:17:54、16:18:51 两轮真实分钟采样均为 `VERIFIED_WITH_ACCEPTED_HISTORY`，reasons/pending 均为空，归因证据延迟分别 23349、14674 毫秒，小于 120 秒限制。

精简上线验收与采样记录：`docs/reports/ai-tuner-risk-notifications-20261202/`。完整生产私有证据：`/root/trading_system/.releases/risk-notifications-b28a70d4d593f7e305a0d05d283a45e4a73aa104/`。旧实例保留且已登记退役，未清理其他项目容器。
