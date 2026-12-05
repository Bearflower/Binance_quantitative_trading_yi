# 重试日志的严重性与空异常信息

资金费采集器以标准 logging 输出裸消息，巡检无法从 `TimeoutError` 这个类名判断级别。已核实的具体重试模板可以分类为 warning；显式 error 和未知格式必须保持可见，不能泛化为“任何 TimeoutError 都忽略”。

`str(TimeoutError())` 可能为空。记录异常类型和非空兜底时，还需检查巡检的上游关键字过滤：使用 `TimeoutError()` 而非裸 `TimeoutError`，可避免命中既有 `error=<网络异常类名>` 忽略正则。最终耗尽仍为 error，不能仅为消除告警降低级别。

原生资产映射不能从 provider 的 wrapped 合约列表机械推导。XLM 的原生身份由 Stellar 官方说明核实；ZRO 使用 Binance 公告与 provider 一致的合约。未验证备用来源继续禁用；新映射只影响后续采集，不产生历史证据。

本次验证与生产发布阻断见 [修复报告](../reports/2026-12-05-ai-tuner-collector-diagnostics.md)。

## 安静服务的部署验收

健康检查成功但 stdout/stderr 为空，不等同业务失败；也不能直接取消第五层验收。应按现有服务输出核验真实证据，并继续扫描控制台中的导入、权限、死锁和 traceback：

- HRS acceptance：新实例启动之后生成的带时区报告；数据库快照一致、财务 READY、无来源错误。保持 performance_accepted=false，不把运维验收当业绩批准。
- market-cap：新实例自身的 health/collect HTTP 接口；精确验证 registry 数量、XLM/ZRO 正值、身份、来源、新鲜度及无代理/缺失标记。
- direction shadow：原实例确认停止后保存 SQLite 最后小时与固定 profile；新实例自然生成更新且已闭合的小时，10 个唯一策略/币对组合及真实最小 candidate schema 完整。使用只读连接核验，不强制运行回测、不手写或补造记录；自然拒绝入场不构成部署失败。

HRS 使用持久化 boot 身份时，回退必须复用既有 fresh-container 恢复流程，不能启动已消费身份的旧容器。只有健康继任者确认后，才登记本次退役实例。影子服务的只读源码父挂载需复制固定完整目录树并仅替换获批文件，不能只换镜像后忽略挂载遮蔽。
