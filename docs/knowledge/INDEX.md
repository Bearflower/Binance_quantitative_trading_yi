# Binance_quantitative_trading 知识库索引

2026-12-31 增量补充（网格回撤锁风险周期解锁）：新增[问题条目](issues/Binance_quantitative_trading-20261231-grid-drawdown-lock-no-recovery-path.md)（`risk: drawdown_usdt` 锁事实上无恢复路径：`_waiting_for_operator` 挡住 `stream_task` 使 `stream.ready` 永不成立 + 全表历史峰值只增不减致人工解锁下一轮再锁；现场峰值 `303.35221400`、权益 `273.28803709`、回撤 `30.064` 越过 30 USDT）与[决策条目](decisions/Binance_quantitative_trading-20261231-grid-risk-cycle-auto-unlock.md)（schema 6 `risk_cycle`：峰值口径周期化 + 仅纯回撤锁受限自动解锁 + 日基线不重置 + cutoff 只放行触发信号），并新增[当日变更](changelog/2026-12-31.md)、同步更新[执行器部署口径](../deployment/grid-order-executor.md)（自动运行门禁改写、风险周期、schema 5→6 迁移与回滚）与 `.env.example` 的 `GRID_AUTO_UNLOCK_RISK_CYCLE`；对 [2026-12-05 显式 USDT 风险限额](issues/2026-12-05-grid-explicit-usdt-risk-limits.md) 文末追加「后续演进（2026-12-31）」指针（仅追加，不改原文）。本机 `tests/test_grid_execution` **740 passed / 1 skipped**（新增/补充 47 个用例）；**已部署**：`b6ea618b`（run `52871597524`，`deploy_id=00015002`）与 `d51a68e5`（禁用态补拉 grid 镜像，run `52873474803`，`deploy_id=00015101`）均部署成功，`trading-grid:latest` 已为 `sha256:5b9f2ca4…`，生产账本已迁移 `version=6`；但 grid 五组件仍禁用、`grid-executor` 未运行，账本仍 `LOCKED`/`risk: drawdown_usdt`、`risk_cycle` 0 行、无风险周期 cutoff，**生产未触发自动解锁、无真实解锁样本**。条目统计按本次实际新增 +1 问题 / +1 决策 / +1 变更日志，并按目录实数重算。

2026-12-15 08:30　[采样预算、查询索引与真实恢复验证](../reports/2026-12-15-preflight.md)。备份恢复通过，未发布四策略。

2026-12-14 21:30　[晚间上线复核](../reports/2026-12-14-evening-readiness.md)。归因超时仍出现，候选重新打包，暂缓发布。

2026-12-14 17:32　[历史故障复测与整改](../reports/2026-12-14-history-regression.md)。1,142 项通过，存量保护根因待现场验证，未发布。

2026-12-14 17:18　[五日巡检、日报与风险通知复核](../reports/2026-12-14-five-day-satisfaction.md)。五日回放，336 项通过，未发布。

2026-12-14 17:09　[新旧架构对比](../reports/2026-12-14-architecture.html) · [本地技术评审](../reports/2026-12-14-architecture-review.md)。入场复核及错峰修复，未发布。

2026-12-14 16:33　[三项续期与历史容缺](../reports/2026-12-14-entry-renewal.md)。历史第 5 版，开仓第 6 版，月度规则已批，未改资金。

2026-12-14 16:18　[受控验证及网格维护](../reports/2026-12-14-controlled-validation.md)。网格已对账，19 段补充交易所证据，24 小时观察开始，未放行。

2026-12-14 15:53　[六阶段上线前复核](../reports/2026-12-14-six-stage-review.md)。19 段待核，三项分配仅试算，暂缓上线。

2026-12-14 15:20　[经典账户、AI Tuner 清理、真实恢复和影子回放](../reports/2026-12-14-classic-focus.md)。725 表恢复通过，主账户另有 17 段缺口，未发布。

2026-12-14 14:48　[四策略问题取舍与验证](../reports/2026-12-14-issue-triage.md)。停用 HRS 三项专属定时器，网格隔离回放和研究行情离线校验完成，正式发布仍阻断。

2026-12-14 14:30　[HRS 大表回收与四策略内测](../reports/2026-12-14-hrs-retirement.md)。根盘 84% 降至 61%，下期三策略只读试算，未发布。

2026-12-14 12:05　[HRS 实盘停机与末次增量归档](../reports/2026-12-14-hrs-stop.md)。三服务停用，21 张表隔离验证，旧账本保留。生产大表未缩量，四策略未发布。

2026-12-14 11:44　[四策略候选与 HRS 退出审查](../reports/2026-12-14-four-live.md)。本地 four-v1 已禁用 HRS 新增风险和旧分配回写，线上尚未切换，最新补丁在 four。

2026-12-14 11:28　[HRS 逐日归档、退出评估与采样事件](../reports/2026-12-14-hrs-tier.md)。每日本机归档已启用，线上未减容，新增第七段缺口，最新本地补丁在 tier。

2026-12-14 10:53　[HRS 冷归档、去重与内存验证](../reports/2026-12-14-hrs-growth.md)。最新候选在 growth/verified，生产未切换，容量与实盘门禁仍阻断。

2026-12-14 10:32　[HRS、磁盘维护及六段补核](../reports/2026-12-14-hrs-capacity.md)。已转存旧临时包、压缩归档日志并核对收入。最新补丁使用 blockers-20261214/capacity，仍暂缓上线。

2026-12-14　[自动备份、正式采样及上线阻断复核](../reports/2026-12-14-release-blockers.md)。异机恢复通过，六段未批准缺口，继续暂缓上线。

2026-12-13　[真实数据库恢复与上线阻断复核](../reports/2026-12-13-database-recovery.md)及[故障记录](issues/Binance_quantitative_trading-20261213-postgres-empty-backup.md)。首份已验证，备份维护已生效，业务仍暂缓。

2026-12-13　[统一上线评估及恢复演练](../reports/2026-12-13-unified-preflight.md)结论为暂缓。定时备份产物为空、宿主预检摘要不匹配，实盘交接和异地恢复仍待验证。

2026-12-13　[四项本地续作及累计验证](../reports/2026-12-13-four-local.md)，包含发布中断核对、订单未知、证据传输与共享读预算。

2026-12-13　[本地重构变更](changelog/2026-12-13.md)与[架构决策和独立复核](decisions/Binance_quantitative_trading-20261213-local-refactor.md)，本轮仅做本地验证。

2026-12-09 增量补充：execution-facts 采集器健康心跳被巡检误判为 error 修复，记录[当日变更](changelog/2026-12-09.md)与[问题条目](issues/Binance_quantitative_trading-20261209-execution-facts-heartbeat-false-positive.md)；已推送 main 并完成镜像重建（Run 48199684771，deploy job 因既有 income-attribution 固定发布步骤失败而标红，非本次引入），24h 回归 error 1669→33；本轮未重跑全库巡检。

2026-12-09 增量补充（AI Tuner 告警噪音）：新增[问题条目](issues/Binance_quantitative_trading-20261209-ai-tuner-alert-noise-nightly-exit.md)（遗留 PM 游标致切点前成交反复告警 + 本地预算让路被当可重试错误记 error）与[决策条目](decisions/Binance_quantitative_trading-20261209-local-budget-yield-retryable-false.md)（本地让路子类 `retryable=False` 契约），并追加[当日变更](changelog/2026-12-09.md)段落；相关 5 个测试文件本机复测 132 passed；**已于 `355abb24` 发布（Run 48203132489）**，容器 `GIT_SHA=355abb24` 已落地，`gap_rows=0`、重启后 0 error/0 warning；deploy job 受既有 `income-attribution` 步骤失败影响（非本次引入）；本轮未重跑全库巡检，条目统计仅按本次实际新增量 +1 问题 / +1 决策修正，未重算历史存量。

2026-12-09 增量补充（部署跟踪）：新增[问题条目](issues/Binance_quantitative_trading-20261209-income-attribution-pinned-release-blocker.md)（部署固定发布步骤 `income-attribution` 使 deploy job 恒红），并追加[当日变更](changelog/2026-12-09.md)「部署跟踪与遗留」段落；本轮登记 4 个 deploy 失败 Run（`48038466867` / `48199684771` / `48203132489` / `48206343480`）与 `aab546ec` 的 heredoc 独立失败（已由 `47c98791` 修复）；Run `48208026843`（`47c98791`）deploy job 仍红，报「运行中 HRS 的实际构建版本或镜像摘要未核对」（运行中 HRS 为 `aab546ec`，与部署 SHA `47c98791` 不一致）。后续已由 `d9314842` 修复（full 路径不再 pause/resume 收益归属定时器），Run `48215938455` deploy job 全绿，条目状态转「已修复并上线验证」。条目统计仅按本次实际新增 +1 问题。

2026-12-09 增量补充（HRS 历史读取预算告警治理）：新增[问题条目](issues/Binance_quantitative_trading-20261209-hrs-history-budget-alert-governance.md)（权益刷新每轮全量重读历史 → IP 权重限流 + 本地 -1003 告警噪声；A 覆盖证明/B 去套娃/C 连接后重签）与[决策条目](decisions/Binance_quantitative_trading-20261209-hrs-ledger-start-vs-collection-start.md)（账本起点 vs API 采集起点解耦 + `proven_tail_start_ms` + 游标单写者/PM 例外 + fail-closed），并追加[当日变更](changelog/2026-12-09.md)「HRS 历史读取预算告警治理」段落；HRS 三组 + contract 合计 **84 passed / 75 skipped**（本地无 PostgreSQL）；**未部署、未 push**（等复审）；条目统计按本次实际新增 +1 问题 / +1 决策修正，未重算历史存量。

2026-12-09 增量补充（HRS 入场协议快照内存修复）：新增[问题条目](issues/Binance_quantitative_trading-20261209-hrs-entry-snapshot-jsonb-agg-oom.md)（快照 `jsonb_agg` 无界物化整表致 postgres 被 oom-killer 击杀，anon-rss 1.96GB）与[决策条目](decisions/Binance_quantitative_trading-20261209-copy-stream-snapshot-csv-format.md)（fence 外单语句 COPY 流式 + CSV 防反斜杠二次转义 + `UNION ALL` 分支加括号），并追加[当日变更](changelog/2026-12-09.md)段落；HRS protocol 4 个测试文件 **267 passed**，真实 PostgreSQL 16 临时库端到端通过；**已实现、未部署、未 push**（服务器仍有 15min 止血 drop-in）；条目统计按本次实际新增 +1 问题 / +1 决策修正，未重算历史存量。

2026-12-10 增量补充（HRS 入场协议主机重启 rearm）：新增[问题条目](issues/Binance_quantitative_trading-20261210-hrs-entry-protocol-host-reboot-permanent-block.md)（主机重启致 `host_boot_id`/`daemon_epoch` 失效 → 入场协议永久 `BLOCKED_DATA`，且「停→跑→启」序列不可执行）与[决策条目](decisions/Binance_quantitative_trading-20261210-hrs-entry-protocol-rearm-four-layer-defense.md)（rearm 四层防线：显式授权 + 审计证据参与 `profile_hash` + publisher 链自洽 + 其余证明不放松；同日追加受控删除证据例外为第五层，第二批扩展为 successor + publisher + DB 触发器**三层一致**，并新增迁移 `database/postgres/migrations/2026-12-10-hrs-entry-protocol-deleted-predecessor.sql`），并新增/更新[当日变更](changelog/2026-12-10.md)；对应 `scripts/hrs_entry_protocol_successor.py` + `scripts/hrs_entry_protocol_publish.py`，两测试文件合计 **154 passed**（第一批 147 含 14 个删除证据用例，第二批 publisher 4 组；DB 触发器测试需 `ENTRY_PROTOCOL_TEST_DSN` 本地不可执行）；**已实现、未部署、未 push**；条目统计按本次实际新增 +1 问题 / +1 决策修正，未重算历史存量。

2026-12-08 磁盘/内存告警处置：新增[服务器告警处置报告](../reports/2026-12-08-server-alert-remediation.md)，记录磁盘清理、ai-tuner cgroup OOM、HRS 咨询锁竞争与巡检无害日志过滤；未新增知识条目，未重跑全库巡检。

2026-12-06 每日巡检增量：修订[HRS来源恢复](issues/2026-12-05-new-symbol-prefix-and-hrs-source-cadence.md)，新增1条[SIGTERM队列审计](issues/Binance_quantitative_trading-20261206-sigterm-queue-audit.md)，记录[当日变更](changelog/2026-12-06.md)。仅核对本轮来源；原巡检修复生产验收已补，追加[行情热查询/重试](issues/2026-12-06-grid-collector-hot-queries.md)发布验收已补，未重跑全库巡检。

