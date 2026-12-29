# AI Tuner 每分钟活动采集器紧急发布

2026 年 12 月 13 日，北京时间。用户授权将独立最小修复部署到生产 AI Tuner。本文保留 08:30 的历史状态。后续修复已合入主线 7cd8e231、定向发布并同步 latest，审批已更新至第 4 版，详见[正式发布与审批](2026-12-13-ai-tuner-sampling.md)。

## 制品与范围

- 发布分支 `codex/ai-tuner-collector-oom-20261213`，提交 [f51a1c74](https://github.com/Bearflower/Binance_quantitative_trading_yi/commit/f51a1c7435c736a1a597e91a41612c959996a574)，基线 54474f73。修改采集 SQL，保留同账户 intent 和 legacy_intent 两类且仍按 id 排序。历史回放、持仓保护、收益归因、风险规则和数据库结构均未改。
- [GitHub Actions 49045241098](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/49045241098) 成功，工作流内第 1 次运行第 1 次尝试，DEPLOY_ID 为 00000101。用前任不可变摘要构建，保留 24 个基础层，新增两层仅复制 activity_evidence.py 和 VERSION。仅发布独立标签，没有覆盖 latest。
- 仓库为 `ghcr.io/bearflower/trading-ai-tuner`。前任摘要 `sha256:c21b06c5e6c19259fd02d7caa04b11feb2fc47d28429991517a731d832cf90f2`，新摘要 `sha256:2e7632312044a8f7e1fc8b7cc313f5387c1670a70cbf7ebb46d8f6bfe4fede55`。
- SHA-256 为 `aa8f633cee2750f0cf54a2d979245e3966e50929b11395719527d0cb66042197`，MD5 为 `4ef17801f1237fe8168383554a1ae4b2`。本地提交、构建检查和生产文件均匹配。构建和服务器分别离线导入验证，服务器使用 Python 3.10 镜像。独立源码使用临时 PostgreSQL 验证，69 项通过。代码同步脚本 0 错误，提示已有回测脚本和策略版本不同，均不在此层。
- 激活前核对 Compose 两个原文件、服务配置哈希、容器 ID、回退镜像、盘和 inode。拉取前后约 10.66 GiB 可用。加项目部署锁，仅用单服务镜像覆盖文件对 ai-tuner 执行 no-deps、pull never 和 no-build。08:24:31 进入替换，旧容器累计 150 次重启；08:24:44 新容器启动，08:25:00 健康并核对通过。环境变量、挂载、用户、端口、网络、CPU、内存和日志配置对照一致，其他 30 个容器 ID 未变。未重建快照或资金费服务。
- 发布前已存在 grid-dashboard-exporter、mtpcs-direction-shadow 两个 unhealthy，保留原状。kline-monitor 在运行。无扩容、清理、策略切换、手动交易、资金改写或历史容缺批准。

## 延续与回退

生产记录在交易系统目录 `.releases/ai-tuner-collector/f51a1c7435c736a1a597e91a41612c959996a574/`，含 active.json、rollback.json、identity、siblings、after 和 state。仅在现任仍是本次摘要且基础配置未变化时，持有同一部署锁，使用原 Compose 文件、日志文件及 rollback.json 只替换 ai-tuner，复核前任文件、端口、采样与其他容器。前任有已知内存风险，未执行回退。

08:30 远端 main 为 54474f73。下一次常规发布前必须包含本次采集 SQL 或等价的完整重构并重新验证，否则标准 Compose 的 latest 有可能覆盖本次独立发布。不要在本地重构工作树重复应用最小补丁。原始记录只留本机受限目录 data/review_exports/ai-collector-hotfix-20261213。

## 运行验证

08:30:44 再次核对生产服务及身份，通过本机健康接口 HTTP 200。部署日志已追加 ai-tuner-collector-only 及 Run 和镜像完整摘要。根盘仍为 83%，可用约 10.65 GiB。前 6 分钟内，cgroup 峰值 466.9 MiB / 768 MiB，内存上限命中、OOM、OOM kill 和新容器重启计数均为 0。旧实例在替换前约 08:22 曾占 805117952 字节，接近 768 MiB。仅为短期实测，不推断长期稳定性。

数据库核对六批活动记录 08:24:58 至 08:29:56，每批完成，31 个候选、剩余 0，批次内部记录的时长 190 至 784 毫秒（不等于定时任务墙钟耗时）。五分钟权益估值和新币恢复任务均正常返回两轮。至 08:30:38 检查日志未见 Traceback、ERROR 或调度错过。

**08:30 账户风险的业务状态为 BLOCKED_DATA。** 新服务前五个风险采样点 08:25:38 至 08:29:29 写入数据库，financial_evidence_verified 为 true，最长间隔约 60.2 秒。前任最后一个已写入点 07:47:22，到新服务首点约 38 分 16 秒，超过 5 分钟。仅今日零点以来结束的间隔中已有多次超限。历史缺口不会随下次正常采样自动消失。08:30:40 第六次风险任务又出现 45 秒超时，风险报告按原逻辑阻断，并未发生容器重启。活动采集完成不代表风险评估通过，未更改阈值或补造采样。

08:31:49 最后复核，已覆盖 7 个分钟周期。7 批活动采集全部完成。账户风险任务第 7 次恢复写入，合计 6 个已验证财务采样点，相邻新点最长间隔 120.537 秒，未超过原 300 秒门槛。最新风险原因仍为 classic_sampling_gap。内核和控制组均无本实例内存超限杀进程记录，峰值仍 466.9 MiB，重启 0 次。未启动定时自动化。
