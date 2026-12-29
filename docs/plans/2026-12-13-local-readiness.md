# R12 研究准备度核验

2026-12-13 在本地工作树完成审计器与报告修订。当前配置要求在 90 天内覆盖至少 3 类行情状态，两个候选都无法靠继续采集现有信号满足该要求。配置与交易逻辑保持原样。

| 候选 | 证据来源 | 当前可核验范围 | 门槛结论 |
| --- | --- | --- | --- |
| btc_eth_aggressive | `strategies/btc_eth_aggressive/market_state.py` 的 `MarketState`、同目录 `strategy.py` 生成的信号和 `shared/mtpc_signal_persistence.py` 落库的 `trade_signals.metadata.market_state` | 仅 `STRONG_TREND`、`RANGING` 两类。历史 `WEAK_TREND`、回放别名 `TREND` 和未知值均不计入 | 不可达 |
| hrs | `strategies/hrs/strategy.py` 写入 `hrs.hrs_signals` 的字段 | 当前未采集行情状态。方向、评分、信号状态均不能替代 | 不可达 |

## 如何读报告

沿用 `scripts/ai_tuner_mvp.py audit` 的摘要与 JSON 输出。原有 `regime_count` 记录有效信号中实际观测到的当前标签种数，`failures` 保留实测数与门槛，`gaps` 说明不可达原因和当次查询缺口。当前配置下审计完成后应返回 `STOP`、`selected_strategy=null` 和退出码 2。

候选新增两个字段。

- `regime_status` 给出门槛判定。超过已核验的采集能力为 `unreachable`，可达但样本不足为 `insufficient`，满足为 `met`。尚未核实的策略来源为 `unknown_source`，可达但无法查证为 `query_failed`，配置明确为零时为 `not_required`。
- `regime_evidence` 列出要求数、来源、支持标签和实测标签。`status` 区分已观测、无可用标签、未采集、来源未核实和查询失败。缺失行数 `missing_rows` 与非当前标签行数 `excluded_rows` 分开统计，未采集或无法查询时均为 `null`。出现查询故障时仍保留可独立判断的不可达原因。

激进版取 `created_at` 左闭右开窗口，与有效信号使用相同的状态过滤。现有配置只统计 `pending` 与 `executed`。审计器不改阈值、不回填标签、不写入候选选择。后续需先审定研究范围与标签定义，再决定采集或实验方案。

## 本地验证

在仓库根使用项目虚拟环境运行以下离线测试。

```sh
python -B -m pytest -q -p no:cacheprovider \
  ai_tuner/tests/test_readiness_regimes.py \
  tests/test_ai_tuner_mvp/test_{readiness_auditor,db_probe,db_hallucination_guard,kline_coverage,universe_resolver,snapshot_coverage}.py \
  tests/test_ai_tuner_mvp/test_cli.py::TestRunAuditWithStub \
  tests/test_ai_tuner_mvp/test_cli.py::TestRunKlineAuditWithStub
```

149 项通过。另用临时 PostgreSQL 16.15 实例和构造数据执行真实查询，仅连接本机 Unix 套接字。首日含 6 条有效信号，3 条缺失、2 条旧或未知值、1 条强趋势。取消的震荡信号和窗口右端点的震荡信号未进入当日统计。扩展到两日后覆盖 2 类，空窗口实测为 0 类。临时实例已关闭并清理。以上数据只用于验证查询逻辑，未读取生产样本。