> 2026-11-28 本任务增量复核：[统一修复归档边界](./decisions/Binance_quantitative_trading-20261128-release-acceptance-archive-boundary.md)／[最新报告](../reports/unified-production-archive-readiness-2026-11-28.md)。原工程交付完成，后继组合及历史／自然周期验收保留；不把旧时点通过报告当作当前全量验收。

最后巡检: 2026-10-15（2026-10-13 完成冷启动初始化 + 5 条样例 + 第一批 11 条放下时复核 + 第二批 8 条扩充；2026-10-14 新增 1 条诊断沉淀；2026-10-15 新增 5 issue + 2 decision 并入索引。2026-10-14/15 两次均为增量补充，未重跑全量巡检，孤立/引用链分析沿用 2026-10-13 结论；2026-10-15 另对 ghost-entry-record-mutex / entry-terminal-state-hookpoint 两条做增量补齐（BNB/SOL 续报，提交 `8071f06`，条目统计不变）；2026-10-15 另对 hrs-pnl-double-count / hrs-third-close-path-missing-summary / dashboard-pnl-caliber-map 三条做增量更新（`hrs_pnl_governance` /finish 归档：D 段上线 Run #71-73 + 生产回填 −52.91988 定案），条目统计不变；2026-10-15 另新增 1 条 issue（income-history-silent-empty-non-unified，源自 C1/D1 只读采集交付）并对 deploy-yml-init-scripts-unsynced 补记同类边界场景，条目 +1；2026-10-15 另因「看板资金基数 / 最大回撤口径修复」B 段文档债更新，新增 1 条 decision（segmented-drawdown-caliber，**取代** 20261009-max-drawdown-caliber，后者状态转「已替代」）并对 allocation-return-denominator-zero 补注「看板口径升级」、monthly 月度资金分配需求文档升 v1.6，决策 +1）；2026-10-15 另因 C1/D1 消费方/生产者接线 + DDL 迁入 `init-scripts/`（R1/R2/R3）落地，对 2026-10-15 每日变更与 income-history issue 待复查口径做增量补充（**未新增知识条目**，条目统计不变）；2026-10-16 新增 1 issue + 1 decision（CI `deploy.yml` 并发策略缺陷修复 `ci_concurrency_queue_max_2026-10-16`，条目 +1/+1）并入索引，并对「CI 并发策略（`cancel-in-progress:false` + `queue:max`）」登记路径 ③（构建失败的 Run 其变更不被后继 Run diff 覆盖）为**待复查/知悉项**；同日另因「独立复审 R1–R6 六项修复收口（`strategy_remediation_R1-R6_2026-10-16`）」新增 **2 issue**（execution-facts-cursor-before-fact-silent-drop / execution-facts-same-ms-page-advance）+ **2 decision**（fact-before-cursor-transaction-boundary / hrs-shadow-signal-origin-not-substitute），条目 **+2/+2**（本轮为增量补充，未重跑全量巡检，孤立/引用链分析沿用 2026-10-13 结论）；2026-10-18 因「目的驱动型 AI Tuner MVP 阶段一（参数安全 + 90 天准备度审计）」收口，新增 **2 issue**（relative-path-wrong-root-silent-load-failure / db-api-hallucination-asyncpg-vs-wrapper），条目 **+2**（本轮为增量补充，未重跑全量巡检，孤立/引用链分析沿用 2026-10-13 结论）；2026-10-19 因「阶段二前置项① MTPCS 系信号持久化」落地（`shared/mtpc_signal_persistence.py` + `init-scripts/12-mtpc-signal-persistence.sql` + 审计侧 `readiness.effective_signal_statuses` 状态过滤），新增 **1 decision**（`mtpc-signal-persistence-dedup-and-status`）、每日变更 +1、**无新增 issue**；本轮为增量补充，未重跑全量巡检，孤立/引用链分析沿用 2026-10-13 结论；2026-10-19/20 因「XAUUSDT MTCPS 影子采集 + 本地回放链路」交付与两轮修复沉淀 **1 issue**（shadow-replay-flat-trailing-key-silent-default）+ **1 decision**（xau-replay-report-caliber-position-aggregation），**2026-10-20 修复轮**再新增 **1 issue**（shadow-replay-manifest-top-hash-verify-incomplete）并对既有 decision 补记「连续亏损状态机层口径」（幂等合并、未新增 decision），问题 **+1**（决策不变）（均为增量补充，未重跑全量巡检，孤立/引用链分析沿用 2026-10-13 结论）；2026-10-20 因「`mtcps-xau-shadow` 复用 btc-eth 镜像漏 COPY 兄弟包 `strategies/btc_eth_aggressive/` 致容器 `ModuleNotFoundError` crash-loop」修复（代码侧补齐 Dockerfile COPY + 静态守护测试，待重新部署验证），新增 **1 issue**（shadow-image-missing-aggr-copy-crashloop）、每日变更 +1、**无新增 decision**，问题 **+1**；同轮登记 1 条**知悉项**（镜像依赖与 CI diff 判定不一致，待独立评估）；**2026-10-20 另因**「`mtcps-xau-shadow` compose 宿主 bind mount 空目录遮蔽镜像内烘焙影子 profile 配置致 crash-loop」修复（compose 移除遮蔽挂载 `./strategies/btc_eth/shadow/config` + 新增静态守护测试 `tests/test_strategies/test_shadow_compose_config_mount.py`，待重新部署验证）——**与前述「缺 aggr COPY」并列的第二处独立根因**——新增 **1 issue**（shadow-compose-bind-mount-masks-image-config）、每日变更 +1、**无新增 decision**，问题 **+1**（本轮为增量补充，未重跑全量巡检，孤立/引用链分析沿用 2026-10-13 结论）

2026-10-27 增量补充（未重跑全量巡检）：补入 2026-10-26/27 已存在但尚未进索引的 2 条 issue，并因“MTPCS 黄金校准版（XAU）”新增 1 条 decision 与 2026-10-27 每日变更；孤立/引用链分析仍沿用 2026-10-13 结论。
2026-10-28 增量补充：容器日志跨重建保留任务新增 1 条 issue、1 条 decision 和 1 篇当日变更；仅核对本轮来源与链接，未重跑全库巡检。
2026-10-29 增量补充：新影子容器纳入现有日志保留决策，更新 issue 与 decision 的适用范围，新增当日变更；无新增 issue 或 decision，未重跑全库巡检。
2026-10-29 增量补充（第二次）：MTPCS 保护单精度与微仓腿 N/A 修复已是「已解决」状态（上游 `47af6c02` / `174de235` / `925d6693` 已合并，生产容器 `925d6693` 部署后观察 18 小时两类报错均为 0 次），新增 2 条 issue + 1 条 decision，并在当日变更中合并同一任务段落；合计问题 +2、决策 +1，变更日志文件数不变；未重跑全库巡检，孤立/引用链分析沿用 2026-10-13 结论。
2026-11-02 增量补充：激进策略旧仓恢复与 ETH 反向开仓事故新增 2 条 issue、1 条安全退出 decision 和 1 篇当日变更；已核对本轮证据与链接，未重跑全库巡检，SOL/XRP 到期实盘退出和新仓重启恢复仍待复查。
2026-11-02 AI Tuner 增量归档：新旧提示词契约冲突、可选持仓上限路径误写两条独立 issue 已修复并部署；新增长期问题条目 2，沿用当日变更文件，业务任务实跑仍待验证。未重跑全库巡检。
2026-11-03 激进策略旧仓续报：SOL 部分已实现盈亏致归属查询漏仓，新增 1 条 issue；修复上线后生产日志确认归属兜底运行，SOL/XRP 均提前归零，残余交易所与数据库 OPEN 条件单清零。新增 1 篇当日变更，未重跑全库巡检；新仓自然重启恢复仍待观察。
2026-11-11 增量补充：新增 1 条看板修复未闭合问题，记录绩效指标缺失及自动归属任务证据冲突；未重跑全库巡检。
2026-11-27 增量补充：归属证据摘要稳定性修复新增 1 issue、1 篇当日记录；本轮核对来源与链接，未重跑全库巡检。
2026-11-28 增量复查：经典账户切换补入收口报告及当日变更；HRS/AI 后续验收已更新先前“仍冻结”状态。PM 原始权益和 12 月自然分配仍待验收；生产容量与发布状态见当日续报。本轮未重跑知识库全量巡检。
2026-11-28 后继整合移交：新增 HRS 两项修复、利润提醒双锚点缺口的知识条目，并将 9,696 项回归、23/23 发布及自然 XAU 事件验收纳入[统一接手清单](../reports/binance-open-items-handoff-2026-11-28.md)。本次只复核新增来源与交叉链接，未重跑全库巡检。
2026-11-28 09:24 增量盘点：上述清单两表 14 行去重／拆分后为 [12 项独立待办](../reports/binance-open-items-progress-2026-11-28.md)。现场只读复核已纠正网格、新币、AI、年度看板和磁盘的旧时点表述；未将自然周期或缺失原始历史标为完成。
2026-11-28 缩量试跑归档补充：新增逐信号与权益证据决策、HRS 旧影子队列覆盖正式信号问题各一条。后续状态见[统一接手清单](../reports/binance-open-items-handoff-2026-11-28.md)。本轮核验新增条目与来源。
2026-11-28 本对话知识筛选：补入 1 条历史导出口径 issue 与 1 条人工归属证据分层 decision；只核对已存档报告和代码，不重跑生产查询或全库巡检。
条目统计: 问题 89 / 决策 33 / 变更日志累计 23（2026-12-31 按 `docs/knowledge/` 目录实数重算：登记本轮 +1 问题 / +1 决策 / +1 变更日志后 issues 89、decisions 33、changelog 23；登记前目录实数为 88 / 32 / 22，此前该行记录的 88 / 26 / 18 与目录实数不符，本次以实数更正，历史增量口径仍见下方说明）

## 历史巡检状态汇总（原增量口径，非当前全库状态）
| 状态   | 数量 | 判定规则              |
|--------|------|-----------------------|
| 正常   | 20   | 本次检查未发现需复查项，不代表重新验证全部结论（增量口径：问题 51 − 待复查清单 31） |
| 待复查 | 31   | 存在证据缺口、相关代码变化或后续跟踪项等复查提示（= 待复查清单未勾选数，增量补充后实际） |
| 孤立   | 8    | 无其他知识正文条目引用；索引入口不算入链，仅作提示（沿用 2026-10-13 全量链分析；本轮未重跑，未含 2026-10-15 及之后新增条目） |

> 上表保留合并前的历史增量口径；其 51／17 和未勾选 31 项不能当作当前总数。当前文件数为问题 56、决策 21、变更日志 14。孤立数仍沿用 2026-10-13 全量链分析，本轮未重跑。当前接手事项以[统一清单](../reports/binance-open-items-handoff-2026-11-28.md)为准。

