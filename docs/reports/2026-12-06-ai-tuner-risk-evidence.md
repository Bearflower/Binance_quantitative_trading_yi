# 主账户回撤预算证据阻断与重复通知

## 已核实原因

采样最大回撤 0.009419684559387575174846349328，约 0.942%，未超过 5% 预算。风险状态是证据不足 BLOCKED_DATA，而非已实测超预算。

生产风险点仅发现四段大于 300 秒的采样间隔。11 月 28、29、30 日三段已由历史审批 revision=2 精确接受；第四段为 UTC 2026-12-04 05:29:57.231—05:37:10.769（北京时间 13:29:57.231—13:37:10.769），433.538 秒，尚未获批。未找到该段主账户独立权益快照；14 份 HRS 策略证据不含可替代的主账户完整权益观察，不可冒充补证。

当前原生归因水位偶尔追平、偶尔超过现有 120 秒门槛。持续的 classic_sampling_gap 与叠加的 classic_native_watermark_stale 使通知签名改变，旧通知逻辑因此反复发出“新故障”；不是账户回撤在反复超过 5%。

## 修改边界

仅修通知身份：同一已明确的未解决采样缺口边界，叠加已识别的短暂水位/截止后成交待追平时，通知仍归属同一事件。保留逐轮原始 BLOCKED_DATA、完整 reasons 和 risk-health 诊断；不同缺口边界、未知归属冲突、拒绝事实、已知超限仍保持独立告警路径。未改变 5%预算、120 秒时效、300 秒采样门槛、原始收入、审批、参数、覆盖层或风控锁。

历史缺口消除需要补证或对第四段另行明确批准有限容缺，不能从原三段授权自动延长。追加审批如获同意，必须通过已有 compare-and-append 工具保留父 revision/hash、全部原权益及亏损和资金门禁；未获得批准前不得写入。

## 验证与发布

新增回归先红后绿；相关整套 325 passed、6 skipped（既有专用环境测试）。独立通知逻辑复审 39 passed，无重要阻断。
发布范围仅 ai-tuner/HRS，基于各自已部署 c7d71547 镜像的不可变 digest，仅覆盖两个 monitor 模块，保留 HRS 持久 boot 及 fresh-container 回退门禁。HRS 不是 AI 调度器运行环境，编译两个模块并只 import 无调度依赖的 risk_incidents；AI 完整 import 两模块。现有其他发布 profile 保持。

状态：通知修复已部署；用户已明确批准第四段有限容缺，审批版本 3 已追加并被自然采样读取，复核通过。

## 最终上线与真实验证

- 生产源码 `fb0007e6c1b7a1452278dd7a63c3c3de7d3ddcfa`，Actions [47547487829](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/47547487829) 成功，DEPLOY_ID=00000101。两实例 activation=complete、healthy、无重启；HRS 新 generation/单 boot/连续 observed 通过。独立五层验收见 [five-layers.json](risk-evidence-20261206/five-layers.json)。
- 上线后权限审计 1371 对象、issues=[]；6 个策略/风控核心文件摘要保持，30 个受保护实例不变，kline-monitor 正常，见 [business-preservation.json](risk-evidence-20261206/business-preservation.json) 与 [permissions-after.json](risk-evidence-20261206/permissions-after.json)。
- 最近 40 条真实风险点包含两种原因组合；本地只读通知逻辑回放产生一次故障事件，原报告不变，未实际发送消息，见 [production-trace-replay.json](risk-evidence-20261206/production-trace-replay.json)。生产新实例自然采样 as_of 继续推进，三个观察点的 last_delivered_ms 不变，见 [live-observation.json](risk-evidence-20261206/live-observation.json)。迁移到带缺口边界的签名时可能正常通知一次，之后同一事件不反复推送。
- 另观察到共享 IP 预算等待 60.99 秒使整轮 45 秒采样超时，仍按旧规则 BLOCKED_DATA；随后自然样本恢复。未降低 120 秒归因水位时效、300 秒采样间隔门槛或取消既有请求限流。
- 第四段有限容缺的原提案见 [finite-gap-proposal.json](risk-evidence-20261206/finite-gap-proposal.json)，现已按随后用户的明确批准更新为 applied；写入及复核见下一节。


## 用户批准后的有限容缺追加

用户于 2026-12-06 明确批准仅对北京时间 12 月 4 日 13:29:57—13:37:10 这一段追加有限容缺，并要求保留全部已知亏损、预算及风险门禁。执行使用已核实的精确边界 13:29:57.231—13:37:10.769（433.538 秒），不自动扩展到其他空档。

- 写入前确认最新仍为 revision=2 / e5160067…，采样间隔仅有已批三段与本段，没有第五段。生产审批工具包含额外的 exact sampling source 校验；核对字节差异后使用生产原工具，通过管理员 Unix socket 调用，未赋予业务账号管理权限、未输出或复制密码。
- dry-run 成功后用既有 compare-and-append 及事务锁追加 revision=3，SHA256=`06ec701285f2c49f28fb34e6a150948bbc7df9897906f6a21ffc58bfe125cfc1`。保留原 revision 和全部历史权益点。除 revision/effective_at/approval_ref/新增本段例外外，其余审批 payload 完全相同。
- 自然采样读取新审批后 classic_sampling_gap 消失；当轮短暂归因等待仍诚实 BLOCKED_DATA，随后水位自然追平，恢复 VERIFIED_WITH_ACCEPTED_HISTORY、reasons=[]、未解决缺口为空。该状态表示使用获批容缺的观察历史，不声称缺失数据已真实补齐。
- 最大采样回撤前后完全相同：0.009419684559387575174846349328。风险限额仍为主账户 .05、HRS 日 .03／滚动 .06；HRS inception_segment_drawdown_latched 仍在、allowed=false。没有手工发额度、调整参数、清锁或回填采样。
- 复核证据见 [finite-gap-applied-verification.json](risk-evidence-20261206/finite-gap-applied-verification.json)；写入后权限审计仍 ok / issues=[]，见 [finite-gap-permissions-after.json](risk-evidence-20261206/finite-gap-permissions-after.json)。相关校验测试 62 passed、23 skipped（既有一次性数据库环境测试）；生产实际 dry-run、事务写入、历史与门禁复核均完成。

最后复查：healthy_count=4，active_alert=false，原故障事件已按现有连续恢复规则关闭；见 [finite-gap-live-final.json](risk-evidence-20261206/finite-gap-live-final.json)。本次是既有审批追加，不涉及镜像发布或容器重启。
