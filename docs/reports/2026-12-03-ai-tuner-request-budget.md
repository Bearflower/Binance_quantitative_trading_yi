# AI Tuner IP 预算修复核对记录

**最终状态：已上线并验收通过（北京时间 2026-12-03）。部署代码 d901c474，CI Run 47028711769，DEPLOY_ID=00000601。下面早期阻断记录仅保留为历史。**

## 已核实

- 事件：2026-12-02 23:08:43 UTC 真实 429，IP weight=2422/2400；随后 60s、4.8s、1.3s 为本地冷却拦截，不能误称交易所新增三次 429。
- 原因：旧保护只在超额后暂停，成功响应 IP 权重未参与主动预算；多个 AI 客户端和两个每分钟任务仍可能并发消耗同一 IP。
- 真实风险采样已恢复 VERIFIED_WITH_ACCEPTED_HISTORY，known_breach=null；不回填历史缺槽。
- 修复：AI 进程按 host 排队、250ms 间隔、1800 用量主动等待 61s；兼容已部署共享冷却；队列与 HTTP 合计 75s 上限。签名在等待后生成。实际失败仍阻断，不缓存权益、不降低门禁。
- 生产 Python 3.10：已移除只适用于 3.11 的 asyncio.timeout，使用 wait_for 并增加缺失该 API 的回归测试。

## 本地验证

- 相关回归 96 passed；数据库权限工具测试 69 passed。
- 生产只读权限审计：ok=true，issues=[]，objects_checked=1365（使用仓库工具生成 audit SQL，经 SSH 管道执行，无 apply/GRANT）。
- 编译、git diff --check 通过。
- open-code-review-delegate：5 个可审文件全部复核（100%），另行复核两个测试与两份文档。独立复审发现 GET 继承重试可能延长总期限，已测试先行修复为公开 GET 调用外围总期限，补入口回归。代码审查不等于生产验收。

## CI 门禁反馈

首次最终构建中，AI 镜像通过，HRS 导入 AI engine 被缺失 openai 拦住；生产只读核实同样缺依赖。HRS 并不执行 AI 模块，因此改为仅编译/哈希 AI 文件，AI 镜像仍执行全部实际导入，不向 HRS 安装无关依赖。

## 发布基础镜像漂移

构建期间另一相关发布切换过 AI/HRS，随后已回退。现场再次核实 AI=d06d0bf0 健康生产基线，故废弃基于已回退镜像的构建，重新固定当前健康基础镜像，不夹带已回退改动。

## 前轮发布记录（已停止）

请求预算代码已推送 main。相关回归在吸收并行提交后为 99 passed；生产权限工具测试 69 passed。

CI 47006434398 在当时固定镜像上完整成功，但其基础镜像来自另一项随后已回退的发布，因此该产物废弃，未部署。本次发布计划已恢复固定当前健康生产镜像（AI d06d0bf0 基线），必须重新构建和核验。

当前生产发布阻断：只读库存校验报告 `生命周期登记的接替实例未通过健康检查: trading_system-grid-executor`；该容器为 running/unhealthy，AI Tuner 与 HRS 均 healthy。按照发布门禁，不运行本次 activate；不得把本次代码修复说成生产已生效。

后续：待在途 grid/HRS 修复收口、库存校验通过后，重新只读核实生产镜像/容器身份；如有变化先刷新固定计划、重跑构建。使用当前成功且基础镜像未漂移的产物发布，再完成五层证据、K 线监控和至少两轮采样核验。不要用 f9d50bc4 的废弃镜像发布。


局限：不协调其他容器；共享 IP 若被其他服务耗尽，仍可能发生真实限流。历史缺槽保持真实，不能据本次修复改成已采集。

## 重新发布：门禁恢复后复核

用户确认重新尝试。当前 Grid Executor、AI Tuner、HRS、K线及监控均 healthy；巡检库存 issues=[]。生产基础为 17ef29f3（利润建议恢复版），更新固定镜像，不使用此前废弃产物。重新回归99 passed、编译与 diff检查通过；生产权限audit检查1365对象，issues=[]。本轮只覆盖两个请求预算文件，并按规则重建HRS；等待新CI构建及部署后验收，尚不能据此宣告上线。

## 本轮最终验收（覆盖前述未部署状态）

- 已 push main，CI [47028711769](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/47028711769) 的 Python3.10 测试、AI/HRS镜像、离线核验、冻结bundle均 success。
- 仅切换 AI Tuner 与 HRS；发布脚本返回 complete，旧实例停止、禁自动重启并登记退役。其他在役实例 ID/启动时间受保护。
- 五层全部通过：容器 healthy / RestartCount=0；新镜像 ID与创建时间；两容器 VERSION 均为 d901c474a3c0fd52818eb907891300031ad63ff9 / 00000601 / Run 47028711769；两个文件 MD5 与 SHA-256 一致；真实启动业务日志无模块缺失、权限拒绝、死锁或 traceback。
- AI 风险采样与入场活动采样各成功2轮，两个报告mtime均晚于新容器启动；风险为 VERIFIED_WITH_ACCEPTED_HISTORY，known_breach=null，reasons=[]。观察期间新容器的真实限流/本地冷却警告为0。
- Grid Executor、K线服务、K线监控均 healthy。资金费采集器 ID/启动时间未变，未重启。
- 发布后再审计1365个权限对象，issues=[]；库存校验issues=[]（active32、retired19）。
- 未修改交易参数、风控门禁、覆盖层或历史缺槽；仍不能保证其他进程耗尽共享IP后绝不发生真实限流。

脱敏证据：[postcheck.json](ai-tuner-request-budget-20261203/postcheck.json)。服务器完整私有操作证据：`/root/trading_system/.releases/server-inspection/d901c474a3c0fd52818eb907891300031ad63ff9/`。