> 冷启动说明：5 条黄金样例的「审查」字段原均为「待审查」（仅表是否核对来源与表述，与状态互不混用）。2026-10-13 code-document-curator 完成首次放下时复核，5 条均已转「已审查」（其中 grid-min-quantity-unit 经「必要证据摘要」修正后转正）。
>
> 扩充说明（2026-10-13，第一批）：从近 30 天 handoff/review/commit 提炼 11 条（9 issue + 2 decision），覆盖资金限额/共享账户归属、new_coin 状态恢复与对账、grid 实时行情与部署、hrs DB 一致性、grid 保证金引导与组合熔断等主题。同日 code-document-curator 完成放下时复核：11 条来源逐条核对通过，全部转「已审查」；其中 grid-margin-five-factor-guide 的 commit 引用经**更正**（部署确认报告误记 `8f882bf`，实为当时 HEAD 快照；该文件实际于 `75f1735` 首次入库）。
>
> 扩充说明（2026-10-13，第二批）：同批继续提炼 8 条 issue，覆盖 09-21 月度分配（PnL 采集恒 0 / 首月 fallback 口径 / HRS 收益率失真）与佣金回填（总佣金恒 0 / 符号错误）、10-01 new_coin 增量补挂与 deploy.yml init-scripts 同步、10-13 分配收益率分母置 0。新增条目「审查」均为「待审查」。同日 code-document-curator 完成放下时复核：8 条来源逐条核对通过，全部转「已审查」；其中两处更正——09-21 月度分配两条的单测口径归属（按存档名明确：monthly 记 19 条 / 姊妹存档记 14/14），以及 09-21 分配三条「未提交」补记「首次入库 commit `3e17962`（2026-09-24）」。
>
> 扩充说明（2026-10-15）：新增 5 条 issue（ghost-entry-record-mutex / newcoin-stoploss-entry-time-type / newcoin-db-strategy-name-mismatch / newcoin-legacy-test-debt / aware-naive-timezone-defect-family）与 2 条 decision（entry-terminal-state-hookpoint / naive-timestamp-beijing-convention），源自 2026-10-14~15 的「幽灵入场互斥（ghost_entry_mutex_fix_2026-10-14）」与「new_coin executed_at 时区修复（newcoin_executed_at_timezone_2026-10-15）」两条在途任务及其**发布后复查**。新增条目「审查」均为「待审查」，待 code-document-curator 放下时复核。
>
> 扩充说明（2026-10-15，C1/D1 只读采集交付）：新增 1 条 issue（income-history-silent-empty-non-unified）——源自 `c1_d1_evidence_contract_2026-10-15` 交付的 D1 采集脚本（`scripts/export_execution_facts.py`）暴露的 ×1 已知风险：非统一账户客户端 `get_income_history` 静默返回 `[]`，采集侧无法区分「真无收入」与「被拦截」；同批对既有条目 deploy-yml-init-scripts-unsynced **补记同类边界场景**（本轮 SQL 有意放 `migrations/` 不 apply）。新增条目「审查」为「待审查」。
>
> 「审查」与「状态」是两个独立轴：审查=是否核对来源，状态=问题是否解决/决策是否生效。

## 问题模式库
| ID | 标题 | 标签 | 日期 | 状态 |
|----|------|------|------|------|
| [Binance_quantitative_trading-20261231-grid-drawdown-lock-no-recovery-path](./issues/Binance_quantitative_trading-20261231-grid-drawdown-lock-no-recovery-path.md) | 网格回撤锁进入无恢复路径：等待分支挡住用户流 + 全表历史峰值永久锁死 | bug,grid,回撤锁,risk_cycle,用户流,历史峰值,fail-closed,schema迁移 | 2026-12-31 | 已部署（schema 6 已迁移），生产未触发解锁、无样本 |
| [Binance_quantitative_trading-20261210-hrs-entry-protocol-host-reboot-permanent-block](./issues/Binance_quantitative_trading-20261210-hrs-entry-protocol-host-reboot-permanent-block.md) | 主机重启致 host_boot_id/daemon_epoch 失效，HRS 入场协议永久 BLOCKED_DATA | bug,HRS,入场协议,fail-closed,主机重启,rearm,证书 | 2026-12-10 | 已实现（154 passed），未部署、未 push |
| [Binance_quantitative_trading-20261209-hrs-entry-snapshot-jsonb-agg-oom](./issues/Binance_quantitative_trading-20261209-hrs-entry-snapshot-jsonb-agg-oom.md) | HRS 入场协议快照用 jsonb_agg 无界物化整表致 postgres 被 oom-killer 击杀 | bug,HRS,入场协议,PostgreSQL,内存,OOM,jsonb_agg,COPY | 2026-12-09 | 已实现（267 passed + PG16 端到端），未部署 |
| [Binance_quantitative_trading-20261209-hrs-history-budget-alert-governance](./issues/Binance_quantitative_trading-20261209-hrs-history-budget-alert-governance.md) | HRS 权益刷新每轮全量重读历史触发 IP 权重限流与本地预算 -1003 告警噪声（A/B/C 治理） | HRS,历史读取预算,IP限流,-1003,覆盖证明,重签 | 2026-12-09 | 已实现（84 passed / 75 skipped），未部署 |
| [Binance_quantitative_trading-20261209-income-attribution-pinned-release-blocker](./issues/Binance_quantitative_trading-20261209-income-attribution-pinned-release-blocker.md) | 部署固定发布步骤 income-attribution 失败导致 deploy job 恒红 | 部署,CI,income-attribution,账户切换,审计 | 2026-12-09 | 已修复并上线验证（Run 48215938455 全绿） |
| [Binance_quantitative_trading-20261209-ai-tuner-alert-noise-nightly-exit](./issues/Binance_quantitative_trading-20261209-ai-tuner-alert-noise-nightly-exit.md) | ai-tuner 两类告警噪音：遗留 PM 游标致切点前成交反复告警 + 本地预算让路被当可重试错误记 error | bug,ai_tuner,告警分级,游标口径,重试语义,对账 | 2026-12-09 | 已修复并发布（deploy job 受既有 income-attribution 步骤影响，代码已落地） |
| [Binance_quantitative_trading-20261209-execution-facts-heartbeat-false-positive](./issues/Binance_quantitative_trading-20261209-execution-facts-heartbeat-false-positive.md) | execution-facts 采集器健康心跳被巡检误判为 error | 巡检,日志分级,误报,ai_tuner | 2026-12-09 | 已修复并发布（Run 48199684771），deploy job 因既有步骤红 |
| [Binance_quantitative_trading-20261128-hrs-shadow-overwrote-standard-signal](./issues/Binance_quantitative_trading-20261128-hrs-shadow-overwrote-standard-signal.md) | HRS 同币同向半 EMM 在旧执行队列覆盖正式信号 | HRS,半 EMM,信号终态 | 2026-11-28 | 已修复并发布 |
| [Binance_quantitative_trading-20261128-derived-attribution-export-omission](./issues/Binance_quantitative_trading-20261128-derived-attribution-export-omission.md) | 待认领清单漏读派生归属层，误列已归属收入 | 账本,归属,报表口径,导出 | 2026-11-28 | 已解决 |
| [Binance_quantitative_trading-20261128-profit-reminder-cutover-anchors-missing](./issues/Binance_quantitative_trading-20261128-profit-reminder-cutover-anchors-missing.md) | 利润提取提醒缺少 PM 期末和 Classic 期初真实双锚点 | 历史证据,AI,利润提醒 | 2026-11-28 | 报错已修，建议功能待凭据 |
| [Binance_quantitative_trading-20261128-hrs-midnight-parent-version](./issues/Binance_quantitative_trading-20261128-hrs-midnight-parent-version.md) | HRS 跨午夜补证父版本和账本提交顺序 | HRS,账本,并发 | 2026-11-28 | 已修复并发布，自然样本待验 |
| [Binance_quantitative_trading-20261128-hrs-live-gap-symbol-scope](./issues/Binance_quantitative_trading-20261128-hrs-live-gap-symbol-scope.md) | HRS 补证范围误包含其他策略成交币种 | HRS,归属,补证 | 2026-11-28 | 已修复并发布 |
| [Binance_quantitative_trading-20261127-xau-empty-commit-run-reuse](./issues/Binance_quantitative_trading-20261127-xau-empty-commit-run-reuse.md) | SHA-only 构建导致 XAU 事件版本为空并跨版本复用 run | bug,XAU,归因,版本证据 | 2026-11-27 | 已解决；八周观察另列 |
| [Binance_quantitative_trading-20261127-recovery-digest-collector-metadata](./issues/Binance_quantitative_trading-20261127-recovery-digest-collector-metadata.md) | 采集元数据导致归属凭据摘要不稳定 | accounting,幂等 | 2026-11-27 | 固定模块维护验证通过；统一镜像已发布 |
| [Binance_quantitative_trading-20261111-dashboard-closure-gaps](./issues/Binance_quantitative_trading-20261111-dashboard-closure-gaps.md) | 交易所口径看板及 Classic 分段已验收，PM 尾段和年度历史证据仍缺 | bug,dashboard,收益口径,绩效指标,自动归属,证据冲突 | 2026-11-11 | 月度与分段已验收，历史缺口待复查 |
| Binance_quantitative_trading-20261103-partial-pnl-masks-legacy-owner | 部分止盈写入入场记录 realized_pnl 后，未平旧仓归属查询返回空 | bug,btc_eth_aggressive,持仓归属,资金限额,部分平仓,旧仓 | 2026-11-03 | 已解决 |
| Binance_quantitative_trading-20261102-ai-tuner-legacy-prompt-contract-mismatch | 旧契约策略收到新信封提示词，网格调优缺 reasons 和 summary | bug,ai_tuner,grid,LLM,prompt,契约不一致 | 2026-11-02 | 已修复并部署，待周度任务实跑验证 |
| Binance_quantitative_trading-20261102-ai-tuner-optional-position-cap-path | 无 position_sizing 的策略被写入持仓比例路径，部分写入误报成功 | bug,ai_tuner,月度分配,配置路径,部分写入 | 2026-11-02 | 已修复并部署，待资金分配任务实跑验证 |
| Binance_quantitative_trading-20261102-aggr-legacy-position-recovery | 激进策略重启后旧仓未接管且新仓退出元数据只写不读 | bug,btc_eth_aggressive,重启恢复,资金限额,持仓归属,保护单 | 2026-11-02 | 待复查 |
| Binance_quantitative_trading-20261102-aggr-opposite-entry-nets-legacy-lot | 激进策略内存漏仓时反向新单抵消交易所旧仓 | bug,btc_eth_aggressive,共享净额账户,开仓,资金安全,ETHUSDT | 2026-11-02 | 待复查 |
| Binance_quantitative_trading-20261029-micro-leg-zero-protection-replenish-exhausted | 微仓比例腿取整为 0 致 TP1 始终挂不出，保护补挂耗尽并告警 missing=["TP1"] | bug,保护单,微仓,精度,btc_eth_aggressive,补挂,高优先级 | 2026-10-29 | 已解决 |
| Binance_quantitative_trading-20261029-precision-key-camelcase-silent-fallback | 精度键名驼峰/下划线不一致致静默兜底，BNBUSDT 下单被交易所拒 -4003 | bug,精度,btc_eth,btc_eth_aggressive,保护单,静默失效,高优先级 | 2026-10-29 | 已解决 |
| Binance_quantitative_trading-20261028-container-json-logs-lost-on-recreate | 容器重建后旧 json-file 日志无法查询 | 部署,Docker,日志,可观测性 | 2026-10-28 | 已解决 |
| Binance_quantitative_trading-20261027-hrs-schema-bootstrap-single-try-skip | HRS 建表链路单 try 包裹致首条 DDL 失败跳过后续；universe 快照 SQL 注释被校验拦截 | bug,静默失效,hrs,数据库权限,DDL迁移,ai_tuner,SQL校验 | 2026-10-27 | 待复查 |
| Binance_quantitative_trading-20261026-bnb-false-mutex-terminal-mark-missing-realized-pnl | 终态标记 SQL 缺 realized_pnl IS NULL 致平仓单被标 CLOSED、入场记录残留 NEW | bug,持仓归属,互斥,trade_records,终态标记,全策略 | 2026-10-26 | 待复查 |
| Binance_quantitative_trading-20261020-shadow-compose-bind-mount-masks-image-config | compose 宿主 bind mount 空目录遮蔽镜像内烘焙的影子 profile 配置致 crash-loop | bug,部署,docker-compose,bind-mount,mtcps-xau-shadow,影子,配置遮蔽,crash-loop | 2026-10-20 | 待复查 |
| Binance_quantitative_trading-20261020-shadow-image-missing-aggr-copy-crashloop | 复用 btc-eth 镜像漏 COPY 兄弟包目录致影子容器 ModuleNotFoundError crash-loop | bug,部署,镜像,mtcps-xau-shadow,影子,依赖缺失,crash-loop | 2026-10-20 | 待复查 |
| Binance_quantitative_trading-20261019-shadow-replay-manifest-top-hash-verify-incomplete | 回放快照顶层哈希（manifest.sha256）验证不完整——仅逐文件比对、未重算组合哈希，可被同步篡改绕过 | bug,回放,XAU影子,数据完整性,fail-closed,快照哈希 | 2026-10-19 | 已解决 |
| Binance_quantitative_trading-20261019-shadow-replay-flat-trailing-key-silent-default | 回放引擎移动止损读扁平键（非生产嵌套路径）致退出规则静默取默认值 | bug,回放,XAU影子,配置路径,静默取默认,退出规则 | 2026-10-19 | 待复查 |
| Binance_quantitative_trading-20261018-relative-path-wrong-root-silent-load-failure | 仓库根相对路径用错基准目录（ai_tuner/ 而非仓库根）+ 吞异常，致 manifest/策略配置静默加载失败 | 配置,路径口径,ai_tuner,静默失效,部署,高优先级 | 2026-10-18 | 已解决 |
| Binance_quantitative_trading-20261018-db-api-hallucination-asyncpg-vs-wrapper | 审计只读查询误用 asyncpg 原生 API 名（fetch/fetchrow/fetchval/close），项目 DatabaseManager 仅暴露 fetch_one/fetch_all/disconnect | 数据库,API幻觉,ai_tuner,只读审计,静默失效 | 2026-10-18 | 已解决 |
| Binance_quantitative_trading-20261016-ci-concurrency-cancelled-tearing-and-pending-drop | deploy 并发策略致撕裂镜像集与 pending Run 变更静默丢失 | 配置,部署,CI,GitHub Actions,并发 | 2026-10-16 | 已解决 |
| Binance_quantitative_trading-20261016-execution-facts-cursor-before-fact-silent-drop | 采集游标先于事实落库且写失败被吞，重试后永久漏掉较早成交记录 | bug,静默失效,数据采集,execution_facts,游标,事务边界,高优先级 | 2026-10-16 | 已解决 |
| Binance_quantitative_trading-20261016-execution-facts-same-ms-page-advance | 同毫秒多笔成交/收入超过一页时无法续传，分页卡死在同一时间起点 | bug,数据采集,execution_facts,分页,同毫秒,fromId,高优先级 | 2026-10-16 | 已解决 |
| Binance_quantitative_trading-20261015-income-history-silent-empty-non-unified | get_income_history 非统一账户静默返回 []，调用方无法区分「真无收入」与「被拦截」 | 静默失效,binance_api,统一账户,income,数据采集 | 2026-10-15 | 待复查 |
| Binance_quantitative_trading-20261015-newcoin-db-strategy-name-mismatch | new_coin 平仓/复盘查询用错策略名（db_strategy_name 缺失默认「新币做空策略」）致 3 条静默失效链路 | bug,new_coin,trade_records,策略名不一致,配置缺失,静默空转,高优先级 | 2026-10-15 | 待复查 |
| Binance_quantitative_trading-20261015-newcoin-stoploss-entry-time-type | new_coin 止损打标 entry_time 类型不符（str 传入 datetime 形参）致 AttributeError 被吞、持仓残留 + consecutive_losses 虚增 | bug,new_coin,止损打标,类型不符,静默吞异常,高优先级 | 2026-10-15 | 待复查 |
| Binance_quantitative_trading-20261015-aware-naive-timezone-defect-family | aware/naive 时区缺陷族（范围外）：60 秒守卫静默失效 / 周报窗口漏计北京周一 00:00-08:00 / btc_eth aware 窗口查无时区列 + BEIJING_TZ 重复定义 | bug,new_coin,btc_eth,时区,aware/naive,静默吞异常,重复定义 | 2026-10-15 | 待复查 |
| Binance_quantitative_trading-20261015-ghost-entry-record-mutex | 幽灵 NEW 入场记录 + 归属名不一致致跨策略开仓误拦（SNPSUSDT 案例） | bug,持仓归属,互斥,trade_records,全策略 | 2026-10-15 | 已解决 |
| Binance_quantitative_trading-20261015-newcoin-legacy-test-debt | new_coin 既有测试 25 项长期失败（测试债）：MagicMock fixture 被 await + 3 处陈旧断言 | 测试债,new_coin,测试,AsyncMock,断言脱节 | 2026-10-15 | 待复查 |
| Binance_quantitative_trading-20261014-hrs-third-close-path-missing-summary | HRS 第三平仓路径（时间止损/移动止盈）结构漏写 PNL_SUMMARY 汇总 | bug,hrs,盈亏口径,写入层 | 2026-10-14 | 已解决（已部署上线验证通过 Run #71-73 + 生产回填 −52.91988） |
| Binance_quantitative_trading-20261014-adhoc-sql-guess-columns | 临时 psql 会话猜列名/窗口函数误用，postgres 日志报 5 条 ERROR（非生产缺陷） | 运维,postgres,ad-hoc SQL,窗口函数,日志排查 | 2026-10-14 | 已解决（无需代码修复） |
| Binance_quantitative_trading-20261013-hrs-pnl-double-count | HRS 盈亏双重记账，混合求和致亏损虚增 13 倍 | bug,hrs,盈亏口径,防双计,dashboard,ai_tuner | 2026-10-13 | 已解决（统计层+写入层已部署上线验证 Run #71-73；生产回填已执行 −52.91988） |
| Binance_quantitative_trading-20261013-grid-feed-silent-unhealthy | 币安 @aggTrade 停推叠加未捕获 TimeoutError 致 feed 静默假健康 | bug,实时行情,可观测性 | 2026-10-13 | 已解决 |
| Binance_quantitative_trading-20261013-grid-feed-queue-drop-latest | 队列溢出丢弃最新数据致采样取滞后价 | bug,实时行情,队列 | 2026-10-13 | 已解决 |
| Binance_quantitative_trading-20261013-allocation-return-denominator-zero | 月度分配收益率分母取 0 被静默置 0 | bug,ai_tuner,分母口径 | 2026-10-13 | 已解决 |
| Binance_quantitative_trading-20261010-grid-min-quantity-unit | 网格 min_quantity 单位错误导致资本可行性提醒全线误报 | bug,grid,单位换算 | 2026-10-10 | 已解决 |
| Binance_quantitative_trading-20261010-grid-profit-infeasible-copy | PROFIT 不可行分支把「利润率不达标」误述为「资金不足」 | bug,grid,文案 | 2026-10-10 | 已解决 |
| Binance_quantitative_trading-20261009-capital-allocation-month-offset | 月度资金分配「记录月份错位」导致 10 月限额落空 | bug,ai_tuner,月份口径 | 2026-10-09 | 已解决 |
| Binance_quantitative_trading-20261009-schema-migrate-before-up | DB schema 迁移晚于 docker up -d 致容器 crash-loop 且出口永久停用 | bug,部署,运维 | 2026-10-09 | 已解决 |
| Binance_quantitative_trading-20261009-hrs-cancel-not-persisted | 撤单只清内存未回写 DB 致 OPEN 残留被当假孤儿反复清理 | bug,hrs,DB一致性 | 2026-10-09 | 已解决 |
| Binance_quantitative_trading-20261001-newcoin-zombie-reconcile | 幽灵 open 对账须 fail-closed；kline 表存在性硬编码成死代码 | bug,new_coin,对账 | 2026-10-01 | 已解决 |
| Binance_quantitative_trading-20261001-newcoin-incremental-replenish-sl-gap | new_coin 全量重建补挂产生 SL 空窗（改为增量补挂） | bug,new_coin,资金安全 | 2026-10-01 | 已解决 |
| Binance_quantitative_trading-20261001-deploy-yml-init-scripts-unsynced | deploy.yml 未同步 init-scripts 致新表迁移失效 | 配置,部署,postgres | 2026-10-01 | 已解决 |
| Binance_quantitative_trading-20260927-newcoin-atr-loss-on-restart | 重启后 ATR 丢失致阈值退 0 立即误平 | bug,new_coin,状态恢复 | 2026-09-27 | 已解决 |
| Binance_quantitative_trading-20260922-shared-account-position-ownership | 共享 PM 账户持仓按币种而非归属过滤致互挂保护单/误平 | bug,mtpcs,持仓归属 | 2026-09-22 | 待复查 |
| Binance_quantitative_trading-20260921-pm-positionrisk-no-isolation | PM 账户 positionRisk 无策略隔离致占用虚增与越权管理他策略仓位 | bug,资金限额,PM账户 | 2026-09-21 | 已解决 |
| Binance_quantitative_trading-20260921-allocation-pnl-collect-always-zero | 月度分配 PnL 采集恒 0 致排名失效（落库名映射缺失 + SQL 不支持数组） | bug,ai_tuner,PnL采集 | 2026-09-21 | 已解决 |
| Binance_quantitative_trading-20260921-allocation-first-month-fallback-caliber | 月度分配首月 fallback 误用 allocatable_amount 致口径错误 | bug,ai_tuner,首月口径 | 2026-09-21 | 已解决 |
| Binance_quantitative_trading-20260921-hrs-monthly-return-distortion | HRS 月度收益率 -185.55% 失真（分母取月初 open_margin） | bug,ai_tuner,收益率口径 | 2026-09-21 | 待复查 |
| Binance_quantitative_trading-20260921-dashboard-commission-always-zero | dashboard 总佣金恒 0（commission 仅存在于 userTrades） | bug,dashboard,佣金 | 2026-09-21 | 已解决 |
| Binance_quantitative_trading-20260921-commission-backfill-sign-error | 佣金回填符号错误（无符号 commission 被写成正值，口径应为负值） | bug,佣金,口径 | 2026-09-21 | 已解决 |
| Binance_quantitative_trading-20260915-newcoin-target2-never-marked | target2_reached 从未被标记致移动止损整条链路永不生效 | bug,移动止损,止盈检测 | 2026-09-15 | 已解决 |

