# 容器 SIGTERM 未走队列审计正常结束路径

- 状态：已发布并通过五层验收；历史不合格保留。
- 事件日期：2026-12-06（Asia/Shanghai）；审查：独立复审及生产真实checkpoint复核通过。
- 来源：`e3ef985f`，`strategies/grid/realtime/main.py::run_until_stopped`；`tests/test_grid_realtime/test_sigterm_shutdown.py`。

现象：昨夜计划替换容器后，持久队列实例的 stopped_at_ms 仍为空，日报累计6次非正常退出；当前近1小时实际checkpoint连续，队列丢弃0。默认SIGTERM直接结束进程，未进入已有finally的audit.close，并非所有历史间断都代表当前仍丢数据。

修复：进程入口为SIGTERM注册协程取消，让既有finally真正关闭feed、quote publisher、queue audit；取消发生在feed启动阶段也进入清理。只将自己收到的停机信号视为正常退出，不吞掉其他取消/异常。旧实例状态和历史间断不回填。

验证：真实本机子进程收到SIGTERM后退出码0，真实SQLite审计 stopped_at_ms由实际finally写入；无停机请求的取消继续上抛。匹配套件含789项通过、10既有跳过；五层与生产自然checkpoint待发布后验证。

AI归纳，仅供参考：容器健康与审计生命周期是不同证据。计划发布应修正程序退出路径，不应把既有NULL批量改成已正常停止。

生产证据：源2a349e03495fc88c76774fb3f2a9e353b781cebe、CI47590283671、DEPLOY_ID00000101；网格实例72817b80d81b。真实业务checkpoint推进，10:14近1小时队列通过，72h仍保留7次旧非正常退出及25处旧间断，预计12月9日09:11:39移出窗口后复核；不是提前宣告72h通过。证据在本任务outputs/verification与grid-after.txt。
