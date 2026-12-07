# HRS 剩余回撤硬预算实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** 把剩余日内及滚动回撤空间作为新增开仓不可抬升的风险上限，最低订单超限必须拒绝。

**Architecture:** 在不可变权益凭证固化当前权益、份额、有效历史峰值及当日原点；预算使用现有 3%/6% 常量。在账户锁内扣减持仓后续压力风险与未完成订单风险，订单预留固化凭证哈希和计算明细，最终 HTTP 授权重复校验。既有真实亏损锁保持有效。

**Tech Stack:** Python Decimal、asyncpg、PostgreSQL 持久化预留、pytest、GitHub Actions/GHCR。

---

### Task 1: 纯预算及最低订单硬上限
Files: `strategies/hrs/drawdown_budget.py`, `strategies/hrs/risk_budget.py`, dedicated unit tests.
- [x] 先运行失败用例：权益 31.90640461、峰值 33.853779799，余额 0.08385159894，ARIA 最低压力风险 0.94128421410 必须拒绝。
- [x] 以 `min(percent_or_floor_limit, drawdown_risk_limit)` 限定数量；零余额拒绝；旧版输入仍可精确历史回放，新版显式固化硬预算。
- [x] 验证 JCT、步长向下取整、日内更严、非有限数与阈值不可上调。

### Task 2: 权益凭证预算来源
Files: `strategies/hrs/equity_service.py`, producer tests.
- [x] 构造有效历史与已修正峰值、现金划转份额变动、保守区间高点的失败测试。
- [x] 在现有权益事务复用已验证的 ledger/gate/effective checkpoints，把预算元数据写入同一不可变凭证；来源缺失则不可用于开仓，不额外延长账户锁。
- [x] 验证旧亏损锁未清除、日内原点缺失拒绝、重建历史优先于原始历史。

### Task 3: 计划、预留、最终授权联动
Files: `strategies/hrs/strategy.py`, `shared/entry_risk_policy.py`, dedicated integration tests.
- [x] 先写并发超额、凭证变化、最低订单抬升、重启读取预留的失败测试。
- [x] 计划读取不可变父凭证；账户锁内重算后续持仓风险及未成交风险，持久化预算来源与预留明细；最终授权在相同父凭证和风险来源下重验。
- [x] 对已核实成交持仓按当前标记到压力止损计风险，避免重复扣已计入权益的浮亏；无法核实的部分成交或网络不确定订单继续占用预算，只有确定未发送或闭仓核对后释放。

### Task 4: 审查与生产凭证接续
Files: reviewed protocol successor tooling, release workflow, tests, handoff/report.
- [x] 独立规格审查通过后做质量审查，修复所有发现。
- [x] guard 源码变化须前向生成新 profile，不改写旧凭证、否定记录及历史；验证停用旧生产者、预期前驱与原始只读交易所基线。
- [x] 执行相关单测、集成测试、静态检查、配置校验及 `python3 scripts/database_permissions.py audit --env prod`，任一失败阻断上线。
- [ ] 仅提交本任务代码，按 CI/GHCR 重建所有受 shared 变更影响服务；上线后验收容器、镜像时间、VERSION、文件校验与业务日志，检查 kline-monitor。
- [ ] 保存提交/CI/业务证据到报告及 `docs/handoffs/`。生产不得跑回测，不提高 6% 上限、不解除现有真实锁。
