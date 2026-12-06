# 12 月 6 日巡检修复计划

**目标：** 修复来源过期恢复路径、网格退出留证、方向影子日志驱动及已核实的巡检表达问题，保留真实历史缺口和风控锁。

**方式：** 在独立 worktree 顺序执行，先失败复现再修改。使用生产不可变后继镜像 overlay，保留已有修复、配置、挂载、HRS boot 与风险文件；不全量覆盖原始脏目录。

- [x] 读取日报、前次验收、当前服务身份与真实来源时间。基线相关测试 64 passed。
- [x] HRS：将来源时效检查移到昂贵技术证据扫描之前；仅 exact stale 在配置的有限预算内等待新的只读事务，保留 120 秒阈值、income integrity 短重试及非因果阻断。测试过期时不扫描技术数据、超时不复用旧报告、commit 后新事务成功。
- [x] 网格：SIGTERM 取消主任务，让已有 finally 关闭 feed、quote 和 queue audit。真实子进程信号测试验证正常结束；不补写旧实例 stopped_at，不掩盖旧间断。
- [x] BTC–XAU：核对冻结周末规则；将已运行窗口无到期小时的文案改为休市，不更改报价、观察窗口或采集规则。
- [x] XAU：精确核实 c7d71547 发布回执、原/新容器与 run 分段。仅有不可变发布和原/新身份完整匹配的切换标为已核验发布信息，其他身份变化、run 切换、重复/缺口仍告警。保留生产现有已部署 due-hour/recent-gap 补丁。
- [x] 方向影子：仅更换 journald 日志配置，保留原镜像和全部只读挂载；保留原 json-file 容器与日志。新 journal 历史从真实时间积累。
- [x] 发布前：相关测试、编译、配置/精确变更核验、生产权限审计；main → Actions → GHCR → 单实例增量接替；失败自动恢复。
- [x] 发布后：五层、HRS 独立 boot/自然观测、真实新报告、网格真实 checkpoint/正常退出、方向影子自然小时、受保护服务及 kline-monitor；内部刷新八段复核，记录仍需证据/审批的历史项。

第四段 classic_sampling_gap 已获用户明确批准且由并行任务CAS追加为r3；本任务独立验证范围、父哈希及三个自然READY风险点，不重复写审批。本金、高水位、亏损、5%账户预算与 HRS 6%锁始终保留。12月1日首扫描、固定首五笔工程失败及研究样本条件不得伪造。

追加复核：10:14发现真实行情样本短时滞后。只读查询证实逐笔MAXid与合并MIN/MAX每轮扫描历史；改用已核对symbol的主键尾部与时间索引端点，保持成交ID/锚点语义、72小时原始保留及历史秒样本。巡检重试原本沿用旧cutoff却比较新wall time，改用同次观察的新cutoff，60秒阈值不变。128相关测试通过；仅collector+现有b1a8 HRS不可变后继镜像以及一份宿主巡检文件增量发布，保留21风险保护模块和配置。

追加发布c6a4d725 / CI47598164391已通过两实例五层、HRS generation16/boot1/observed2/negative0、21guard/配置、ACL1371/0及kline-monitor；collector连续12点maxlag7.040秒。最终八段刷新/文档归档完成，不将真实历史门槛改为通过。

Final journal tail follow-up complete: source5b25a048/CI47599942460,78 tests and independent review,one HRS image+one host file,five layers+23guards+generation17/boot1/observed2/negative0,ACL1371/0; actual24h review and8section summary verified. Historical/risk gates retained.
