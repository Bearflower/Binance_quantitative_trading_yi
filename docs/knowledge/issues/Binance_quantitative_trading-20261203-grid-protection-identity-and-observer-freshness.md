# 网格终态保护单身份擦除与导出器误判过期

2026-12-03，生产 executor 在北京时间07:25:59发生 `exchange reconciliation failed`，清理第16轮后空仓，但自动恢复持续等待 `protection identity unavailable`。原始异常被旧 reconcile 吞掉，无法确认最初失败类型。12月2日23:24:59的 -1003 与该锁定相隔8小时，不能当作直接因果证据。

根因之一：`record_protection(client_id, 'CANCELED')` 将已有 exchange_algo_id 写成NULL。修复保留已知ID并拒绝冲突ID；历史缺失只从exact clientAlgoId查询返回、所有字段匹配、已终态的STOP_MARKET/MARK_PRICE/BOTH/closePosition保护单恢复ID。所有父单检查通过后原子写入，保留审计元数据。依旧要求完整成交、净仓、全账户普通单/条件单一致，连续两次复核及现有恢复限频，不放宽硬风控。

导出器在等待REST后用收集开始时间比较刚刷新的心跳，会产生负age，误判过期。改用monotonic elapsed推进检查时刻，但快照as_of保留原始采集起点，超过120秒拒绝发布。资金费逐日验证后持久化进度，后续被预算延迟不再丢失前页。

用户流原来只预读一帧，业务回调等待期间后续receive停住，存在心跳饥饿。改为持续接收、有界256事件队列；终态/异常/溢出即时撤销ready，溢出不静默丢弃后继续交易，而进入断线对账。保留60秒空闲核验和30分钟listen-key续期，回调串行处理。

发布必须以真实生产镜像为基底叠加已验证执行模块，保留线上已上线而main尚未含有的历史补丁，以及非执行模块、环境、bind挂载。不得用main全量重建覆盖这些补丁。所有生产模块部署后再比文件摘要。
