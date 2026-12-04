# 归因核验通过后在采样等待中过期

2026-12-04复查：risk-health记录两次告警的归因pending和reason均为空，水位年龄227312ms、152846ms。财务回撤0.009419684559387575174846349328，未超5%预算。生产日志10:08:50/10:09:07显示IP请求预算等待61秒/43.69秒，sample_risk跨分钟且调度因max_instances=1跳过。根因为归因ready后账户采集等待预算，apply_attribution_gate末尾检查120秒时效但只写通用pending；不是原生归因模块漏写其返回原因。

修复：仅当账户/审批摘要一致、ready且无pending/rejected/reason、时间类型正确且水位在过去超120秒时，复制归因摘要并标为classic_native_watermark_stale；保留原凭据，异常身份/未来时间/归属问题不标为短暂。整轮经典采样（含核验、归因、财务采集）用asyncio.wait_for限定45秒，超时取消并等待事务/锁清理，保存BLOCKED_DATA或已知回撤的SAFETY_REVIEW；复用既有TimeoutError通知去抖，下轮重新获取新证据。PM不受影响。不增加重试请求、不放宽预算/新鲜度、不伪造ready、不修改源收入或政策。

新增测试先红后绿；现有发布定向套件238 passed、6 skipped（既有专用数据库测试）。独立审查无重要问题。权限审计在服务器使用本次脚本执行（服务器旧脚本不支持--env，本机无Docker daemon），未执行任何权限变更。上线证据待补。
