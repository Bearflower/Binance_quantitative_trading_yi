# 正式切换前需完成的设计约束

阶段一仅独立原始观察，不直接填入风险表。后续消费者需把观察请求区间、完整未过滤收入窗口和审批绑定：请求期间任何现金流（即便净额零）均不能声称精确钱包时点；保留真实本地响应时间与交易所时钟边界。经济收入现有采集不覆盖全部TRANSFER/INTERNAL_TRANSFER，不能拿经济cursor替代完整现金流cursor。

按时间顺序消费并保留前驱评估ID、累计收入/净转账、基准、高水位及已知breach；迟到核验的完成时间不得冒充原始采样时间。发布READY仍要求原始观察≤120秒。归因receipt覆盖旧观察需范围证明，不能贴最新receipt或改timestamp。推荐独立append-only observation/evaluation表，权限登记及管理员迁移；切换时固定最后正式点和收据，在账户锁下关闭旧writer，未来点顺序接替。不得把已提交历史随意重评覆盖。

官方算法订单文档已核：历史查询最大1000，小于7天，权重5；单笔ID查询权重1；NEW/TRIGGERING/TRIGGERED需继续刷新，FINISHED可能成交或撤销，不是成交证明。历史start/end筛选字段及终态字段不变性未明确，永久跳过历史窗口证据不足。先完整记录响应（包括没有actualOrderId的订单），已知ID刷新+重叠发现+周期对账；不把空响应/未找到当作无历史。原始窗口模块目前cache_reusable=false。

官方来源（2026-12-06读取）：
- https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade
- https://developers.binance.com/en/docs/catalog/advanced-trading-derivatives-trading-portfolio-margin/api/rest-api/trade
- https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/user-data-streams
- https://developers.binance.com/en/docs/products/derivatives-trading-portfolio-margin/user-data-streams

这些是正式改造的设计约束，尚未实现或验收。原计划24h影子、正式48h门禁保持。
