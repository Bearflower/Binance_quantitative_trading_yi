# December Allocation Recovery Implementation Plan

**Goal:** 使用精确采样审批恢复账户风险资格，保留 HRS 风控并恢复其他策略的正式额度发布。

**Architecture:** 复用不可变历史审批与月度发布器；将新增例外限制到账户采样的精确时间对，原历史截止不变；发布和开仓门禁分离。

**Tech Stack:** Python、asyncpg、PostgreSQL、pytest、固定 digest 云端构建和受限发布。

- [ ] 1. 为三段精确例外写失败测试，实现 ai_tuner/monitor/sampling_gap_acceptance.py；管理员 append_acceptance 与风险 assessor 接入。
- [ ] 2. 为锁定 HRS 仍能发布且不增加额度、不解除开仓锁写 PostgreSQL 回归；修复 classic_publication.py。
- [ ] 3. 运行风险、审批 CAS、发布器、权限与来源链相关测试，审查完整 diff。
- [ ] 4. 核验生产仍只有批准的三段空档，生成新 revision 私有载荷，保留原截止、已知损失和审批锚点。
- [ ] 5. 固定最新 AI Tuner/HRS 原镜像部署最小覆盖层；权限审计和五层验证。
- [ ] 6. 原管理员接口 dry-run/CAS 追加三段批准，等待自然风险采样通过。
- [ ] 7. 执行 MonthlyAllocationJob，核验 12 月记录、HRS 不增额和仍锁定、其他策略的实际门禁；写交接。
