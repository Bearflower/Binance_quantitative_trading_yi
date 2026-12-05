# 重试日志的严重性与空异常信息

资金费采集器以标准 logging 输出裸消息，巡检无法从 `TimeoutError` 这个类名判断级别。已核实的具体重试模板可以分类为 warning；显式 error 和未知格式必须保持可见，不能泛化为“任何 TimeoutError 都忽略”。

`str(TimeoutError())` 可能为空。记录异常类型和非空兜底时，还需检查巡检的上游关键字过滤：使用 `TimeoutError()` 而非裸 `TimeoutError`，可避免命中既有 `error=<网络异常类名>` 忽略正则。最终耗尽仍为 error，不能仅为消除告警降低级别。

原生资产映射不能从 provider 的 wrapped 合约列表机械推导。XLM 的原生身份由 Stellar 官方说明核实；ZRO 使用 Binance 公告与 provider 一致的合约。未验证备用来源继续禁用；新映射只影响后续采集，不产生历史证据。

本次验证与生产发布阻断见 [修复报告](../reports/2026-12-05-ai-tuner-collector-diagnostics.md)。
