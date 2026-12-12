# Binance 量化交易系统 - 文档索引

> **版本**: v6.34.9
> **更新日期**: 2026-10-20
> **维护者**: 开发团队

---

## 目录

- [架构设计](#架构设计)
- [部署运维](#部署运维)
- [需求文档](#需求文档)
- [迁移方案](#迁移方案)
- [设计文档](#设计文档)
- [测试报告](#测试报告)
- [Dashboard 文档](#dashboard-文档)
- [StratTuneAI 调优系统](#strattuneai-调优系统)

---

## 架构设计

### 系统架构

- [系统架构设计](architecture/系统架构设计.md) - 整体系统架构、模块划分、技术选型
- [数据库设计](architecture/数据库设计.md) - 数据库表结构、索引设计、数据关系
- [API接口设计](architecture/API接口设计.md) - RESTful API 设计、接口规范

### 策略设计

- [新币做空策略回测框架设计](architecture/新币做空策略回测框架设计.md) - 回测框架架构设计
- [限价单与孤儿单修复架构设计](architecture/限价单与孤儿单修复架构设计.md) - 限价单改造、本地 algoId 管理、兜底清理任务架构
- [孤儿单清理阶段二：实际取消订单](架构设计/孤儿单清理阶段二-实际取消订单.md) - 引入 condition_orders 表，实现实际取消孤儿订单逻辑
- [R01–R08 交易安全修复架构方案](plans/fix-2026-09-29-p0-r01-r08-architecture.md) - 第一批交易安全问题修复架构设计（K线表名注入、下单幂等、平仓反向、HRS 平仓误清理、保护单丢态、入场部分成交、开仓预占互斥、孤儿清理误撤止损）
- [P0 修复架构方案：持仓保护单丢失](plans/fix-2026-09-30-p0-protection-orders-missing-architecture.md) - 2026-09-30 P0 修复架构设计（P0-1 持仓标的保持 K 线可用、P0-2 kline 白名单读路径放行、P0-3 补全保护单先算后撤）
- [P0 补漏架构方案：new_coin 未保护持仓对账 + kline 表存在性死代码 + 读路径静默化契约](plans/fix-2026-10-01-p0-remaining-unprotected-positions-architecture.md) - 2026-10-01 架构设计（权威集合 DB_open∩交易所空头、僵尸对账连续 N 周期 + 关闭前回查、持续保护守卫替代一次性补全、`to_regclass` 表存在性、400/200空/503 异常类型契约）
- [P0-D 架构设计：new_coin 持仓保护「增量补挂」](plans/fix-2026-10-01-incremental-replenish-architecture.md) - 2026-10-01 架构设计（只补缺失类型、默认零撤单，消除撤旧止损造成的 SL 空窗；`cancel_after_ready` 语义重定义；`replenish_conditional_orders` 签名变更 + 入口 fail-closed 守卫）
- [网格实时风险预警 V2.5.4 实施计划](plans/grid_realtime_alert_实施计划.md) - 双轨数据路径（轨道A REST 回溯验证参数方向 / 轨道B 常驻落库攒 30 天统计样本）、两库分离、阶段 M0–M3 与 AC 映射

### K线服务

- [K线服务迁移计划](plans/2026-07-16-kline-service-migration-plan.md) - 独立K线服务迁移方案、架构、范围

### AI 调优系统

- [StratTuneAI 架构设计](architecture/StratTuneAI架构设计.md) - 多策略AI调优系统架构设计
- [网格回测引擎架构设计](architecture/网格回测引擎-架构设计.md) - 网格策略逐K线回测引擎架构设计（方案D）

---

## 部署运维

### 部署指南

- [统一交易系统部署指南](deployment/统一交易系统部署指南.md) - 完整部署流程、环境配置
- [部署指南](deployment/部署指南.md) - 基础部署说明
- [Docker容器编排](deployment/Docker容器编排.md) - Docker 部署方案

### 配置管理

- [环境变量配置](deployment/环境变量配置.md) - 环境变量说明、配置方法
- [代码同步检查机制更新指南](deployment/代码同步检查机制更新指南.md) - 代码同步检查流程

---

## 需求文档

### 全局迭代记录

- [项目需求迭代文档](plans/项目需求迭代文档.md) - 全策略版本迭代记录（含 HRS V2.8 趋势过滤增强等跨策略变更）
- [R01–R08 交易安全修复需求文档](plans/fix-2026-09-29-p0-r01-r08-requirements.md) - 第一批交易安全问题修复需求（R01–R08，K线表名注入、下单幂等、平仓反向、HRS 平仓误清理、保护单丢态、入场部分成交、开仓预占互斥、孤儿清理误撤止损）
- [P0 修复需求文档：持仓保护单丢失](plans/fix-2026-09-30-p0-protection-orders-missing-requirements.md) - 2026-09-30 P0 修复需求（保护单丢失补全失败 + 重复裸奔：P0-1/P0-2/P0-3 三项，含验收标准）
- [P0 补漏需求文档：new_coin 补全链路候选集遗漏 + kline「表已存在即放行」死代码 + 读路径静默化可观测性](plans/fix-2026-10-01-p0-remaining-unprotected-positions-requirements.md) - 2026-10-01 P0 补漏需求（问题 A/B/C，含 21 条验收标准；更正「4 笔未平持仓」为 4 条僵尸 open 记录）
- [P0-D 需求文档：new_coin 持仓保护「增量补挂」](plans/fix-2026-10-01-incremental-replenish-requirements.md) - 2026-10-01 P0-D 需求（只补缺失类型、绝不撤已存在有效保护单，消除撤旧止损造成的 SL 空窗；`cancel_after_ready` 语义重定义，含 P0-D-AC1..20 与 D-Q1..6）

### 月度资金分配与限额

- [月度资金分配需求文档](requirements/capital_allocation/月度资金分配需求文档.md) - 每月按收益率排名分配各策略资金额度（分配算法、数据存储、每日净资产重算 allocated_amount）
- [策略资金限额强制执行需求文档](requirements/capital_allocation/策略资金限额强制执行需求文档.md) - 限额执行链（保证金口径、DB→config→静态优先级链、持仓基线重建、AC 验收标准）

### 组合级行情熔断

- [单边行情空头熔断需求文档](requirements/market_circuit_breaker/单边行情空头熔断需求文档.md) - 组合级双向熔断（二期：1h 瞬时 + 12h 累计；轧空拦空+轧多拦多+拦慢牛阴影）、分池双指数、data-backend 每日03分指数job、三策略接入、07建表（含 12h 三列）

### MTPCS 持仓归属

- [MTPCS双策略持仓归属互斥（方案C）需求文档](requirements/mtpcs/MTPCS双策略持仓归属互斥（方案C）需求文档.md) - 共享 PM 账户下原版+激进版持仓归属互斥（边界A归属兜底 + 边界B持仓期互斥 + 三处归属守卫 + `filter_owned_positions` 上报归属过滤），根治互挂保护单/互相误平和看板误报归属，已上线灰度

### BTC/ETH 策略

- [项目需求迭代文档](requirements/btc_eth/项目需求迭代文档.md) - 完整需求迭代历史
- [v6.16 需求](requirements/btc_eth/v6.16.md) - v6.16 版本需求
- [v6.16.1 需求](requirements/btc_eth/v6.16.1.md) - v6.16.1 版本需求
- [v6.16.2 需求](requirements/btc_eth/v6.16.2.md) - v6.16.2 版本需求
- [v6.16.3 需求](requirements/btc_eth/v6.16.3.md) - v6.16.3 版本需求
- [v6.16.4 需求](requirements/btc_eth/v6.16.4.md) - v6.16.4 版本需求
- [v6.16.7 需求](requirements/btc_eth/v6.16.7.md) - v6.16.7 版本需求
- [v6.16.8 完整方案](requirements/btc_eth/v6.16.8 完整方案.md) - v6.16.8 版本完整方案
- [v6.16.10 最终交易策略规范](requirements/btc_eth/v6.16.10 最终交易策略规范（全仓自动化版 · 500U 阶段一专用）.md) - v6.16.10 版本需求规范
- [v6.19 需求](requirements/btc_eth/v6.19.md) - v6.19 极端选择性版：市场状态识别、5 条件强趋势市判定
- [v6.20 需求](requirements/btc_eth/v6.20.md) - v6.20 震荡市生存版：双模式策略切换、反转信号入场
- [v6.21 需求](requirements/btc_eth/v6.21.md) - v6.21 动态利润保护机制 + BNBUSDT 参数调整与 TRX 移除
- [v6.22 需求](requirements/btc_eth/v6.20.md#十七v622-震荡市策略正式实现) - v6.22 震荡市策略正式实现：投票制入场、评分分流、止损分支
- [v6.23 孤儿条件单修复需求文档](requirements/btc_eth/v6.23_孤儿条件单修复需求文档.md) - v6.23 孤儿条件单修复

### 网格交易策略

- [网格交易 v2.0](requirements/grid/网格交易v2.0.md) - 网格交易策略 v2.0 需求
- [网格交易 v2.0 补充](requirements/grid/网格交易v2.0补充.md) - 补充需求说明
- [网格交易 V2.1](requirements/grid/Grid_Trading_V2.1.md) - V2.1 双重时间框架 + 波动率异常检测
- [网格交易 V2.2](requirements/grid/Grid_Trading_V2.2.md) - V2.2 参数优化升级
- [网格交易 V2.3](requirements/grid/网格交易系统%20V2.3%20完整策略文档.md) - V2.3 紧急极端趋势 + 趋势加速检测
- [网格交易 V2.4](requirements/grid/网格交易系统%20V2.4%20完整策略文档.md) - V2.4 三层预警架构
- [网格交易 V2.5](requirements/grid/网格策略迭代记录.md#网格交易策略-v25-升级-2026-08-27-) - V2.5 K线服务对接 + 定时执行节点固定
- [网格交易 V2.5.4](requirements/grid/Grid_Trading_V2.5.4.md) - V2.5.4 实时风险预警（shadow 影子模式、仅建议不交易、双轨数据路径、32 条 AC，最新版）
- [网格信号灯 V2.0 实施方案](requirements/grid/网格信号灯 V2.0 实施方案（ETHUSDT 专版）.md) - ETHUSDT 专版实施方案
- [网格策略迭代记录](requirements/grid/网格策略迭代记录.md) - 迭代历史记录
- [网格策略回测AI调优系统-PRD](requirements/网格策略回测AI调优系统-PRD.md) - 方案D：回测驱动的AI参数调优需求文档
- [网格策略AI调优系统 落地实施方案](requirements/网格策略AI调优系统 —— 落地实施方案.md) - 方案C：开环配置顾问落地实施方案

### 新币做空策略

- [新币做空 4.0](requirements/new_coin/新币做空4.0.md) - 新币做空策略 v4.0 需求
- [新币做空策略 V4.0 完整版](requirements/new_coin/新币做空策略 V4.0 完整版.md) - 完整版需求文档（内容已更新至 V4.1，含信号质量优化与限价单改造及动态利润保护）
- [限价单与孤儿单修复方案](requirements/限价单与孤儿单修复方案.md) - 限价单改造、拦截警告、本地 algoId 管理、兜底清理任务
- [新币做空策略 V4.0 情绪面优化版](requirements/new_coin/新币做空策略 V4.0 （情绪面优化版）.md) - 情绪面优化版本
- [V4.0 最终版问题解释](requirements/new_coin/V4.0 最终版问题解释.md) - 问题说明和解决方案
- [动态利润保护需求文档](plans/new_coin动态利润保护需求文档.md) - 动态利润保护功能需求（复用 btc_eth 动态利润保护）
- [动态利润保护架构设计](plans/new_coin动态利润保护架构设计.md) - 动态利润保护架构设计方案
- [shared/dynamic_trailing.py](../shared/dynamic_trailing.py) - 动态利润保护核心计算模块（两策略共用，含阶梯回撤、波动率调节、硬止损兜底、单向移动保护）
- [PRD-realized_pnl回写修复.md](plans/PRD-realized_pnl回写修复.md) — trade_records.realized_pnl 回写修复
- [new_coin 平仓链路策略名口径修复需求文档](plans/fix-2026-10-15-new-coin-db-strategy-name-mismatch-requirements.md) - 统一策略名取值来源为 `load_ownership_config(config)['my_record_name']`（= `strategy.record_name`），消除 `db_strategy_name` 默认值「新币做空策略」与写库名 `new_coin` 不一致导致的 3 条静默失效链路；B 段已落地（未提交）
- [TP2 跨档漏检 + 移动止损保护范围 修复需求文档](plans/fix-2026-10-15-newcoin-tp2-miss-and-trailing-scope-requirements.md) - 修复「TP1+TP2 同轮成交致 `target2_reached` 漏置位 → 移动止损不激活 → 尾仓裸奔」；AC-A~AC-E，风险定级 R3
- [TP2 跨档漏检 + 移动止损保护范围 修复架构方案](plans/fix-2026-10-15-newcoin-tp2-miss-and-trailing-scope-architecture.md) - 锚点 + 累计比例 + 单轮齐置位 + 纯函数复用；守卫档位感知、按档补挂、`mark_*` 同步、MANUAL_STOP 接管；v1.2 含 §17 实现落地补记
- [TP2 漏检与移动止损保护 A 段设计复核报告](reviews/2026-10-15_TP2漏检与移动止损保护_A-review.md) - 三轮独立设计复核（B1~B5 闭环、GA 通过）＋ §8 B 段落实情况回标

### HRS 混合反转策略

- [HRS 入场协议主机重启 rearm 需求分析](plans/2026-12-10-hrs-rearm需求分析.md) - 主机重启致 `host_boot_id`/`daemon_epoch` 失效 → 入场协议永久 BLOCKED_DATA；rearm 三分支、显式授权、正确上线序列
- [HRS 入场协议主机重启 rearm 架构设计](plans/2026-12-10-hrs-rearm设计.md) - successor/publisher 改动点、`validate_rearm_args` 共享校验、`_check_rearm_consistency` 六层自洽、上线与回滚
- [HRS V2.5.1 融合修复版完整文档](requirements/HRS/混合反转策略（HRS）V2.5.1（融合修复版）完整文档.md) - 完整策略文档（V2.5 修复版，含 PnL 回写修复）
- [项目需求迭代文档](plans/项目需求迭代文档.md) - **当前最新**全策略版本迭代记录（含 HRS V2.8 趋势过滤增强）
- [HRS V2.5 候选池扩容+LV-RM独立版](requirements/HRS/混合反转策略（HRS）V2.5（候选池扩容+LV-RM独立版）.md) - V2.5 完整策略文档（候选池AND→OR-2，分位数降为50分位，LV-RM独立扫描全市场）
- [HRS V2.4 低波动反转模块版](requirements/HRS/混合反转策略（HRS）V2.4（低波动反转模块版）.md) - V2.4 版本文档（三轨并行：标准模式 + EMM + LV-RM，覆盖低波动震荡市）
- [HRS PnL 回写修复需求文档](plans/HRS策略PnL回写修复需求文档.md) - PnL 回写修复需求文档
- [HRS 保护单管理修复 PRD](plans/PRD-HRS保护单管理修复.md) - 保护单管理缺陷修复需求文档（FR-01 ~ FR-09）
- [HRS 保护单管理修复技术设计](plans/技术设计-HRS保护单管理修复.md) - 保护单管理修复技术设计方案（algoIds 持久化、批量取消、交易所持仓核对）
- [HRS V2.3 动态阈值版](requirements/HRS/混合反转策略（HRS）V2.3（动态阈值版）.md) - V2.3 版本文档（全市场动态阈值，双扫描时间，日K线初筛，候选池空休眠）
- [HRS V2.0-C 极端市场模块版](requirements/HRS/混合反转策略 HRS V2.0-C（混合方案 · 极端市场模块版）完整文档.md) - V2.0-C 双轨 EMM 机制
- [HRS V2.0 文档](requirements/HRS/混合反转策略（HRS）V2.0.md) - V2.0 软化技术门槛 + 极端行情加分
- [HRS V1.9.1 完整文档](requirements/HRS/混合反转策略（HRS）V1.9.md) - V1.9 版本文档（含23+功能点修复）
- [HRS V1.8 文档](requirements/HRS/混合反转策略（HRS）V1.8.md) - V1.8 版本文档（新增状态持久化）
- [HRS V1.1 文档](requirements/HRS/混合反转策略（HRS）V1.1.md) - V1.1 版本文档
- [HRS 澄清记录](requirements/HRS/澄清01.md) - 做多止损、K线预热、形态镜像等澄清

### 报表需求

- [日报需求说明](requirements/daily_report/需求说明.md) - 日报功能需求
- [周报需求说明](requirements/weekly_report/需求说明.md) - 周报功能需求

### StratTuneAI 调优系统

- [PRD-多策略AI调优系统](requirements/StratTuneAI/PRD-多策略AI调优系统.md) - 产品需求文档，系统功能、数据模型、审批流程
- [多策略AI调优系统技术路线](requirements/StratTuneAI/多策略AI调优系统技术路线.md) - 技术实现路线与里程碑

---

## 迁移方案

- [迁移方案总览](migration/README.md) - 迁移方案索引
- [BTC_ETH 策略迁移方案](migration/BTC_ETH策略迁移方案.md) - BTC/ETH 策略迁移详细方案
- [BTC_ETH 策略迁移完成报告](migration/BTC_ETH策略迁移完成报告.md) - 迁移完成总结报告
- [新币做空策略迁移方案](migration/新币做空策略迁移方案.md) - 新币做空策略迁移方案
- [网格交易策略迁移方案](migration/网格交易策略迁移方案.md) - 网格交易策略迁移方案

---

## 设计文档

### Dashboard 设计

- [Dashboard 架构设计](design/dashboard_architecture.md) - Dashboard 系统架构、技术选型、API 设计
- [Dashboard UI 设计](design/dashboard_ui_design.md) - UI 设计规范、交互设计、视觉设计

---

## 测试报告

### BTC/ETH 策略测试

- [所有版本对比报告](reports/btc_eth/all_versions_comparison_report.md) - 所有版本性能对比
- [v6.16 对比报告](reports/btc_eth/v6.16_comparison_report.md) - v6.16 版本对比
- [v6.16.1 对比报告](reports/btc_eth/v6.16.1_comparison_report.md) - v6.16.1 版本对比
- [v6.16.4 vs v6.16.3 对比](reports/btc_eth/v6164_vs_v6163_comparison.md) - v6.16.4 与 v6.16.3 对比
- [部署日志](reports/btc_eth/deployment_log.md) - 部署过程记录

### 新币做空策略测试

- [风控机制 P0 问题修复总结](reports/new_coin/风控机制P0问题修复总结.md) - 风控问题修复报告
- [部署日志](reports/new_coin/deployment_log.md) - 部署过程记录（含五层验证表、MD5 核对、测试结论）
- [对账守卫与 kline 表存在性 部署确认报告](reports/new_coin对账守卫与kline表存在性_部署确认报告_20261001.md) - 2026-10-01 P0 补漏部署确认（对账/持续守卫、kline 表存在性、读路径契约；含五层验证与僵尸记录关闭确认）

### 其他测试报告

- [BTCUSDT 交易错误修复报告](reports/BTCUSDT交易错误修复报告_20260515.md) - 交易错误修复记录
- [BTCUSDT 配置优化建议](reports/BTCUSDT配置优化建议_20260515.md) - 配置优化建议
- [ETHUSDT 信号生成功能测试报告](reports/ETHUSDT信号生成功能测试报告.md) - 信号生成测试
- [v6.16.7 止损止盈单修复测试报告](reports/v6.16.7_止损止盈单修复测试报告.md) - 止损止盈单修复测试
- [精度验证报告](reports/精度验证报告_20260515.md) - 精度验证测试
- [评分计算逻辑检查报告](reports/评分计算逻辑检查报告_20260515.md) - 评分逻辑检查
- [风控机制审查报告](reports/风控机制审查报告_20260509.md) - 风控机制审查

---

## 研究与证据

- [代码审计报告（2026-10-15）](research/code_audit_2026-10-15/README.md) - 五类策略行为、数据与收益口径审计；配套 [源码哈希与离线证据](research/code_audit_2026-10-15/verification.json)、[只读复现脚本](research/code_audit_2026-10-15/verify_readonly.py)
- [策略行为修复、数据补证与相对收益研究执行方案](superpowers/plans/2026-10-15-strategy-evidence-and-relative-return-plan.md) - A–F 工作包总方案（含 **C1 决策证据契约 / D1 只读采集** 交付状态；2026-10-15 C1/D1 已交付，测试 84 passed；同轮 **R1/R2/R3 消费方/生产者接线 + DDL 迁入 `init-scripts/`** 已落地（开关默认关闭、零行为变更），测试 123 passed）
- [R1/R2/R3 证据与 execution_facts 落地 Spec](superpowers/specs/2026-10-15-r1-r2-r3-evidence-execution-facts/spec.md)（配套 [tasks.md](superpowers/specs/2026-10-15-r1-r2-r3-evidence-execution-facts/tasks.md)）- R1 注入 PG sink / R2 接 btc_eth 生产者 / R3 DDL 迁 init-scripts；开关默认关闭、零行为变更
- [策略修复基线（A1）](research/strategy_remediation/baseline.md) - 本地/线上版本基线、关键源码哈希、审计问题对照（配套 [baseline_manifest.json](research/strategy_remediation/baseline_manifest.json)）
- [业务决策记录（A2）](research/strategy_remediation/decisions.md) - D1–D9 业务口径与启用方式（EMM 窗口、新币反弹参照、市值缺失政策、先影子等）
- [策略修复复审报告（2026-10-16）](reviews/strategy_reaudit_2026-10-16/README.md) - 独立复审 R1–R6 六项调用链/采集完整性问题；**§7「修复收口（2026-10-16 修复方补记）」逐条记录修复状态与回归用例**（配套 [复现脚本](reviews/strategy_reaudit_2026-10-16/reproduce_findings.py)）
- [R1–R6 收口需求与验收标准](research/strategy_remediation/requirements_R1-R6_2026-10-16.md) - 逐条「问题本质→期望行为→验收标准」，状态「已实现 + 已通过回归」（§6 落地状态与验收结论）
- [R1–R6 收口架构设计定稿](research/strategy_remediation/architecture_R1-R6_2026-10-16.md) - 生产/影子分离、先事实后游标、新鲜度链路、ID/页码续传契约；状态「设计定稿 + 已落地」（§7 落地状态与偏差修正）
- [第二轮复审报告（2026-10-16）](reviews/strategy_reaudit_2026-10-16_round2/README.md) - 独立复审新发现 R7/R8/R9 三项（成交续页参数互斥、新币重取价未重算额度、影子记录被同币同向生产更新污染）；配套 [复现脚本](reviews/strategy_reaudit_2026-10-16_round2/reproduce_findings.py) 与 [复现结果](reviews/strategy_reaudit_2026-10-16_round2/reproduction_results.json)
- [R7–R9 收口需求与验收标准](research/strategy_remediation/requirements_R7-R9_2026-10-16.md) - 逐条「问题本质→期望行为→验收标准」，状态「已实现 + 已通过回归」（§7 逐条闭环对照 + RK1/RK2/income 能力限制披露 + 旧回归 triage）
- [R7–R9 收口架构设计定稿](research/strategy_remediation/architecture_R7-R9_2026-10-16.md) - 时间定位/ID 续传分离、重取价二次额度核算、信号结果按唯一 `signal_id` 精准更新；状态「设计定稿 + 已落地」（§8 落地状态与能力限制）
- [第三轮复审报告（2026-10-17）](reviews/strategy_reaudit_2026-10-17/README.md) - 独立复审上轮 R7/R8/R9 修复；判定「满页到达窗口结束毫秒仍会静默漏数」为 P1 未闭合，附 `verify_offline.py` 独立复现脚本与 `results.json`
- [R10/R11/R12 + RK1/RK2 收口需求与验收标准](research/strategy_remediation/requirements_R10-RK_2026-10-17.md) - 逐条「问题定义→根因→验收标准」，状态「已实现 + 已通过回归」（§7 逐条闭环状态表 + R10 架构偏差 + 统计口径定义 + 能力限制披露 + 审计材料适配 + §3 回归用例文件名勘误）
- [R10/R12 + RK1/R11/RK2 收口架构设计定稿](research/strategy_remediation/architecture_R10-RK_2026-10-17.md) - 分页闭区间收尾、income 缺口标记、HRS 落库失败告警、V2.10 评分口径、RK2 统计口径；状态「已落地」（§6.2 口径正交声明 + 执行率 3/9 分母、§1.5/§7.1 实现偏差）
- [目的驱动型全自动 AI Tuner 与策略回测体系设计（spec）](superpowers/specs/2026-10-16-purpose-driven-ai-tuner-design.md) - 总纲设计；**阶段一（参数安全 + 90 天准备度审计）已落地**（2026-10-18 审计校准 `decision=STOP`，阈值维持不变），阶段二/三未实现，差异见文首「实现偏差回标（S1–S12）」（S12：阶段二前置项① MTPCS 系信号持久化已落地）
- [AI Tuner MVP 安全与准备度实施计划（plan）](superpowers/plans/2026-10-17-ai-tuner-mvp-safety-readiness.md) - Plan 1 实施计划；阶段一已实现（227 用例通过），差异见文首「实现偏差回标（D1–D14）」（D14：阶段二前置项① 缺口落地 + 有效信号口径回标）及「阶段一收口结论与阶段二前置项」
- [AI Tuner MVP 准备度报告样例](reports/ai-tuner-mvp-readiness-report.example.json) - **虚构示例（非当前真实状态）**，仅用于核验 `scripts/ai_tuner_mvp.py audit` 的输出结构与门禁字段。真实实测报告（`ai-tuner-mvp-readiness-report-2026-10-18.json`）**仅本地留存、未纳入 Git**，其结论已摘要回标至 plan **D13** / spec **S11**（`decision=STOP`、`selected_strategy=null`）
- [XAUUSDT MTCPS 影子仿真与小资金灰度 设计文档（spec）](superpowers/specs/2026-10-18-xau-mtcps-shadow-pilot-design.md) - 为黄金 XAUUSDT 新增 MTPCS 影子采集 + 本地确定性回放 + 小资金 pilot 通道总设计；影子只读不交易、写独立 `research` schema；**§9.1 运行口径（2026-10-20）**含展示命名「MTCPS 黄金版（XAU）」、正式 8 周观察期起点定义、`duration_days=30` 第 25 天续期、行情补采
- [XAUUSDT MTCPS 影子仿真与小资金灰度 实施计划（plan）](superpowers/plans/2026-10-19-xau-mtcps-shadow-implementation-plan.md) - 实例参数化、影子只读安全边界（双层 fail-closed）、research schema、回放与准入判定落地计划；**§9.4/§9.5** 含三周期补采命令与第 25 天续期/观察期起点运行提醒
- [MTPCS 黄金校准版（XAU）设计（spec）](superpowers/specs/2026-10-27-xau-mtcps-calibrated-shadow-design.md) - 以 MTCPS 原版为基线、仅校准 ATR；300 USDT 独立虚拟权益，每小时第 20 分运行，首个干净事件起独立观察八周；原版/激进版观察期不重置、报告按同窗口比较
- [MTPCS 黄金校准版（XAU）实施计划（plan）](superpowers/plans/2026-10-27-xau-mtcps-calibrated-shadow-implementation-plan.md) - 独立 instance/profile/run 标识、不可变 ATR 快照与 manifest 哈希绑定、确定性 history bootstrap、Compose/CI 守护与部署前授权门禁；当前不代表已部署或观察期已开始

> 知识库（可复用问题/决策沉淀）见 [docs/knowledge/INDEX.md](knowledge/INDEX.md)。

---

## Dashboard 文档

### 核心文档

- [Dashboard README](../dashboard/README.md) - Dashboard 使用说明、快速启动、API 接口
- [Dashboard 架构设计](design/dashboard_architecture.md) - 系统架构、技术选型、API 设计
- [Dashboard UI 设计](design/dashboard_ui_design.md) - UI 设计规范、交互设计、视觉设计

### 功能模块

Dashboard 是一个轻量级的交易数据可视化看板，主要功能包括:

- **数据展示**: 总览数据、策略详情、币种明细、趋势图表
- **实时更新**: 支持日报/周报/月报数据实时更新
- **合约账户净资产实时展示**: 首页展示 Binance PM 合约账户净资产（含未实现盈亏），约 30 秒刷新
- **绩效指标展示**（2026-09-29 新增）: 总览级年化夏普率 / 最大回撤、策略级绩效指标（年化夏普 / 最大回撤），数据来自 data-backend 定时写入的 `public.performance_metric_snapshot` 表，计算口径为币圈 365 天年化
- **可视化**: 使用 ECharts 进行金融级可视化
- **易部署**: 载量级架构，易于部署和维护
- **安全可控**: IP 白名单控制，API 限流保护

### 技术栈

| 层次 | 技术选型 | 说明 |
|------|---------|------|
| **前端** | HTML + ECharts + 原生JS | 轻量级，无需打包工具 |
| **后端** | FastAPI + Uvicorn | 高性能异步框架 |
| **数据源** | 复用现有采集器 | 避免重复开发 |
| **缓存** | 内存缓存（TTL） | 轻量级，日报5分钟/周报30分钟/月报2小时 |
| **部署** | Nginx + systemd | 标准部署方式 |

---

## StratTuneAI 调优系统

### 核心文档

- [PRD-多策略AI调优系统](requirements/StratTuneAI/PRD-多策略AI调优系统.md) - 完整产品需求文档，包含功能需求、参数白名单、审批流程、异常处理
- [StratTuneAI 架构设计](architecture/StratTuneAI架构设计.md) - 系统架构设计，五层闭环架构（采集层/记忆层/决策层/审批层/执行层）
- [StratTuneAI 反馈闭环设计](architecture/StratTuneAI-反馈闭环设计.md) - 反馈闭环系统架构设计，效果追踪、上下文增强、学习信号生成
- [多策略AI调优系统技术路线](requirements/StratTuneAI/多策略AI调优系统技术路线.md) - 技术实现路线与里程碑计划

### 系统概述

StratTuneAI 是一个 AI 驱动的多策略参数自动调优系统，核心目标：

- **自动化分析**：每周自动采集各策略的周度表现数据，生成标准化健康报告
- **AI 辅助决策**：利用 DeepSeek-v4-pro 大模型分析报告，结合历史调优记忆，生成参数调整建议
- **人工审批在环**：AI 建议默认经人工确认后方可生效，同时支持自动审批模式（auto-apply），可在 `config.yaml` 的 `approval.auto_apply.enabled` 配置项中开启
- **知识沉淀**：每次调优过程结构化记录，形成可追溯的策略进化日志
- **安全兜底**：自动回滚机制保护策略在极端情况下的安全

### 配置覆盖层机制

StratTuneAI 引入 AI 调优覆盖层（tuning_overrides）机制，实现基础配置与 AI 调优参数的隔离：

- **策略 config.yaml 只读**：基础设计参数（策略逻辑、交易对、时间框架等）由开发者维护，AI 永不修改
- **tuning_overrides/ 目录**：AI 调优参数写入独立的覆盖层文件，与基础配置分离
- **统一配置加载器**：`shared/config_loader.py` 自动合并 config.yaml + tuning_overrides，深度合并后返回给策略使用
- **版本化文件**：每次调优生成 `V{YYYYMMDD}.yaml` 版本文件，`.active` 文件指向当前生效版本
- **轻量回滚**：回滚仅需修改 `.active` 指向旧版本，无需恢复备份文件

### 当前覆盖策略

| 策略 | 策略ID | 适配器 |
|------|--------|--------|
| MTPCS趋势策略 | btc_eth | mtpcs_adapter |
| 新币做空策略 | new_coin | new_coin_adapter |
| HRS混合反转策略 | hrs | hrs_adapter |
| 网格交易策略 | grid | grid_adapter |

### 技术栈

| 层次 | 技术选型 | 说明 |
|------|---------|------|
| **后端语言** | Python 3.10+ | 与主项目一致 |
| **定时调度** | APScheduler 3.x | 每周日 23:55 触发 |
| **AI 接口** | DeepSeek-v4-pro (deepseek-v4-pro)，启用思考模式 (thinking_mode: enabled, reasoning_effort: high) | 通过 OpenAI SDK 调用 |
| **数据库** | 复用现有 PostgreSQL | trading schema，新建 strategy_memory 表 |
| **通知** | 复用飞书通知服务 | 新增调优专用 Webhook |
| **容器化** | Docker | 独立 Dockerfile，与主系统解耦 |

---

## 文档维护说明

### 文档更新原则

1. **同步更新**: 代码变更时，同步更新相关文档
2. **版本记录**: 重要变更记录版本号和更新日期
3. **结构一致**: 保持文档结构清晰、格式统一
4. **中文编写**: 所有文档使用中文编写

### 文档分类

- **架构设计**: 系统架构、技术选型、设计方案
- **部署运维**: 部署流程、配置管理、运维指南
- **需求文档**: 功能需求、迭代记录、方案设计
- **迁移方案**: 系统迁移、数据迁移、方案对比
- **设计文档**: UI 设计、交互设计、视觉设计
- **测试报告**: 测试结果、性能对比、问题修复
- **研究与证据**: 代码审计报告、修复基线、业务决策记录

---

**最后更新**: 2026-10-27
**维护者**: 开发团队
