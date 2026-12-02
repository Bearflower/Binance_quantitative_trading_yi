# 网格研究核验暴露的 K 线时间与旧收盘质量问题

2026-12-02，尚未部署修正。

官方 Binance USD-M 1m 日归档核验 SHA256 后聚合，与 PG `btc_eth.kline_ethusdt_1h`、15m 对比：将 open_time 解释为 UTC，11 月 27 日样本 38/38 小时和 152/152 个 15m OHLC 精确相同；解释为北京时间则错位。因此该表的朴素时间需要明确绑定 UTC。

`ai_tuner/adapters/grid_adapter.py` 的 collect 以北京时间计算周界线，但 `_fetch_klines_from_pg()` 将这些朴素时间直接用于 UTC 表查询，转换行也未转换到业务时间，存在 8 小时偏移。此前从当前完整历史数据做本地流程预演，没有加上原调度时点的数据可用性截止，不能证明无前视；该项验收须重新标记未关闭。

修正应覆盖 PG 查询边界 UTC 化、返回行时间归一、API 降级边界、warmup 与实际调度时点可见性；应使用非北京时间宿主测试，不能仅补一条“now 带时区”的测试。没有修改其他策略或调整数据库时间值。

11 月 13 日附近旧 PG 数据与官方最终归档另有部分 OHLC 不一致：15m 169/208、1h 42/52。不得把这批旧数据当作逐笔真实市场或校准当前风控的黄金样本；本次历史风险研究采用官方最终归档，单独保留差异，不回写生产历史数据。

详情见 `docs/reports/2026-12-02-grid-realtime-risk-replay.md`。原始数据与校验结果在 `/Users/yl/.codex/outputs/grid-risk-replay-20261202/kline-crosscheck.json`。
