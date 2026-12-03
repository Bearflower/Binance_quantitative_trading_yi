# 已成交条件单重复清理告警

- 根因：OrphanCleanupJob 对已 FINISHED 的 algo 仍撤单，然后终态白名单拒绝 FINISHED，数据库 OPEN 无法收敛。
- 生产证据：algo 2000001765510141，btc_eth_aggressive/BTCUSDT，actualOrderId 1212178709929，FINISHED；交叉仓位查询确认零仓；verified_fill 核对实际子单及完整 userTrades 得到 0.001 BTC @ 61666。
- 2026-12-04 07:50 北京时间，调用生产已有 confirm_classic_algo_fill，核验账户、策略、订单 epoch、子单和成交后，记录 id=4080 更新 EXECUTED（UPDATE 1）。不再进入 OPEN 清理扫描。
- 永久修复：已触发/完成的 algo 在撤单前核对实际 FILLED 子单及完整成交，按记录 id/account/symbol/strategy 精确更新 EXECUTED；无法确认保持 OPEN。
- 验证：Python 3.12 针对性 17 项通过；关联 tuner/dashboard 测试单独进程 42 项通过。编译及 diff 检查通过。生产权限审计 1365 对象，无问题，manifest SHA256 0b4c666937ff4080e4c16dfd0274e4d1f7418bf6b749c33b725193cfab245ecb。
- 原工作区 main 有大量无关改动及未合并文件，因此修复位于 /tmp/orphan-terminal-20261204，从 origin/main 隔离创建，未更改原工作区。
- context-handoff 技能在当前技能目录未找到，使用此文档保存交接。
