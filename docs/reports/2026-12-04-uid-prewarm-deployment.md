# UID 冷连接签名修复：上线验收

**状态：已上线并完成验收，北京时间2026-12-04。**

## 原因与修复边界

三次历史-1021均首次重试后恢复，涉及风险采样的新建现货身份客户端。当前生产NTP同步，公开时间探测偏差约8–9ms。历史缺少逐请求RTT，不能由当前校时状态完全排除所有其他因素。

已确定性复现并修复的缺陷：先生成签名、再等待冷DNS/TCP/TLS，6秒建连即会耗尽默认5秒窗口。现在先在同一session无签名读取公开时间、验证响应，再保留原来的签名UID/模式/权限检查。未扩大recvWindow、未缓存身份、不修改重试日志级别或风控门禁。持续网络阻塞或后续时钟异常仍可能触发真实告警。

## 验证与发布

- 最新主分支相关本地测试：150 passed（1条既有Pydantic弃用提示），编译与diff检查通过。
- 独立审查通过；修复了bundle控制文件误补丁、GHCR登录顺序、测试依赖HEAD等发布问题。
- CI：[47253147838](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/47253147838)，准备、10镜像、离线导入/哈希、冻结bundle全部success。
- 部署镜像源码标记：`4a33ee711822a7c7a95276130162076a29a19f7a`；`DEPLOY_ID=00000401`，对应workflow run4 / attempt1。
- 唯一业务文件：`shared/accounting/equity_bridge.py`。逐实例固定生产base，只插入8行预热；AI原有MissingCutoverAnchors会计修复保持可用。未将主分支其他文件整包覆盖到生产。
- 切换：AI、MTPCS原版/激进版、新币、HRS、网格策略/执行器、2个XAU影子实例、execution-facts，共10实例。前两套冻结产物因其他已完成发布改变底座而废弃，没有强行覆盖。

## 上线后五层与业务证据

10实例均通过：运行healthy、RestartCount=0；实际镜像ID/创建时间；实际CI VERSION；逐实例MD5/SHA-256（两种会计源文件变体）；新启动业务日志无模块缺失、权限拒绝、死锁或traceback。

AI风险与入场活动采样各连续3轮完成，报告mtime晚于新容器启动。风险状态VERIFIED_WITH_ACCEPTED_HISTORY，known_breach=null，reasons=[]。新实例观察期间共0条-1021。历史3条告警不删除，不以短观察期承诺永不复现。

发布后权限审计检查1365对象、issues=[]；退役库存issues=[]（active32、retired20）。K线服务/监控保持健康；资金费日程与快照采集器ID及启动时间未改变。

脱敏证据：[postcheck.json](uid-prewarm-20261204/postcheck.json)。完整敏感运行配置/操作日志仅存服务器私有目录：`/root/trading_system/.releases/server-inspection/4a33ee711822a7c7a95276130162076a29a19f7a/`。