## 决策记录
| ID | 标题 | 日期 | 状态 | 替代入口 |
|----|------|------|------|----------|
| [Binance_quantitative_trading-20261231-grid-risk-cycle-auto-unlock](./decisions/Binance_quantitative_trading-20261231-grid-risk-cycle-auto-unlock.md) | 网格回撤锁改为风险周期解锁：仅纯 drawdown 锁自动开新周期（schema 6 `risk_cycle`），峰值口径周期化、日基线不重置、cutoff 只放行触发信号 | 2026-12-31 | 已采纳并部署（schema 6 已迁移；生产未触发自动解锁） | — |
| [Binance_quantitative_trading-20261210-hrs-entry-protocol-rearm-four-layer-defense](./decisions/Binance_quantitative_trading-20261210-hrs-entry-protocol-rearm-four-layer-defense.md) | HRS 入场协议 rearm 采用「显式授权 + 审计证据 + 链自洽 + 其余证明不放松」四层防线（第五层受控删除证据已扩展为 successor + publisher + DB 触发器三层一致） | 2026-12-10 | 已采纳（已实现 154 passed，未部署） | — |
| [Binance_quantitative_trading-20261209-copy-stream-snapshot-csv-format](./decisions/Binance_quantitative_trading-20261209-copy-stream-snapshot-csv-format.md) | HRS 快照改用 fence 外单语句 COPY 流式：CSV 防二次转义 + UNION ALL 分支加括号 | 2026-12-09 | 已采纳（已实现，未部署） | — |
| [Binance_quantitative_trading-20261209-income-attribution-timer-binding-release-gate](./decisions/Binance_quantitative_trading-20261209-income-attribution-timer-binding-release-gate.md) | 收益归属定时器的镜像绑定与切换期审计交由专用 income-attribution 发布，日常 full 不再重放 | 2026-12-09 | 已采纳并上线验证 | — |
| [Binance_quantitative_trading-20261209-hrs-ledger-start-vs-collection-start](./decisions/Binance_quantitative_trading-20261209-hrs-ledger-start-vs-collection-start.md) | HRS 账本起点与 API 采集起点解耦，复用历史以游标覆盖证明 fail-closed；游标单写者（PM 例外） | 2026-12-09 | 已采纳（已实现，未部署） | — |
| [Binance_quantitative_trading-20261209-local-budget-yield-retryable-false](./decisions/Binance_quantitative_trading-20261209-local-budget-yield-retryable-false.md) | 本地主动让路异常继承 BinanceAPIError 并声明 retryable=False，重试装饰器按属性跳过重试 | 2026-12-09 | 已采纳 | — |
| [Binance_quantitative_trading-20261128-trial-evidence-provenance](./decisions/Binance_quantitative_trading-20261128-trial-evidence-provenance.md) | 缩量试跑按交易证据与权益来源分层验收 | 2026-11-28 | 已采纳 | [统一接手清单](../reports/binance-open-items-handoff-2026-11-28.md) |
| [Binance_quantitative_trading-20261128-owner-attestation-provenance](./decisions/Binance_quantitative_trading-20261128-owner-attestation-provenance.md) | 人工策略归属按账户所有者声明留痕并区分独立证明 | 2026-11-28 | 已采纳 | [历史收入复核记录](../reports/historical-income-owner-confirmation-2026-11-20.md) |
| [Binance_quantitative_trading-20261128-release-acceptance-archive-boundary](./decisions/Binance_quantitative_trading-20261128-release-acceptance-archive-boundary.md) | 生产工程验收、自然周期与历史证据分别归档 | 2026-11-28 | 已采纳；接手清单持续跟踪 | [统一接手清单](../reports/binance-open-items-handoff-2026-11-28.md) |
| Binance_quantitative_trading-20261127-bounded-history-acceptance | 经典账户有限历史容缺、HRS 连续账本与既有上限下 AI 自动分配 | 2026-11-27 | 已实施 | docs/reports/historical-evidence-recovery-2026-11-27.md |
| Binance_quantitative_trading-20261102-untracked-position-safe-exit | 原始 ATR 丢失的未接管旧仓保留交易所保护并按真实成交时间退出 | 2026-11-02 | 已采纳 | — |
| Binance_quantitative_trading-20261029-micro-leg-not-placeable-na-caliber | 微仓比例腿数量取整为 0 时按 N/A 处理，不补足最小下单量 | 2026-10-29 | 已采纳 | — |
| Binance_quantitative_trading-20261028-journald-container-log-retention | 本项目容器 stdout 使用宿主机 journald 跨重建保留 | 2026-10-28 | 已采纳 | — |
| Binance_quantitative_trading-20261027-xau-calibrated-shadow-isolation | XAU ATR 校准采用独立影子实例与独立八周观察窗口 | 2026-10-27 | 已采纳 | — |
| Binance_quantitative_trading-20261019-mtpc-signal-persistence-dedup-and-status | MTPCS 系信号持久化：dedup_key 小时粒度幂等 + 仅 cancelled→executed 单向升级 + 有效信号按策略声明 status 过滤 | 2026-10-19 | 已采纳 | — |
| Binance_quantitative_trading-20261019-xau-replay-report-caliber-position-aggregation | XAU 影子回放报告评估口径——仓位生命周期聚合净 pnl + 盯市回撤 + trailing 历史峰值浮盈 | 2026-10-19 | 已采纳 | — |
| Binance_quantitative_trading-20261016-ci-concurrency-cancel-false-queue-max | CI 并发组采用 cancel-in-progress:false + queue:max，方案 D（持久化 last-deployed sha）评估为可选 | 2026-10-16 | 已采纳 | — |
| Binance_quantitative_trading-20261016-fact-before-cursor-transaction-boundary | 幂等采集采用「先事实后游标」事务边界：事实落库确认成功才推进游标，失败上抛为不完整 | 2026-10-16 | 已采纳 | — |
| Binance_quantitative_trading-20261016-hrs-shadow-signal-origin-not-substitute | HRS 影子信号不得替代生产信号：主结果恒 standard，EMM/半EMM 与空池 LV-RM 仅作 shadow（signal_origin 区分） | 2026-10-16 | 已采纳 | — |
| Binance_quantitative_trading-20261015-segmented-drawdown-caliber | 看板最大回撤改为「资金段」分段口径（segmented-v1，取代 20261009-max-drawdown-caliber） | 2026-10-15 | 已采纳 | — |
| Binance_quantitative_trading-20261015-entry-terminal-state-hookpoint | 入场记录终态标记挂钩点选在 release_claim(position_closed) 而非 update_realized_pnl | 2026-10-15 | 已采纳 | — |
| Binance_quantitative_trading-20261015-naive-timestamp-beijing-convention | 无时区 TIMESTAMP 列的 datetime 参数必须归一为 naive 北京时间（入口统一 _entry_time_to_naive_beijing） | 2026-10-15 | 已采纳 | — |
| Binance_quantitative_trading-20261013-dashboard-pnl-caliber-map | 看板盈亏三口径设计确认（本期净盈亏=净值差法，总盈亏=全历史已实现+浮动） | 2026-10-13 | 已采纳 | — |
| Binance_quantitative_trading-20261010-grid-capital-floor-reverted | 作废 be0a71a「资本下限抬升」机制，恢复诚实单位口径 | 2026-10-10 | 已采纳 | — |
| Binance_quantitative_trading-20261009-max-drawdown-caliber | 看板最大回撤统一为「资金基数 + 累计已实现盈亏」口径 | 2026-10-09 | 已替代 | [→ 20261015-segmented-drawdown-caliber](./decisions/Binance_quantitative_trading-20261015-segmented-drawdown-caliber.md) |
| Binance_quantitative_trading-20260921-market-circuit-breaker | 组合级 1h 等权双向熔断（二期补 12h 累计维度） | 2026-09-21 | 已采纳 | — |
| Binance_quantitative_trading-20260917-grid-margin-five-factor-guide | 网格保证金由静态值改为五因子动态引导（BTC 独立检测器） | 2026-09-17 | 已采纳 | — |

