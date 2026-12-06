# 身份核验连接重建后的签名新鲜度

## 原因核查

生产 AI Tuner 于 UTC 2026-12-05 19:10:08.075904、23:03:04.686942 出现首次重试 -1021，两轮后续采样均完成。周围日志出现短生命周期现货身份客户端。当前服务器 NTPSynchronized=yes；一次公开时间探测 RTT=142ms，server-local 中点约 36ms，偏差区间 [-35,107]ms。历史没有逐请求耗时，不能据当前时钟状态断言两条历史告警的唯一原因。

此前 UID 读取会先无签名预热同一 session，但后续连接重建/连接池等待仍发生在签名之后。本地真实 HTTP 测试强制每次请求重建 TCP，并将建连时间推进 6 秒；旧实现即使预热成功，首个 UID 签名请求仍 -1021，经典权限请求有相同隐患。禁用通用重试后先红，修复后直接成功。

[Binance 时间安全文档](https://developers.binance.com/en/docs/products/spot/rest-api)说明签名请求受 timestamp/recvWindow 共同限制；接收窗口不应被当成绕过传输排队的办法。

## 修复范围

仅为独立只读身份核验 session 安装发送时签名钩子，在 aiohttp 获得连接后、组装实际请求目标前，重新生成 timestamp/HMAC。限制同一 origin、GET、三个现有身份/权限端点、唯一且原本已签名的参数；跨域、写方法、未知端点及重复签名参数在发送前拒绝。公开预热和原 UID/账户模式/API 权限验证继续保留，身份结果不缓存。

不改变通用下单/撤单传输、recvWindow、重试次数或日志级别，不关闭限流、不修改审批/参数/风险门禁。无法消除外部网络或 Binance 收到请求后的任意长阻塞，也不承诺今后永不出现时间类失败。

## 测试与发布准备

整合并行风险影子代码后的相关完整回归 291 passed，1 条既有 Pydantic 弃用 warning，无 skip；独立功能复审 62 passed，无重要阻断。核对实际 aiohttp 3.9.1 源码，send() 使用更新后的 URL；本地真实服务器同时验证重新计算的 HMAC。两个确定性重连用例先红后绿，六个拒绝用例证明未发生 HTTP 发送。

发布沿用既有 10 个身份核验代码消费者；每个固定当前生产镜像 digest，从各自 base 读取并核对原文件 SHA，仅插入本次 helper 与调用，逐字节逆变换证明其他代码不变；派生输出 SHA/MD5 独立固定。只更新 shared/accounting/equity_bridge.py，保留已有生产补丁、HRS boot、事实采集安全空档、配置/挂载及回退保护。其他实例不改。发布前数据库权限审计 ok，1371 对象，issues=[]。

状态：生产发布与独立五层验收已完成，最终结果见下文。

发布复审发现并修正一项生产变体兼容阻断：AI 文件含 MissingCutoverAnchors 及分类校验，其他九实例与仓库基线不同。已改为逐 base 窄补丁，不把统一仓库文件覆盖到 AI；新增测试证明原分类代码逐字节保留、预期输出摘要不符即拒绝。

已保留并行 main 的独立原始风险影子采样提交；发布工具两个新增 profile 的入口和函数均合并保留，并回归 risk-observation 的发布测试。


## 最终发布及业务验证

- 运行提交 `32e27a3735ab180beca9dea9165e97821bac3874`；Actions [47589212688](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/47589212688) 成功，DEPLOY_ID=00000101。发布前已等待并行风险影子提交 ecc88ada 完成切换，重新固定 AI/HRS 的新基线及全部前身源摘要；保留并行任务的新代码和其他生产变体。
- 10 个实例 activation=complete，全 healthy、restart_count=0。独立检查镜像 ID/创建时间、CI VERSION、逐实例派生文件 SHA256/本地固定 MD5、实际业务日志及运行状态均通过，见 [five-layers.json](uid-reconnect-20261206/five-layers.json)。
- AI 新实例 UTC00:53:17 启动，复核至01:03:42，10轮风险采样、11轮活动采样完成，新增 -1021=0。当前风险状态 VERIFIED_WITH_ACCEPTED_HISTORY、reasons=[]，最大回撤 0.009419684559387575174846349328 保留。
- AI 的 MissingCutoverAnchors/read_anchors 分类修复在实际容器中保留；6 个策略/风控核心文件 SHA 不变，受保护实例身份未变，kline-monitor healthy。审批仍为 revision=3 / 06ec7012…，预算 .05/.03/.06 不变，HRS allowed=false 的旧风险锁继续生效。见 [business-postcheck.json](uid-reconnect-20261206/business-postcheck.json)。
- 上线后权限审计仍为 1371 对象、ok=true、issues=[]，见 [permissions-after.json](uid-reconnect-20261206/permissions-after.json)。没有数据库迁移、参数调整、额外有限容缺或手工风险解锁。
- 历史两条重试记录保留。测试证明并消除了重连发生在签名之后这一缺陷；约10分钟观察没有复现，不将该观察扩展为任何网络环境下永不失败的保证。
