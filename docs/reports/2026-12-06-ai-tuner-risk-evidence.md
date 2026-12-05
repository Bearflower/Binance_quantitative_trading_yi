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

状态：通知修复已部署，历史第四段缺口仍等待单独审批，未写入政策。

## 最终上线与真实验证

- 生产源码 `fb0007e6c1b7a1452278dd7a63c3c3de7d3ddcfa`，Actions [47547487829](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/47547487829) 成功，DEPLOY_ID=00000101。两实例 activation=complete、healthy、无重启；HRS 新 generation/单 boot/连续 observed 通过。独立五层验收见 [five-layers.json](risk-evidence-20261206/five-layers.json)。
- 上线后权限审计 1371 对象、issues=[]；6 个策略/风控核心文件摘要保持，30 个受保护实例不变，kline-monitor 正常，见 [business-preservation.json](risk-evidence-20261206/business-preservation.json) 与 [permissions-after.json](risk-evidence-20261206/permissions-after.json)。
- 最近 40 条真实风险点包含两种原因组合；本地只读通知逻辑回放产生一次故障事件，原报告不变，未实际发送消息，见 [production-trace-replay.json](risk-evidence-20261206/production-trace-replay.json)。生产新实例自然采样 as_of 继续推进，三个观察点的 last_delivered_ms 不变，见 [live-observation.json](risk-evidence-20261206/live-observation.json)。迁移到带缺口边界的签名时可能正常通知一次，之后同一事件不反复推送。
- 另观察到共享 IP 预算等待 60.99 秒使整轮 45 秒采样超时，仍按旧规则 BLOCKED_DATA；随后自然样本恢复。未降低 120 秒归因水位时效、300 秒采样间隔门槛或取消既有请求限流。
- 第四段有限容缺提案见 [finite-gap-proposal.json](risk-evidence-20261206/finite-gap-proposal.json)，仅本地文档，production_policy_written=false。此前仅三段的明确授权不能用于新增第四段；未手工改审批、发额度或清锁。没有主账户独立采样可补证时，继续保持历史缺口阻断，直到用户明确批准该精确范围。