## 每日变更（近 30 天）

- [2026-11-28](./changelog/2026-11-28.md)：经典账户切换增量收口复查、当前 HRS/AI 状态及仍未完成的容量和自然周期验收。
- [2026-11-27](./changelog/2026-11-27.md)：生产账本对账、资金费归属补记和稳定摘要修复。

| 日期 | 变更数 | 摘要 |
|------|--------|------|
| 2026-12-31 | 1 | [grid_risk_cycle_unlock_2026-12-31] 网格回撤锁（`risk: drawdown_usdt`）获得受限恢复路径：账本升 schema 6（`risk_cycle` 表 + `equity_checkpoint.cycle_id`），峰值口径由全表历史峰值（`303.35221400`）改为当前周期峰值（新周期 `initial_peak=max(当前权益, 当日基线)`），旧周期证据只归档只读；`_waiting_for_operator` 放行纯回撤锁以启动 `stream_task`；新增原子原语 `unlock_risk_cycle`（归档 → 置 `FLAT` → 写 `risk_cycle_unlock_cutoff_ms` → 写审计，失败整笔回滚）与 `_maybe_auto_unlock_risk_cycle`（无 active epoch / 无挂单保护 / 旧轮次 CLOSED / 流就绪 / 读恢复 drain / 对账摘要与账户身份一致 / 锁后新鲜可执行且可行的信号 + K 线新鲜 / 日亏 < 15 USDT）。`GRID_AUTO_UNLOCK_RISK_CYCLE` 默认 `true`、`false` 为 kill switch、非法值启动报错；日亏基线不重置、83 条历史决策不重放、解锁成功发飞书通知且通知失败不回滚。本机 **740 passed / 1 skipped**（新增/补充 47 个用例）；**已部署**（`b6ea618b` → `deploy_id=00015002`，`d51a68e5` 禁用态补拉 grid 镜像 → `deploy_id=00015101`）；生产账本已迁移 `version=6`，但五组件仍禁用、`grid-executor` 未运行，账本仍 `LOCKED`、`risk_cycle` 0 行、无 cutoff，**未触发自动解锁、无样本**。详见[当日变更](./changelog/2026-12-31.md)。 |
| 2026-12-10 | 1 | [hrs_rearm_host_reboot_2026-12-10] HRS 入场协议主机重启 rearm 实现：successor 三分支 + 显式授权 + `rearm` 证据参与 `profile_hash`；publisher 共享 `validate_rearm_args` + `_check_rearm_consistency` 六层自洽；successor 受控删除证据（`--rearm-accept-deleted` + `container_absent` 仅认 `no such object`/`no such container` + `deleted_predecessors`）；第二批扩展为 successor + publisher（`_deleted_predecessors` + `_observe` 两条放行路径）+ DB 触发器（新增迁移，前驱无 `stopped` 三条件放行）三层一致，HRS 自动 claim generation 27 无需重启；更正上线序列（先应用 migration → `restart=no` → 停旧容器 → 等 `stopped` → `--force-recreate` 新容器 → 跑 successor → 观察）；本机 **154 passed**（DB 触发器测试需 `ENTRY_PROTOCOL_TEST_DSN` 本地不可执行），**未部署、未 push**，服务器现场值待确认。详见[当日变更](./changelog/2026-12-10.md)。 |
| 2026-11-27 | 1 | XAU 版本身份修复与受限发布审计包固化；见[当日变更](./changelog/2026-11-27.md)。 |
| 2026-11-03 | 1 | [aggr_legacy_recovery_2026-11-03] SOL 部分盈亏归属漏仓修复、CI Run #148 部署验收；SOL/XRP 提前减仓归零，残余交易所和数据库条件单清零。新仓自然重启恢复待观察。详见[当日变更](./changelog/2026-11-03.md)。 |
| 2026-11-02 | 2 | [aggr_legacy_recovery_2026-11-02] 激进策略旧仓恢复、看板上报、额度与时间退出核验，以及 ETH 反向开仓事故修复已合并主线并部署；SOL/XRP 到期实盘退出及新仓自然重启恢复待复查。详见[当日变更](./changelog/2026-11-02.md)；[ai_tuner_contract_and_allocation_2026-11-02] 网格旧契约提示词与月度分配可选持仓上限路径两项缺陷已部署，任务实跑待验证。 |
| 2026-10-29 | 2 | [container_log_retention_2026-10-29] 新影子服务 `mtcps-xau-calibrated-shadow` 先归档旧日志，再由 `74916f3` 单独切换至 journald；09:25 部署后 16/16 健康、16/16 驱动和当前日志均核验通过。[r05_r06_precision_and_na_legs_2026-10-29] 两处线上缺陷修复**已上线并观察 18 小时无复发**：精度键名驼峰/下划线不一致致静默兜底（`47af6c02`）、微仓比例腿取整为 0 致 TP1 补挂耗尽（`174de235` + `925d6693`）；生产容器 `trading_system-btc_eth_aggressive` 运行 `925d6693`，`DEPLOY_TIME=2026-10-29 07:38:27 UTC`、`DEPLOY_ID=00008101`，部署后 `[-4003] Quantity less than zero.` 0 次、`保护单补挂达上限仍未完整` 0 次；新增 issue 2 + decision 1。详见[当日变更](./changelog/2026-10-29.md)。 |
| 2026-10-28 | 1 | [container_log_retention_2026-10-27] 在 14:30 维护窗口内将余下 11 个服务分批切换至 journald，交易容器逐个处理、PostgreSQL 最后处理；`fe43e9e` 于 15:02 部署成功，15/15 健康且日志可查，86 份归档校验通过；新增 issue 1 + decision 1，14 天实际留存待观察。详见[当日变更](./changelog/2026-10-28.md)。 |
| 2026-10-27 | 3 | [xau_mtcps_calibrated_shadow_2026-10-27] “MTPCS 黄金校准版（XAU）”部署前实现收口：基于 MTCPS 原版且只校准 ATR，300 USDT 独立虚拟权益，每小时第 20 分运行；新增独立 container/instance/profile/run 标识、确定性 history bootstrap、不可变快照/manifest/YAML 哈希绑定和 Compose/CI 守护；2038 根有效 1h K 线生成 2025 个 ATR 样本，P25=`0.0016161930783960743`、P50=`0.3160363742979797`；原版/激进版观察期不重置，报告按同窗口比较；**未 push / 未部署 / 观察期未开始**；新增 decision 1 条。[schema-bootstrap-and-sql-comment_2026-10-27] 本日既有变更：HRS DDL 逐条失败隔离 + universe 快照 SQL 注释校验修复，补入 issue 索引。 |
| 2026-10-20 | 2 | [xau-mtcps-shadow-pilot_2026-10-19] 「`mtcps-xau-shadow` 复用 btc-eth 镜像漏 COPY 兄弟包致 crash-loop」修复：2026-10-19 部署 Run 全绿后新增容器反复重启（`docker ps` 见 `Restarting`、`docker logs` 见 `ModuleNotFoundError: No module named 'strategies.btc_eth_aggressive'`）；根因为 `strategies/btc_eth/shadow/collector.py:29` import 兄弟包 `strategies.btc_eth_aggressive.strategy.BTCEthStrategy`，而 `strategies/btc_eth/Dockerfile` 原先只 `COPY strategies/btc_eth/`、该镜像不含 aggr 目录；修复=新增 `COPY strategies/btc_eth_aggressive/ /app/strategies/btc_eth_aggressive/` + 新增静态守护测试 `tests/test_strategies/test_shadow_image_dependencies.py`（解析 Dockerfile COPY vs shadow import 顶层包，变异验证 FAIL→PASS）；文档同步 `.trae/rules/deployment.md` §2.5、部署指南、`CLAUDE.md`、系统架构设计 §6.2；**代码已修、待重新部署验证**；沉淀 issue 1（**无新增 decision**）；另登记 1 条知悉项（镜像依赖与 CI diff 判定不一致，待独立评估）；**同轮第二处独立根因**：`mtcps-xau-shadow` compose 宿主 bind mount 空目录遮蔽镜像内烘焙 profile 配置致「profile 配置文件不存在」crash-loop——服务器上宿主目录 `./strategies/btc_eth/shadow/config` 为空（Docker 为不存在的 bind 源自动创建空目录），空目录**遮蔽**镜像经 `COPY strategies/btc_eth/` 烘焙的 `xau_original.yaml`/`xau_aggressive.yaml`；修复=compose 移除该遮蔽挂载 + profile 配置改由镜像烘焙为单一可信源（git 跟踪、运行期只读不写回）+ 新增静态守护测试 `tests/test_strategies/test_shadow_compose_config_mount.py`（解析 compose volumes 拦截遮蔽 shadow 目录的挂载）；文档同步 `.trae/rules/deployment.md` §2.5（升 v3.6）、部署指南、`CLAUDE.md`；**代码已修、待重新部署验证**；沉淀 issue 1（**无新增 decision**） |
| 2026-10-19 | 3 | [mtpc_signal_persistence_2026-10-19] 「阶段二前置项① MTPCS 系信号持久化」落地：新增 `shared/mtpc_signal_persistence.py`（btc_eth / btc_eth_aggressive 在 `execute_signal` 后一次性写终态 executed/cancelled；`dedup_key={SYMBOL}:{DIRECTION}:{YYYYMMDDHH}` 小时粒度幂等 + 唯一索引；`ON CONFLICT (dedup_key) DO UPDATE` **仅允许 cancelled→executed 单向升级**、首写事实优先；落库失败仅告警、绝不 raise、绝不改决策）+ `database/postgres/init-scripts/12-mtpc-signal-persistence.sql`（幂等补 `dedup_key` 列 + `uq_<schema>_signals_dedup`，随 CI 部署执行）；审计侧 `ai_tuner/readiness/auditor.py` 新增**可选键** `readiness.effective_signal_statuses`（不在 `_REQUIRED_READINESS_KEYS`），仅对声明策略（btc_eth / btc_eth_aggressive → `["pending","executed"]`）追加 `AND status IN (...)`、hrs 未声明保持纯 `COUNT(*)`、**禁止硬编码**；改 `ai_tuner/config.yaml` + 两策略 `main.py` + 测试（**280 passed，新模块 100% 覆盖**）；回标 plan D14 / spec S12 / 部署指南 init-scripts 第 12 项，**8 项阈值与门禁结论不变**；沉淀 decision 1 条（**无新增 issue**）；[xau-mtcps-shadow-pilot_2026-10-19] XAUUSDT MTCPS 影子采集 + 本地回放链路首轮交付并完成**回放器修复轮**（6 阻断 + 9 重要问题）；文档同步设计 spec（§8.5 四项实施裁定 + §14.1 容器形态/隔离/写入者）、`CLAUDE.md`、`docs/README.md`、`docs/architecture/{数据库设计,系统架构设计}.md`、`docs/deployment/统一交易系统部署指南.md`、`docs/plans/项目需求迭代文档.md`、`.trae/rules/deployment.md`；**未 push / 未部署**；沉淀 issue 1 + decision 1。**[2026-10-20 修复轮追加]** 第三轮复审打回后修复 **2 阻断（P1#1/#2）+ 1 中优先（P2）**：连续亏损改按整笔 `position_net_pnl`（`state` 新增必填参数 + `_execute_exit` 每腿累加）/ 顶层快照哈希 shared helper + fail-closed 重算 / 截止 pending 挂单入结果 + 报告虚拟订单统计（`fill_rate` 分母含 pending_at_cutoff）；测试 **163→167 passed**；**未 push / 未部署**；沉淀 issue 1（顶层哈希验证不完整）+ 对既有 decision 补记连亏状态机层口径 |
| 2026-10-18 | 2 | [ai_tuner_mvp_stage1_safety_readiness_2026-10-17]「目的驱动型 AI Tuner MVP」**阶段一（参数安全 + 90 天准备度审计）收口**：新增 `ai_tuner/parameters/{models,manifest}.py` + 两份 manifest（btc_eth_aggressive / hrs 各 4 参数 `entry_quality`、`max_change_pct=0.10`）、`ai_tuner/readiness/{models,auditor}.py` + `scripts/ai_tuner_mvp.py`（`audit`，exit 0=SELECT/2=STOP/1=错误）；`base_adapter` 双契约 `validate_params(...,decision)` + H1 `_PROJECT_ROOT`；`response_parser` 双契约（新 8 字段信封）；`learning_signal` 禁用 L4（恒返回 None）；`weekly_job` MVP 审计模式**仅拦截步骤12 写入** + H2 路径口径；`config.yaml` 新增 `purpose_driven_mvp`（mode=audit；外部快照为**策略级**门禁：全局 `0.95` + required、`btc_eth_aggressive` 覆写 `0.0`、`hrs` 保持 `0.95`）；`Dockerfile` 补 `COPY strategies/btc_eth_aggressive/config.yaml`；**阶段一累计测试 227 用例通过**。plan（D1–D10）/ spec（S1–S9）「实现偏差回标」；文档同步 `docs/README.md`、根 README、StratTuneAI 架构/反馈闭环/PRD（L4 回标）。沉淀 issue 2 条 |
| 2026-10-16 | 2 | [ci_concurrency_queue_max_2026-10-16] GitHub Actions `deploy.yml` 并发策略缺陷修复（已 push、上线验证闭环）：`concurrency` 块改为 `cancel-in-progress: false`（`0c4d088`，闭合 D1 在跑 Run 被取消致撕裂镜像集）+ 新增 `queue: max`（`a17a1c2`，闭合 D3 pending Run 被顶替致变更静默丢失；同时更正 §2.7 归因：pending 顶替系默认 `queue: single` 语义、与 `cancel-in-progress` 无关）；`.trae/rules/deployment.md` §2.7 升 v3.5。验证 Run #83 success / Run #84 13 job 全绿，真构建仅 `hrs`+`dashboard-api`，`ai-tuner`/`data-backend` 正确未重建，`DEPLOY_ID=00005401`（=`(84<<8)|1`）与公式一致、防幻觉第三/四层无混版；沉淀 issue 1 + decision 1；路径 ③（构建失败的 Run 其变更不被后继 Run diff 覆盖）保留为可选设计项（方案 D「持久化 last-deployed sha」评估为非必须）。**[strategy_remediation_R1-R6_2026-10-16] 独立复审 R1–R6 六项修复收口**（本地修复 + 先红后绿回归，**未 push/未部署/未 apply 迁移/未连生产库与交易所**）：HRS（R1+R4）主结果恒 standard + shadow（`signal_origin`）、缺市值入口 veto、逐截面样本校验；new_coin（R5）`FreshQuote` + 请求延迟判超龄 + 下单前 `entry_guard` 重校；execution_facts（R2+R3+R6）先事实后游标 + sink 失败改 raise、游标键扩 `account_id`+`income_type`、`get_user_trades` 增 `from_id`、income 无 ID 续传走显式不完整；**本轮新增失败 0**，既有失败 triage 非本轮引入；文档同步复审报告 §7 / 需求 §6 / 架构 §7 / `数据库设计.md` §3.15 / 部署指南 §11 / `spec.md` / `decisions.md` D2/D4/D8 / `docs/README.md`；沉淀 issue 2 + decision 2 |
| 2026-10-15 | 8 | [c1_d1_evidence_contract] C1「决策与证据契约」+ D1「只读采集与不可变原始事实」交付（旁路只读、先影子、零行为变更）：新增 `shared/decision_evidence.py`（纯模型/序列化，稳定 `cycle_id`/`decision_id`、`available_at` 校验、脱敏、`EvidenceSerializeResult`）+ 两张迁移 SQL（`decision_evidence` / `execution_fact_*` 四表，**仅落仓库未 apply**）+ `scripts/export_execution_facts.py`（分页/去重/游标断点恢复/`max_pages` 守卫/脱敏+sha256；**CLI 不带真实 sink，结果走 JSONL**）+ `shared/binance_api.py` 仅 `get_user_trades` 加 `end_time`/`limit`（向后兼容）；测试 84 passed（C1 19 + D1 65）；沉淀 issue 1 条（income-history-silent-empty-non-unified）+ 回补 deploy-yml-init-scripts-unsynced；**[ghost_entry_mutex_fix] 幽灵入场记录误拦修复收口（R3 GA/GB/GC，124 tests，`fce42bf` Run 74 五层验证 DEPLOY_ID=00004A01；D4 dry-run→execute：候选 582 → CANCELED 240 / KEPT 49 / SKIP 293，复查 SNPSUSDT 互斥命中数=0；**本轮增量修补 `8071f06` Run 76 五层验证 DEPLOY_ID=00004C01：BNB 8 条转 CLOSED、SOL 47 条真仓 KEPT、D2 扩 reason（open_failed/open_exception/micro_zeroed→CANCELED）、T2b 分类器修复、**AC1b 已通过（16:05 轮次日志互斥条数=0 + SQL 直查 BNBUSDT 互斥 owner 为空）**），沉淀 issue 1 + decision 1（其内容已随本轮增量补齐）；[newcoin_executed_at_timezone] R2 平仓盈亏回写 executed_at 时区修复上线（`94ca3ed` Run #75 DEPLOY_ID=00004B01，13 新增用例全绿、基线 25F/163P→25F/176P 失败集合逐条同名零回归；业务验收仍在观察中），沉淀 decision 1 + 追加工单 issue 2；[newcoin_legacy_test_debt] 另行登记 new_coin 既有测试 25 项长期失败（测试债，未修复）；[newcoin_db_strategy_name_mismatch] R2 发布后复查新发现的既有缺陷，容器内 A/B 实测确认属实（`$1='新币做空策略'` rows=0 / `$1='new_coin'` rows=1），工单 + 方案1 修复方案成文、代码未改；[hrs_pnl_governance] D 段收口 + /finish 归档：`8808e74`/`8cf1ae4`/`1d1b247`（Run #71-73）五层验证，生产回填 21 行 SUM −52.91988，回填后月度 7月+5.75/8月−29.09/9月−30.74/10月+10.29，回撤 1.0 定性为真实（income 7-9 月累计约 −87.8 > 基数 58.37）；**已完成 21 项 / 未完成转出 1 项**；[capital_base_caliber_fix_2026-10-15] 「看板资金基数 / 最大回撤口径修复」**B 段文档债更新**（文档侧收尾）：新增 decision `segmented-drawdown-caliber`（资金段分段口径 `segmented-v1`：E1/E2/E3 段边界 + K=3 配置化、段初向后取 `_SEGMENT_OPENING_CAPITAL_SQL`、段内 `nv=max(0,1+cum/段初)`、跨段不比取各段 max、残缺段 cum-reset（非比例缩放）、零分母整段跳过 + INFO 审计、CS3 持仓级 CTE 去重、`caliber_version='segmented-v1'`），**取代** `20261009-max-drawdown-caliber`（状态转「已替代」，原文保留）；`allocation-return-denominator-zero` 补注「看板侧 `_query_strategy_base_capital` 已删、口径升级」；月度资金分配需求文档升 v1.6（4 步回退链仅限 ai_tuner 侧）；`数据库设计.md` §3.12 补 `caliber_version` 字段；**[c1_d1_evidence_contract · R1/R2/R3 落地，追加]** C1/D1 消费方与生产者接线 + DDL 迁入部署路径（**开关默认关闭、零行为变更**）：R1 新增 `shared/execution_facts_sink.py`（幂等写 execution_fact 4 表）+ `export_execution_facts.py` 增 `EXECUTION_FACTS_DB_WRITE` 开关（缺省关闭、connect 失败降级）；R2 新增 `shared/decision_evidence_sink.py` + `strategies/btc_eth/evidence_recorder.py`（旁路全吞异常）+ `main.py` initialize/run_strategy 单点接线 + `config.yaml` `decision_evidence.enabled: false`；R3 DDL 迁入 `init-scripts/10-decision-evidence.sql`、`11-execution-facts.sql`（随 CI 部署执行，`migrations/` 源文件保留不删不 apply）；测试 123 passed；**`migrations/` 不自动执行、`init-scripts/` 为唯一随部署生效路径** |
| 2026-10-14 | 2 | [postgres_error_triage] postgres 日志 5 条 ERROR 定性为临时 psql 会话误用（非生产缺陷，零数据影响），沉淀 issue 1 条（含修正 SQL 与日志排查要点），INDEX/changelog 同步；[hrs-pnl-governance] HRS income 对账定真值（7月+6.36/8月-54.53/9月-39.6538/10月+3.43，修正旧结论 -2.28 非真值）+ H6 第三平仓路径漏写汇总修复（178 tests/GC 通过，待部署）+ 回填 21 组 0 未决（锚 income 合计 -52.920，dry-run 待授权），沉淀 H6 issue 1 条并更正 hrs-pnl-double-count 状态 |
| 2026-10-13 | 9 | [knowledge-base-build] 建立知识库样板（3 模板 + 5 样例 + INDEX）、knowledge 入 Git、修正 3 条样例证据/状态、补齐 skill 与 Claude 入口接入；[knowledge-base-expand] 第一批 11 条 + 放下时复核转「已审查」（1 条 commit 引用更正）；第二批 8 条（09-21 分配/佣金 + 10-01 补挂/部署 + 10-13 分母口径）；[hrs-pnl-dedup] HRS 盈亏双计防双计口径修复（f940a61/91e99c2，统计层，写入层待治理）；[pnl-caliber-map] 看板盈亏三口径设计确认（本期净盈亏/总盈亏/已实现+浮动，决策：维持现状不改文案） |

