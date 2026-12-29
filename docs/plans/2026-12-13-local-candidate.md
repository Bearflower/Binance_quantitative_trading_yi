# 阶段 3 · Classic 候选链离线回放

[回放脚本](../../scripts/ops/classic_candidate_replay.py) 只读取给定的两份离线文件。临时私有目录承载本批收益回执，退出时清理。持久输出仅限指定目录内的候选报告。没有交易所请求、数据库访问、正式状态写入、调度接线或 READY 出口。仅用合成输入完成了本地验证。

## 使用

从仓库根目录执行，替换文件名并使用本批实际审定的评估毫秒时刻。保存原始两份文件、执行时的代码版本和固定评估时点，以便复核。请将输入和输出放在受限本地目录，远离采样目录、交易状态与版本库。报告内有账户财务数据和原始收益行。

```sh
python -B scripts/ops/classic_candidate_replay.py \
  --anchor /private/review/anchor.json \
  --bundle /private/review/bundle.json \
  --now-ms 1800000061007 \
  --output-dir /private/review/results
```

| 输入 | 约定 |
|---|---|
| 独立起点文件 | 顶层只有整数 `schema_version=1`、`policy`、`prior`。起点须由外部另行审定，严禁把缺失历史补成零或直接用本工具输出充当已审定起点。 |
| `policy` | 沿用[纯评估器](../../ai_tuner/monitor/classic_observation_evaluator.py)的政策字段 `account_id`、`uid_sha256`、`revision`、`receipt_sha256`、`baseline_time_ms`、`baseline_equity_usdt`、`risk_limit_ratio`。 |
| `prior` | 沿用评估器的完整财务前序状态，含原基线、累计损益及净转账、钱包、峰值、最大回撤、处理水位和观察区间。必须显式提供 `known_breach`、`unresolved_sampling_gaps`、`financial_evidence_verified=true`、`policy_revision`、`policy_receipt_sha256` 和原 `evaluation_id`。每一步均复核前序摘要及政策、账户、UID、基线绑定。 |
| 批次文件 | 顶层只有整数 `schema_version=1`、数组 `observations` 和 `income_windows`。每个观察项含 `raw` 及可选的 `attribution`。按原输入顺序处理，先后次序不会自动修正。 |
| `raw` | 完整的 [Classic 采样](../../ai_tuner/monitor/classic_observation.py) v2 记录。复用采样报告校验并从时钟探测原文重算区间。v1、校验失败或接收时间晚于评估时点均停止。 |
| `attribution` | 评估器约定的基线至当前区间归因回执。除检查身份、政策摘要、覆盖、证据摘要格式、ready 和阻断原因外，要求明确提供空数组 `pending`、`rejected`。缺失或不完整时保留该步 `attribution_unverified`，财务有后继仍可继续。 |
| `income_windows` | 数组元素为[完整原始收益回执](../../ai_tuner/monitor/classic_income_windows.py)，含原 `window_id`、绑定、覆盖时间、请求与接收时间、`raw_rows` 和行摘要等全部字段。禁止传入只含经济事件的游标。不得引用评估时点之后收到的回执。 |

输入为 UTF-8 JSON，拒绝重复键和非有限数。起点上限 64 KiB，批次上限 8 MiB，原字节和规范编码均受限。每批 1 至 64 条观察、至多 32 份回执，回执原始行合计至多 5000 条。此限额只用于控制本地工具开销。回执读取器会重复校验本批文件并比较相交区间，未对大规模历史扫描做性能验收。

## 时间与证据

- 令前序水位为 P，当前观察接收时刻加 `offset_upper_ms` 为 L。原读取器接收双闭区间 `[P+1,L]`。适配器向评估器传递 `(P,L]`、相交窗口 ID 列表、区间内全量原始行和规范摘要。转账、零金额和同毫秒的不同事件均保留。观察时间不确定区间内的现金流交给评估器拒绝。
- 原读取器核对覆盖缺口、相交部分冲突和相同行去重。回放另在整条输入链按 `(incomeType, str(tranId))` 查重，包括不相交窗口。本检查无法发现与外部起点之前的历史重复，起点前交易标识和连续性仍需独立复核。
- 财务后继的 `predecessor_id` 必须等于前序 `evaluation_id`。无后继立即停止，报告保留成功前缀和首次失败。后继沿用未消除的采样缺口与已知越线。旧样本保留历史结果，其 `current_eligible` 为假。新样本在评估器内的候选资格也不授予交易权限。
- `classic-candidate-replays/<replay_id>.json` 记录固定 `now_ms`、起点及批次规范摘要、初始评估 ID、政策版本和回执摘要，各步保留样本 ID、归因输入摘要、构造的收益证据和结果。按键排序、紧凑分隔符、默认 ASCII 转义生成规范 JSON，SHA-256 计算时排除对应的自摘要字段。相同报告可幂等重跑，临时文件同步后通过硬链接发布，已有内容冲突时不覆盖。重放须保留输入文件，报告没有复制完整快照和归因正文。
- 摘要仅核对内容一致性，无法认证交易所来源、分页实际完整性、审定者、归因真实性或文件权限。候选内部的财务验证标记来自纯评估器。报告顶层固定 `candidate_only=true`、`shadow_only=true`、`production_verified=false`。本工具未处理正式历史迁移、已批准例外转换、正式消费与生产切换。

退出码 0 仅说明每条观察均有财务后继，可能仍有风险或归因阻断。退出码 1 表示中途无后继，可按报告末步 `result.reasons` 定位。退出码 2 表示参数、输入、起点或文件发布错误，不能据此推断已完成回放。

## 本地回归

Python 3.11.13 合计 112 项通过，含新增 34 项。覆盖两端边界、相交窗口一致与冲突、跨窗重复、转账与零金额、政策和身份漂移、时钟重算、未来回执、采样缺口和已知越线延续、归因缺失、旧观察、失败停链、批次上限、幂等及文件冲突。

```sh
python -B -m pytest -q -p no:cacheprovider \
  ai_tuner/tests/test_classic_{candidate_replay,income_windows,observation,observation_evaluator}.py \
  ai_tuner/tests/test_risk_evidence_observation_report.py
```

## 固定评估时刻

归因水位不得晚于指定评估时刻。提供 observed_at_ms 时还要验证它位于水位与评估时刻之间。违反时保留合法的财务后继，归因标为不可验证，不提升候选资格。旧回执缺少独立生成时刻时只能确认水位，无法证明回执真实生成时间。
