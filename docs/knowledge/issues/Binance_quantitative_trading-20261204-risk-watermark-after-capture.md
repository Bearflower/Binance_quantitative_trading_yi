# 归因核验通过后在采样等待中过期

2026-12-04复查：risk-health记录两次告警的归因pending和reason均为空，水位年龄227312ms、152846ms。财务回撤0.009419684559387575174846349328，未超5%预算。生产日志10:08:50/10:09:07显示IP请求预算等待61秒/43.69秒，sample_risk跨分钟且调度因max_instances=1跳过。根因为归因ready后账户采集等待预算，apply_attribution_gate末尾检查120秒时效但只写通用pending；不是原生归因模块漏写其返回原因。

修复：仅当账户/审批摘要一致、ready且无pending/rejected/reason、时间类型正确且水位在过去超120秒时，复制归因摘要并标为classic_native_watermark_stale；保留原凭据，异常身份/未来时间/归属问题不标为短暂。整轮经典采样（含核验、归因、财务采集）用asyncio.wait_for限定45秒，超时取消并等待事务/锁清理，保存BLOCKED_DATA或已知回撤的SAFETY_REVIEW；复用既有TimeoutError通知去抖，下轮重新获取新证据。PM不受影响。不增加重试请求、不放宽预算/新鲜度、不伪造ready、不修改源收入或政策。

新增测试先红后绿；现有发布定向套件238 passed、6 skipped（既有专用数据库测试）。独立审查无重要问题。权限审计在服务器使用本次脚本执行（服务器旧脚本不支持--env，本机无Docker daemon），未执行任何权限变更。上线证据见下文。

## 最终发布与真实运行

源码6c4d409d7fc19a6b8384b372b518c80426e56845，CI47251399553成功，DEPLOY_ID=00000401。AI于北京时间10:28:05启动，HRS同步替换；镜像、VERSION、源码SHA256/MD5、业务日志、健康与退役登记门禁均通过，权限前/中/后审计通过，无既有健康异常。AI/HRS/kline-monitor均健康且无重启。

上线后真实三轮1796351303154→1796351351118→1796351429751：正常→水位短暂阻断→恢复正常。短暂阻断原因明确classic_native_watermark_stale，原生覆盖链短暂退回旧边界（未忽略失败游标），没有发故障或恢复通知。下轮正常水位追平，事实阻断未被伪装READY。通知last_delivered_ms仍为上线前1796350383261；没有手发消息。采样各自按轮执行，没有sample_risk实例上限跳过。

两类问题须区分：这次修复消除已知短暂数据抖动的即时故障/恢复刷屏，并限制采样等待积压；无法承诺交易所/跨容器共享IP和原生采集永不延迟。若真的持续3轮至少120秒未恢复，仍须告警，不应关闭。真实风险/身份/归属异常仍立即告警。

证据：docs/reports/ai-tuner-watermark-20261204/{permission-before.json,reproduction.json,verified.json,postcheck.json}；服务器/root/trading_system/.releases/risk-alerts-6c4d409d7fc19a6b8384b372b518c80426e56845。净收入、原始报告、审批政策、5%预算、120秒时效、交易权限均未修改；未在生产回测。