## 经典账户切换增量收口

本项尚未整体归档：PM 原始期末权益与完整历史 NAV 仍缺；12 月 1 日 AI 月度自然运行待验收。生产容量与发布状态按当日续报更新。见[收口复查报告](../reports/classic-cutover-closure-audit-2026-11-28.md)。以上 31 项复查统计未包含此任务总览。

## 待复查清单
- [ ] 2026-12-31 新增 1 issue + 1 decision（`grid-drawdown-lock-no-recovery-path`、`grid-risk-cycle-auto-unlock`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述后再转「已审查」，与状态维度相互独立）；两条目对应 `strategies/grid/execution/{main,store,risk_tracker,risk,position_recovery}.py` + `docker-compose.yml` + `.env.example`，**已部署**（`b6ea618b` / `d51a68e5`，账本已迁移 v6），生产仍锁定、无解锁样本；`tests/test_grid_execution` 本机 740 passed / 1 skipped 为文档侧实测（2026-12-31），新增/补充 47 个用例。
- [x] 2026-12-31 网格 schema 5→6 **生产迁移已执行**：`b6ea618b`（run `52871597524`，`deploy_id=00015002`）首发时维护禁用态未拉取新 grid 镜像、账本仍 v5；`d51a68e5`（run `52873474803`，`deploy_id=00015101`）在禁用态分支补 `docker pull` 后，`ghcr.io/bearflower/trading-grid:latest` 更新为 `sha256:5b9f2ca4…`（2026-12-31 00:38:55 UTC 构建），`/root/trading_system/data/grid/grid_execution_classic_89160896.sqlite3` 已 `version=6`，`risk_cycle` 表与 `equity_checkpoint.cycle_id` 存在，`engine_state` 仍 `LOCKED`/`risk: drawdown_usdt`（`updated_at_ms=1797975092995`），`risk_cycle` 0 行、无 cutoff、峰值仍 `303.35221400`。**残留待复查**：`grid-strategy`/`grid-executor` 同为 v6 的一致性以解除禁用后首次拉起为准（当前五组件禁用、executor 未运行）。
- [ ] 2026-12-31 网格自动解锁的**生产行为待验证**（当前无样本）：需真实 `risk: drawdown_usdt` 锁 + 锁后新鲜可执行信号 + `grid_lock_origin.reason` 同名 + 空仓与逐笔对账一致等条件同时成立才可能触发一次；触发后须核对 `risk_cycle` 行、`grid_risk_cycle_unlock:<cycle_id>` 审计、`risk_cycle_unlock_cutoff_ms` 与飞书通知四者一致，且当日日亏基线未被重置。上述核对之外，另需确认**提交前最终复核**已生效：`_finalize_unlock_gate` 在对账 IO 返回后用新的 `now_ms` 复核触发决策、流就绪、读恢复、引擎 `updated_at_ms` 与锁来源，解锁原语在事务内二次核验信号新鲜与 K 线有效（未通过即整体回滚），并已含两道事务内屏障：`BEGIN IMMEDIATE` 后先重查最新决策须仍为触发决策（否则回滚），校验 9 改用 `effective_now = max(now_ms, 当前墙钟)`（原仅用调用方 `now_ms`）；`store.py` 该加固为本轮未提交改动，同样只有本地用例证据、待随下次 grid 发布上线后再复核；该复核整体仍无生产样本。
- [ ] 2026-12-31 部署脚本已修（待后续发布复核）：网格「维护禁用态」分支原先直接 `docker run` 未先 `docker pull`，致首发部署迁移仍用旧镜像（账本停留 v5）；`d51a68e5` 在该分支前置 `docker pull ${GRID_IMAGE}` 并加回归用例。后续 grid 镜像发布需核对禁用态确实拉到本次镜像、账本版本与期望一致，避免「Run 全绿但迁移未生效」。
- [ ] 2026-12-31 可选项（未实施，待评估）：把 grid schema 迁移固化为 CI 部署全量必跑步骤（当前依赖 step 3.5 的新镜像一次性容器路径），以降低「维护禁用态 / 只读挂载」分支下漏跑迁移的风险；与既有 CI diff 判定一致性议题相邻，非本轮必需。
- [ ] 2026-12-10 新增 1 issue + 1 decision（`hrs-entry-protocol-host-reboot-permanent-block`、`hrs-entry-protocol-rearm-four-layer-defense`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述后再转「已审查」，与状态维度相互独立）；两条目对应 `scripts/hrs_entry_protocol_successor.py` + `scripts/hrs_entry_protocol_publish.py` + 迁移 `database/postgres/migrations/2026-12-10-hrs-entry-protocol-deleted-predecessor.sql`，**已实现、未部署、未 push**，154 passed 为本机实测（第一批 147 含 14 个删除证据用例；第二批 publisher 4 组；DB 触发器测试需 `ENTRY_PROTOCOL_TEST_DSN` 本地不可执行）；上线前须跑只读 SQL 预检边界链与最新 admission、并先应用 migration 确认 `migration_applied=true`，现场值（`--baseline-path` / `--guard-manifest` / `GIT_SHA` / `slot` / 旧 `container_id`）待确认；`--expected-container-id` / `--expected-slot` 须取 DB 最新 admission 的完整 `container_id` 与 `slot_id`（当前运行容器不属于任何 admission）；**不得用「停→跑→启」序列**（须 `restart=no` + 新建容器）；删除证据须现场核对 Docker 报错措辞含 `no such object`/`no such container`。
- [ ] 2026-12-09 新增 1 issue + 1 decision（`hrs-entry-snapshot-jsonb-agg-oom`、`copy-stream-snapshot-csv-format`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述后再转「已审查」，与状态维度相互独立）；两条目对应 `scripts/hrs_entry_protocol_publish.py` + `scripts/hrs_entry_protocol_host.py`，**代码已实现、未部署、未 push**；服务器仍有 15min 止血 drop-in（`/etc/systemd/system/hrs-entry-protocol.timer.d/override.conf`），上线后必须 `systemctl revert hrs-entry-protocol.timer && systemctl daemon-reload` 恢复 30s；267 passed 与 PG16 端到端以工程师复测为准（文档侧未独立重跑）。
- [ ] 2026-12-09 快照流式修复的遗留 R6（归档未落地）：append-only 归档/保留/分区未做，30s 全量前缀扫描的 CPU/IO 随 events 增长；归档落地前须守护「单次 COPY 扫描时长」阈值（逼近 10s 必须落地 R6），见[HRS 快照 OOM 条目](./issues/Binance_quantitative_trading-20261209-hrs-entry-snapshot-jsonb-agg-oom.md) 与[设计 §4.3/§5.4](../../plans/2026-12-09-hrs-entry-protocol-snapshot-memory-fix-design.md)。
- [ ] 2026-12-09 同类全表读风险待复查：`ai_tuner/allocation/activity_evidence.py` 的 `_FACTS`（`SELECT * FROM trading.entry_activity_source_fact WHERE account_id=$1 ORDER BY id`）全表读入 Python，属同类**内存增长**风险（非 `jsonb_agg` 单语句物化，PG 侧不 OOM），单列后续，不在本次修复范围。
- [ ] 2026-12-09 新增 1 issue + 1 decision（`hrs-history-budget-alert-governance`、`hrs-ledger-start-vs-collection-start`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述后再转「已审查」，与状态维度相互独立）；两条目对应 `strategies/hrs/` + `shared/accounting/{economic_ledger,report_reader}.py` + `docker-compose.yml`，**代码已实现、未部署/未 push**，84 passed / 75 skipped 以工程师复测为准（文档侧未独立重跑）。
- [ ] 2026-12-09 HRS 治理遗留（待部署后复查）：总超时上限未恢复（仅 `admit` 75s deadline）；采集器 retention gap / 停机时 fail-closed 拒绝复用；尾段 fill-only symbol 依赖采集器已落库事实；`scan_boundary_timeout`（DB 顺序扫描）未优化；**未做生产 24h 复测**，见[HRS 历史读取预算告警治理](./issues/Binance_quantitative_trading-20261209-hrs-history-budget-alert-governance.md)。
- [x] XAU 版本修复实际容器与自然 cron 新事件验收；三个 profile 已写入 `46fa983c` 的自然事件，八周观察另列。见[问题条目](./issues/Binance_quantitative_trading-20261127-xau-empty-commit-run-reuse.md)。
- [ ] 看板月度绩效、自动归属及 Classic 周／月／年分段已验收；PM 尾段完整覆盖、年度归属／非 USDT 折算及全年权益仍待证，见[看板历史缺口](./issues/Binance_quantitative_trading-20261111-dashboard-closure-gaps.md)。
- [ ] 2026-11-02 `grid` 周度调优实跑后，核对不再因缺 `reasons` / `summary` 解析失败，且执行记录结果正确；见[提示词契约冲突](./issues/Binance_quantitative_trading-20261102-ai-tuner-legacy-prompt-contract-mismatch.md)。
- [ ] 2026-11-02 资金分配任务实跑后，核对无 `position_sizing.total.account_ratio_cap` 路径错误，并确认各策略 `capital_limits` 与发布结果一致；见[可选持仓上限路径](./issues/Binance_quantitative_trading-20261102-ai-tuner-optional-position-cap-path.md)。
- [x] 2026-11-02 激进策略旧仓 SOL/XRP：两笔均在 120 小时到期前以 reduce-only 卖单归零；2026-11-03 08:05 北京时间独立复核交易所净仓、在挂条件单、看板旧仓与数据库 OPEN 条件单均为零；详见[旧仓恢复问题](./issues/Binance_quantitative_trading-20261102-aggr-legacy-position-recovery.md)。
- [ ] 激进策略下一笔新仓自然重启后，需验证独立持久化参数能恢复原等级、ATR、止盈和时间退出状态；目前尚无实盘样本，详见[旧仓恢复问题](./issues/Binance_quantitative_trading-20261102-aggr-legacy-position-recovery.md)。
- [ ] 2026-11-02 激进策略反向开仓拦截：ETH 事故已处理，但上线后尚无再次触发“内存空仓、交易所同币有仓”的实盘信号，待生产触发时复核拒单日志；详见[ETH 反向开仓问题](./issues/Binance_quantitative_trading-20261102-aggr-opposite-entry-nets-legacy-lot.md)。
- [ ] 2026-10-28 新增 1 issue + 1 decision（`container-json-logs-lost-on-recreate`、`journald-container-log-retention`）「审查」字段待复核；原 15 个服务与 2026-10-29 新增的校准影子服务分别运行满 14 天后验证实际留存，容量上限可能使窗口缩短。
- [x] 2026-10-28 已补 decision `xau-calibrated-shadow-isolation` 最终部署边界复核：首次创建仅目标化 pull/up 新服务，运行态探针替代恒成功 healthcheck；代码、配置与冻结证据仍在分支，**未 push / 未部署 / 八周观察未开始**。部署后须以首个干净事件登记独立八周起点，原版/激进版观察期不重置。
- [ ] 2026-10-27 既有 issue `hrs-schema-bootstrap-single-try-skip` 「审查」字段**待复核**；代码与测试状态以其原任务与上线验证为准，本轮仅补索引。
- [ ] 2026-10-26 既有 issue `bnb-false-mutex-terminal-mark-missing-realized-pnl` 「审查」字段**待复核**；BNBUSDT 真实持仓平仓后的互斥查询与 owner 日志仍待上线验证，本轮仅补索引。
- [ ] 2026-10-20 新增 1 条 issue（`shadow-image-missing-aggr-copy-crashloop`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述后再转「已审查」，与状态维度相互独立）；该 issue 对应 `strategies/btc_eth/Dockerfile`（补 `COPY strategies/btc_eth_aggressive/`）+ 静态守护测试 `tests/test_strategies/test_shadow_image_dependencies.py`；**代码已修、待重新部署验证**（容器侧 `docker ps` 见 `Up` + `docker logs` 无 ModuleNotFoundError 以运维复核为准，文档侧未独立复跑）。
- [ ] 2026-10-20 新增 1 条 issue（`shadow-compose-bind-mount-masks-image-config`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述后再转「已审查」，与状态维度相互独立）；该 issue 对应 `docker-compose.yml`（`mtcps-xau-shadow` 移除遮蔽挂载 `./strategies/btc_eth/shadow/config` + 注释改写）+ 静态守护测试 `tests/test_strategies/test_shadow_compose_config_mount.py`；**代码已修、待重新部署验证**（容器侧 `docker ps` 见 `Up` + `docker logs` 无「profile 配置文件不存在」以运维复核为准，文档侧未独立复跑）；**遗留项（知悉，待独立评估）**：守护测试文件内符号引用一致性以工程师/审查复测为准。
- [ ] Binance_quantitative_trading-20261020-shadow-image-missing-aggr-copy-crashloop：**知悉项（待独立评估）**——因 btc-eth 镜像现依赖 `strategies/btc_eth_aggressive/` 目录内容，而 CI 增量构建按「各 job 只看自己目录是否变更」判定，**未来仅改 `strategies/btc_eth_aggressive/` 时 btc-eth 镜像不重建 → `mtcps-xau-shadow` 影子容器可能跑旧 aggr 代码**（「镜像依赖与 CI diff 判定不一致」）。**无强制修复期限**，修复方向（如把该 job diff 范围扩至 aggr 目录 / 或以 `strategies/btc_eth_aggressive/` 变更触发 btc-eth 重建）**待独立评估**；与路径 ③ 同属 CI diff 判定一致性范畴（参见本清单 ci-concurrency 条目）。
- [ ] 2026-10-19 新增 1 条（`mtpc-signal-persistence-dedup-and-status`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述、以及后续替代记录后再转「已审查」，与状态维度相互独立）
- [ ] 2026-10-19 新增 1 issue + 1 decision（`shadow-replay-flat-trailing-key-silent-default`、`xau-replay-report-caliber-position-aggregation`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述后再转「已审查」，与状态维度相互独立）；两条目对应分支 `xau-mtcps-shadow-pilot`，**未 push / 未部署**，测试计数以工程师复测为准。
- [ ] 2026-10-19（2026-10-20 修复轮追加）新增 1 issue（`shadow-replay-manifest-top-hash-verify-incomplete`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述后再转「已审查」）；该 issue 对应 `backtest/btc_eth/replay/snapshot.py`（本地离线回放器），分支 `xau-mtcps-shadow-pilot` **未 push / 未部署**；167 passed 计数与审查「缺口已闭合」以工程师/审查复测为准（文档侧未独立重跑）。**同轮对既有 decision `xau-replay-report-caliber-position-aggregation` 补记连续亏损状态机层口径（未新增 decision，幂等合并）。**
- [ ] 2026-10-18 新增 2 条（`relative-path-wrong-root-silent-load-failure`、`db-api-hallucination-asyncpg-vs-wrapper`）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述后再转「已审查」，与状态维度相互独立）
- [ ] Binance_quantitative_trading-20261016-ci-concurrency-cancelled-tearing-and-pending-drop：**知悉项/可选设计项**——CI 并发策略（`cancel-in-progress:false` + `queue:max`，已上线验证）已闭合路径 ①②（在跑 Run 被取消 / pending Run 被顶替），**路径 ③ 仍开放**：某服务**构建失败**的 Run 其目录变更不被后继 Run 的 `git diff`（`github.event.before..HEAD`）覆盖 → 该服务可滞留旧镜像。**该 Run 变红可见、可重跑恢复**；经多智能体评估「方案 D（持久化 last-deployed sha 作 diff 基）」为**非必须**（推送节奏实测近 6 天仅 1 次「≥3 push 落入构建窗」且为代码提交、路径 ③ 从未真实触发）。如需**根治**（而非依赖重跑）才启动方案 D；无强制修复期限。
- [ ] Binance_quantitative_trading-20261015-income-history-silent-empty-non-unified：`get_income_history` 在 `use_unified_account=False` 时**静默返回 `[]`**（只打 warning，不发请求），采集侧无法区分「真无收入」与「被拦截」；本轮 D1 交付**未改该行为**，仅以 `ExecutionFactExporter` docstring 告知调用方须传统一账户客户端。**待独立修复**（应在返回值/异常通道显式暴露可用性或让采集侧 fail-closed）；本轮迁移 SQL 亦未 apply、CLI 未带真实 sink。（2026-10-15 R1/R3 落地后更新口径：DDL 已迁入 `init-scripts/10-*`、`11-*`（随 CI 部署执行），CLI 已可注入真实 PG sink，但 `EXECUTION_FACTS_DB_WRITE` **默认关闭**、本轮未 push 未部署；`get_income_history` 静默空返回的**代码行为仍未改**，仍待独立修复。）
- [x] Binance_quantitative_trading-20261015-ghost-entry-record-mutex：**AC1b 已通过**——BNB 幽灵记录清理（`8071f06`）后，btc_eth 北京时间 16:05 轮次全量日志**互斥相关条数 = 0**（该轮 5 币均在信号阶段被拒、未走到互斥判定，属弱证据），并补 SQL 直查：`BNBUSDT` 互斥 owner 命中数 = 0；**更正**：SOLUSDT **11:05 告警时点** owner 实为幽灵 id=3926，该次拦截**同属幽灵误拦（与 BNB 同根因，是缺陷）**，原「SOL 真仓、拦截正确」结论已废止（错因：用当前态回溯历史事件）；**SOL 存量清理已执行（2026-10-15 17:32 北京时间，用户手动平仓后）**：空仓窗口 dry-run `CLOSED 49` → `--execute --symbol SOLUSDT` `CLOSED=49`，复检互斥 SQL 命中数 = 0，49 条逐条 CLOSED（旧「44 条 aggr NEW」已清零）
- [ ] Binance_quantitative_trading-20261015-newcoin-stoploss-entry-time-type：**高优先级**，`strategy.py` 止损打标 `entry_time` 类型不符（str 传入 datetime 形参）致 AttributeError 被吞 + `consecutive_losses` 每轮 +1，**未修复**，待立修复工单
- [ ] Binance_quantitative_trading-20261015-newcoin-db-strategy-name-mismatch：R2 发布后复查发现的既有缺陷（已独立复核确认属实），工单 + 修复方案（方案1）已成文；**B 段已落地（代码已改、未提交、未 push）**——`strategy.py` 缓存 `self.my_record_name`（`db_strategy_name` 全文件计数=0）+ 4 处查询替换（实测运行行号 L929/L1347/L1460/L1509）、`main.py` 写库名去硬编码统一到同一来源、3 处 fixture 口径修正、新增 AC 文件 7 用例全绿（覆盖 AC1/AC3/AC4/AC5 + 哨兵恒等）+ 零回归夹逼对照（`25 failed, 204 passed`，失败集合逐条一致）；**待提交 + 上线观察**（唤醒 `consecutive_losses` 累加可能新触发策略暂停）
- [ ] Binance_quantitative_trading-20261015-aware-naive-timezone-defect-family：范围外时区缺陷族 ②③④（60 秒守卫静默失效 / 周报窗口漏计北京周一 00:00-08:00 / btc_eth aware 窗口查无时区列 + BEIJING_TZ 重复定义），**未修复**，须另开修复工单
- [ ] Binance_quantitative_trading-20261015-newcoin-legacy-test-debt：25 项既有测试长期失败（测试债），**尚未修复**，待独立任务（优先统一 fixture 用 `AsyncMock`；禁止删断言/skip/放宽门槛）
- [ ] Binance_quantitative_trading-20261010-grid-min-quantity-unit：§9.10 条件①②③（feasible=true 互算自洽）待补验
- [ ] Binance_quantitative_trading-20261010-grid-profit-infeasible-copy：§10.9 发布后真实推送观察尚无完成记录，待验证
- [ ] Binance_quantitative_trading-20260922-shared-account-position-ownership：根治方案（方案 C 持仓归属互斥）代码已落地但**尚未部署**，无 commit、无验证证据
- [ ] Binance_quantitative_trading-20260915-newcoin-target2-never-marked：移动止损已上线，但**尚无真实 TP2 成交数据**验证激活效果（部署时容器无持仓），待观察
- [ ] Binance_quantitative_trading-20260921-hrs-monthly-return-distortion：分母改月初 open_margin 已上线（DEPLOY_ID b4f70588），但 history 表 2026-09-10 起才有数据，**本月仍失真、下月生效**，待 10/31 回填结论
- [ ] Binance_quantitative_trading-20261013-hrs-pnl-double-count：`hrs_pnl_governance` **未完成项已转出**——ai_tuner 月度口径 `_PNL_QUERY_TEMPLATE` 跨月 carry-in（10月 +10.29 vs income 真值 +3.43）本任务未动，转出至 `capital_base_caliber_fix_2026-10-15`（目标3）后续处理
- [ ] 本轮 R1–R6 收口新增 4 条（`execution-facts-cursor-before-fact-silent-drop`、`execution-facts-same-ms-page-advance` 2 issue + `fact-before-cursor-transaction-boundary`、`hrs-shadow-signal-origin-not-substitute` 2 decision）「审查」字段**待复核**（沉淀时默认「待审查」，需下次放下时核对来源与表述、以及后续替代记录后再转「已审查」）
- [x] 5 条黄金样例「审查」字段首次复核：2026-10-13 code-document-curator 逐条核对来源完成，5 条全部转「已审查」
- [x] 第一批新增 11 条的「审查」字段首次复核：2026-10-13 code-document-curator 逐条核对来源完成，11 条全部转「已审查」（其中 grid-margin-five-factor-guide 经 commit 引用更正后转正）（与状态维度相互独立）
- [x] 第二批新增 8 条的「审查」字段首次复核：2026-10-13 code-document-curator 逐条核对来源完成，8 条全部转「已审查」（其中 09-21 分配两条更正单测口径归属、三条补记首次入库 commit `3e17962`）（与状态维度相互独立）

