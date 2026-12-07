# AI Tuner GET 签名时机与网格历史窗口修复

## 已核实故障

- UTC12月6日15:14:51、15:28:51、20:00:09三次首次重试 -1021 后采样完成。此前独立 spot 身份连接发送时重签代码在实际容器中仍存在；AI budgeted futures GET 仍在连接池/DNS/TCP/TLS之前签名。日志没有逐端点请求耗时，不能假称已证明三条历史日志均来自某个具体端点。
- 本机真实HTTP确定性复现：预算准入后等待6秒建连，原合约GET会-1021；原始HMAC编码还可能与包含合法 /、: 客户端订单ID的实际查询编码不一致。
- 网格于UTC15:55错误：PG返回159根，整周需要167根；业务周是北京时间 naive，K线服务在UTC容器里存储UTC naive，查询错位8小时。只读正确区间UTC11/29 16:00—12/6 15:00已有167根，预热24根也存在。HTTP latest接口最多100根，不能充当整周历史源；旧“所有数据源不可用”消息混淆了时间区间与源存活状态。

## 修改边界

仅AI budgeted GET在实际连接就绪后重签，使用与HMAC相同的原始查询编码，保留接收窗口、限流、重试、POST授权/查单行为。任务局部传输作用域绑定原始origin，签名/非签名GET跨源跳转均拒绝；已知PM公开行情直接fapi路径保持。复审拦下跨源跳转清空query绕过校验的问题后补了双HTTP服务负例，目标未收到任何HTTP或APIKey。

遇到400/-1021另记info诊断：host、端点路径、实际签名年龄和传输耗时；不记录query、APIKey、secret、签名、客户端订单ID或原响应消息。原API异常仍抛出，继续原有warning/最终失败流程，不为消除告警降级或屏蔽失败。

网格显式将北京时间业务区间转换为UTC查询btc_eth.kline_ethusdt_1h，返回时间统一UTC后做逐小时、无重复、完整覆盖检查；HTTP过滤也使用显式UTC，避免机器时区影响。预热区间同口径，不接受未闭合小时或错位行情。历史源不足仍阻断，不扩大latest上限或用当前行情冒充历史。

## 验证

完整相关回归258 passed。强制6秒冷连接、HMAC原始字节、跨域跳转、诊断脱敏与原错误传播、POST不变、北京时间167小时周窗口、预热/缺口拒绝均覆盖；原故障测试先红后绿。

从生产只读导出同一历史窗口公开K线后，全部在本机验证：167根+24根预热、三个模拟场景均成功生成。没有在服务器回测，未调用LLM或写参数/建议。见 [local-grid-data-validation.json](timing-grid-20261207/local-grid-data-validation.json)。

## 发布范围及现场记录

仅AI Tuner/HRS两个固定生产镜像，各覆盖request_budget.py和grid_adapter.py，原文件摘要与当前仓库基线一致。HRS不运行AI调度器且没有openai/pydantic，保留两源文件编译/摘要核验与真实HRS启动/持久boot门禁，不为本次安装AI依赖；其他服务不动。权限审计1371对象ok，见 [permissions-before.json](timing-grid-20261207/permissions-before.json)。

另核实AI旧实例有两次历史512MiB cgroup OOM（北京时间12月6日10:13、10:18），当前已稳定运行约23小时，采样和health正常，RSS观测417.7MiB/512MiB。不是本次三条时间戳重试造成的当前CrashLoop；现有前身健康门禁未放宽，后继实例必须0重启。本次不更改内存上限；内存峰值根因保留独立待办，不冒称已修复。

## 已上线验证

代码提交 `76c6c8c6cca7ad64a39fd9f17e3eba1fbf06e978`，CI [47732039556](https://github.com/Bearflower/Binance_quantitative_trading_yi/actions/runs/47732039556) 全通过，DEPLOY_ID=`00000101`。以main推送后手动构建的两个固定base最小覆盖镜像经GHCR拉取上线；旧实例登记退役，保留恢复证据。首次stage被并发HRS发布锁正常拒绝，未停止或切换任何实例；该发布完成释放锁后才取得锁继续。

北京时间12月7日09:59:48 HRS、10:01:05 AI Tuner启动，均healthy、0重启，镜像创建时间/固定digest/CI版本/两个关键文件MD5/真实业务日志五层核验通过。HRS通过自身generation、唯一boot和至少两条无负面连续观测门禁。见 [five-layers.json](timing-grid-20261207/five-layers.json)。

生产只读连接明确设置并核验transaction_read_only=on：原故障窗口167根小时线、24根预热完整，UTC起点11月29日16:00、末根12月6日14:00，右边界15:00不包含。生产不运行模拟，仅本机冻结行情验证三个场景。核验辅助脚本首次直接返回asyncpg.Record，而应用DatabaseManager.fetch_all实际返回dict，导致辅助脚本无法正确转换；改成与应用相同的dict口径后通过，未把该辅助错误当作新产品故障。见 [business-after.json](timing-grid-20261207/business-after.json)。

权限审计上线前、stage/activation/finalize及独立上线后均通过，1371对象、issues=[]。30个保护实例身份/启动时间和6个核心文件摘要保持；K线监控健康。第3版有限容缺receipt、5%账户预算、HRS3%/6%阈值、已知最大采样回撤与HRS起始区间锁均保持，未更改策略参数、额度、覆盖层或任何历史事实。

本次短窗口无-1021不足以保证未来网络或时钟故障不再发生；保留原始失败与重试，并补脱敏诊断供后续按端点、签名年龄和传输耗时定位。

发布前另一项已合并HRS锁修复更新了两个生产实例；本次重新捕获最新base digest/实例ID，两个目标源码旧摘要仍与基线一致，保留其他镜像层。回退逻辑已分别验证既有历史重启计数与新重启事件，停止旧实例先禁自动重启、通过固定基线健康核验后恢复原策略。独立复审258 passed，无已知阻断。

北京时间10:03:40完成独立自然运行复核：3轮sample_risk、3轮sample_classic_observation均executed successfully，启动后-1021、Traceback、原网格源错误均0；两实例仍健康0重启。见 [business-preservation.json](timing-grid-20261207/business-preservation.json)。该证据仅覆盖本次短观察窗口。
