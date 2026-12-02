# 网格技术锁原始原因与结清恢复

修复提交 8c21e2c8578c62e9dd310d04f6c7cb1678289840。

历史问题包含清理流程将原始原因覆盖为通用原因，以及已结清的查单或撤单不确定锁缺少恢复入口。现有 schema_meta 保存原始锁定原因、各类后续原因的首条记录和追加式恢复审计。SQLite SAVEPOINT 保证锁定状态与原因记录一致。风险和未知归属仍保留人工核查入口。

受限自动恢复接受 exchange reconciliation failed、cancel result unknown during exit、stop child reconciliation uncertain、stop cancellation uncertain、position changed during grid start。止损类原因还要求本轮存在持久化保护记录。原始原因不明确的通用清理锁继续等待人工。

每次恢复要求用户流就绪、风险 ALLOW、同一账户身份、空仓、无活动委托和保护、本轮 CLOSED、完整订单终态和逐笔成交与账本一致。止损条件单须核实身份与终态；有子单时须核实其已入账并结清。两次核验间隔至少五秒。第二次核验后以账本摘要和锁定状态做原子比较，恢复为 FLAT，同时保存恢复历史及新信号截止时间。

初始保护值为同一执行器一小时最多自动恢复两次。第三次转为 repeated technical recovery requires operator。计数持久化，重启不清零。恢复失败按现有 30 秒间隔继续核实。

512 项网格执行测试通过，覆盖账户身份、完整历史、风险、外部活动、未结清子单、重复恢复限额及账本变化阻断。

CI Run 46830599998，发布编号 00001F01。网格镜像 sha256:acbc2e1a4d6c652507e6798802703420c3dcdc9b6e51de4fe28443a7ed577bb8。HRS 按项目 COPY 规则更新同一源码副本，镜像 sha256:55739b10b1c8bf863ed630949245f454d82e1770575d5c2f824287f6c0961ec3。

北京时间 2026-12-02 15:16，网格和 HRS 健康且重启为零，kline-monitor 健康。网格发布前后第 15 轮两笔成交核对一致，净仓、普通委托、止损均为零，用户流就绪，风险 ALLOW。版本、镜像和三个关键文件哈希核实通过。HRS 初始化及事务日志正常。生产数据库权限审计 1,357 项通过。

原始证据在服务器 .releases/grid-settled-recovery-8c21e2c8 和 .releases/grid-recovery-hrs-8c21e2c8。验收期间没有新的真实技术锁，自动恢复的故障场景验证来自本地测试。