## 孤立条目
- Binance_quantitative_trading-20260917-grid-margin-five-factor-guide（无其他知识正文条目引用）
- Binance_quantitative_trading-20260921-market-circuit-breaker
- Binance_quantitative_trading-20261009-hrs-cancel-not-persisted
- Binance_quantitative_trading-20261010-grid-profit-infeasible-copy
- Binance_quantitative_trading-20261009-max-drawdown-caliber
- Binance_quantitative_trading-20261013-allocation-return-denominator-zero
- Binance_quantitative_trading-20261001-newcoin-incremental-replenish-sl-gap
- Binance_quantitative_trading-20261001-deploy-yml-init-scripts-unsynced
- （2026-10-15 新增 7 条未参与本次链分析，沿用 2026-10-13 结论）

## 关联
- [项目文档入口](../README.md)

## 2026-11-28 统一修复归档复核（增量）

本节原为后继整合前的时点记录；最新正文文件数：问题 56／决策 21／变更日志 14。仅复核本任务来源与链接，不将旧的全库巡检、孤立分析或其他未结事项标记完成。

- [x] 原全量修复、历史测试失败、统一生产发布及网格空仓交接，见[验收报告](../reports/unified-production-acceptance-2026-11-27.md)。
- [x] 最新后继版本运行集已完成 9,696 项统一完整回归、23/23 发布及真实联调；见[后继整合验收](../reports/successor-unified-production-acceptance-2026-11-28.md)。
- [ ] 历史数据与长期证明保持原缺口；12 月 1 日自然分配结果届时验收，不提前关闭。
- 决策：[生产验收与阶段归档边界](./decisions/Binance_quantitative_trading-20261128-release-acceptance-archive-boundary.md)；[当日变更](./changelog/2026-11-28.md)。

## 2026-12-02 巡检剩余错误修复增量

- 新增已解决、待审查问题。[段级临时授权拦住普通拒绝投影落库](issues/Binance_quantitative_trading-20261202-gap-waiver-blocks-denial-publication.md)
- [本次验收](../reports/patrol-errors-2026-12-02.md)确认稳定巡检 0 异常。晨间 CPU 降峰效果仍待次日采样。

2026-12-06 final follow-up: [journal subsecond tail](issues/2026-12-06-journal-subsecond-tail.md), reproduced against real journals; code/review and production five-layer verification passed.
