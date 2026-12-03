# AI Tuner IP 预算修复核对记录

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

## 发布记录

发布前状态：尚未 push / 构建 / 部署；后续以补充验收记录为准。必须核验两容器的状态、镜像 ID/创建时间、CI VERSION/DEPLOY_ID、关键文件 MD5、真实业务日志，以及 kline-monitor / kline-service 和采样恢复。

局限：不协调其他容器；共享 IP 若被其他服务耗尽，仍可能发生真实限流。历史缺槽保持真实，不能据本次修复改成已采集。
