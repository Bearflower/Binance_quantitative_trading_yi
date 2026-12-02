# HRS 四项补证阻断修复 Implementation Plan

> **For agentic workers:** 使用 subagent-driven-development 分派独立检索/属主修复；主代理负责读取预算、发布整合与验收。所有人共享文件，必须保持明确所有权。

**Goal:** 修复能解决的证据读取和属主链，完成原件恢复后重跑验收，明确不可恢复历史而不伪造通过。
**Architecture:** 现有ProtectionObserver/DecisionRecorder追加，既有精确algo归属和账本覆盖校验，不改变资金或交易权限。与另一活跃对话的全账户归档发布串行衔接。
**Tech Stack:** Python、asyncpg、PostgreSQL16、本机pytest、GitHub Actions/GHCR。

## 1. BLESS 受控父源读取（主代理）
- [ ] 基线执行 `HRS_TEST_POSTGRES_DSN=postgresql://127.0.0.1:55575/postgres python -m pytest -q tests/test_strategies/test_hrs_protection_observer.py`，应49 passed。
- [ ] 在上述测试文件添加真实4.36MB父扫描、配置非法/超限、结构过密、原SHA绑定与已存在终态跳过测试，先见预期失败。
- [ ] 修改 `strategies/hrs/protection_observer.py` 的有界读取与完整核验/压缩逻辑；默认4MiB，显式最高8MiB，不移除硬上限。配置和发布工具同时核验实际内存。
- [ ] 执行保护观测、HRS验收及配置相关测试与编译；记录最大RSS。

## 2. XRP 精确属主（独立代理）
- [ ] 从 `/Users/yl/.codex/outputs/hrs-evidence-reuse-20261202/xrp-owner-proof.json` 及全部四个SHA原件追踪现有权威表/恢复代码。
- [ ] 先添加“条件单实际子单有完整原始属主链”“冲突/数量/客户端ID不符拒绝”“重启不重复”的失败测试。
- [ ] 在明确所有权的新模块及对应测试中实现最小集成；若必须改验收文件，先告知主代理合并入口。
- [ ] 只在完整原件与数据库权威绑定确认后回填，不直接修改收益或风控。

## 3. PEPE 原始工程证据检索（独立代理，只读）
- [ ] 检索数据库decision_evidence、持久数据与备份、原容器日志，精确按order/position/clientId匹配。
- [ ] 必要时用只读币安API取得原始条件单/实际子单与时间，不能反推内部预算。
- [ ] 提交可恢复与不可恢复字段清单及原件路径；不写历史scan/ACK。

## 4. 统一覆盖与发布（主代理）
- [ ] 读取每日巡检对话最新进展，核对其PM归档恢复已提交/测试/部署状态，不复制未完成财务实现。
- [ ] 对实际发布来源做静态、配置与对应测试；运行 `scripts/database_permissions.py audit --env prod`，任何失败阻断。
- [ ] 当前变更单独PR验证，通过后合并主线，构建精确后继镜像并上线；保留其他已生效补丁和原配置。
- [ ] 五层核验容器/镜像创建时间/VERSION与DEPLOY_ID/关键MD5/业务日志，检查kline-monitor。
- [ ] 通过原生观察器追加BLESS新观测；读取最终权威XRP属主；重跑HRS验收，真实保存结果。

## 5. 收尾（主代理）
- [ ] 更新本任务交接与知识条目，保留提交SHA、CI Run、核验原件、实际已解决/剩余项目。
