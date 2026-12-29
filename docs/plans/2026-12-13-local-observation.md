# 阶段 0 与 7 的离线交接和观察核对

本次只用合成数据验证了检查器。未接入服务器、启动定时采样、写入维护状态、切换执行器或触发订单。当前没有全写入者维护回执，也没有实际的连续观察期证据。两个工具的退出码 0 只表示指定输入符合对应离线检查范围。均不授予停写或恢复实盘权限。

## 阶段 0 核对维护代次

从仓库根目录读取已经存在的文件。下列参数为文件名示意。

```sh
python scripts/ops/handoff_inventory.py \
  --main main-1.json main-2.json --grid grid-1.json grid-2.json \
  --manifest manifest.json --receipts round-1.json round-2.json
```

账户输入沿用 [账户与交接证据](2026-12-13-account-evidence.md) 的签名盘点格式，每账户至少间隔 5 秒，所有盘点、写入者回执和账本读回均须在报告前 120 秒内。只有四个盘点文件时保留旧命令行为，输出 `mode=inventory_only` 和 `maintenance_consistent=false`。提供任一维护参数即要求两者齐全，每份文件上限 2 MiB，读取或格式异常失败，输出不含原始账户和路径。

以下是新增的离线交换格式，现有交易进程尚未生产此类回执。清单和两轮回执的顶层都为 `schema_version=1`、`main`、`grid`。时间均为带时区的 ISO 8601 字符串。

| 位置 | 各账户必填内容 |
|---|---|
| 独立清单 | `account_id`、`exchange_uid_sha256`、`mode` 匹配盘点，`generation` 为该账户的正整数代次，`persisted_at` 为落盘时点，`writers` 将每个写入者名映射到预期运行实例标识 |
| 每轮回执 | `inventory_sha256` 为该账户本轮盘点最后一行 JSON 原始 UTF-8 字节的 SHA-256，去掉行末换行，不重排字段。`state=MAINTENANCE`，`generation` 匹配独立清单，`observed_at` 为盘点后的账本读回时点，另含 `writers`、`ledger` |
| 回执内的 `writers` | 键集合与独立清单相同，逐项包含 `runtime`、`generation`、`acknowledged_at`、`deny_new_risk=true`、`restart_fail_closed=true`。必须在盘点前完成，首轮不早于落盘，次轮晚于首轮账本读回 |
| 回执内的 `ledger` | `all_symbols=true`、`cursor_complete=true`。非零持仓、未结委托含条件单、认领、未释放意图和未知提交的计数 `positions`、`open_orders`、`claims`、`entry_intents`、`unknown_submissions` 均为整数零。`fill_watermark_sha256` 汇总全账户成交游标，两轮必须一致 |

清单应独立盘点执行进程、补单、自动分配、审批和定时任务等所有写入途径。核对器只能检测清单与回执的差异，无法识别两者共同遗漏的进程，也无法验证真实签名、持久化围栏或重启行为。落盘时点允许早于本轮复核。任何非空持仓或订单仍阻断，即使当时有足量保护。当前保护、备份恢复和旧实例失效还需要独立核验。

## 阶段 7 核对观察报告

```sh
python scripts/ops/observation_check.py \
  --shadow shadow.json --cutover cutover.json \
  --resources samples.jsonl --record record.json
```

1. 前两份输入使用 [Classic 原始采样工具](../../scripts/risk_evidence_observation_report.py) 生成的 JSON，分别对应至少 24 和 48 小时。同一账户、同一 UID，前窗结束与后窗开始均为切换毫秒时刻。核对请求跨度、实际样本跨度、版本数量、边界与内部 P99 均小于 120 秒、最大间隔不超过 300 秒以及失败和缺口清单。窗口结束后 120 秒内生成的归档报告可以保留，重新计算的报告须在当前 120 秒内，拒绝未来时点。
2. 资源文件每行是 [资源工具](../../scripts/ops/resource_baseline.py) 的一份完整 `sample --docker --mount /` 输出。首个末点在 48 小时窗口结束后 1 小时内，其后相邻末点间隔最多 1 小时，实际首末点至少相隔 7 天。最后一个末点须在当前 120 秒内。每份报告、记录和资源单行上限各 8 MiB，最多 20,000 行。以上频率和文件限额为本地检查约定。
3. 沿用资源工具的主机、挂载、容器和计数器核验，重算每段短测及段间差分。缺失、单调时钟跳变、容器变更、重启、OOM 都会阻断。计划内重启也要分段另行复核。每个末点向前取跨度至少 48 小时的最近起点，按净消耗线性外推 30 天的根盘字节和 inode，保留最差窗口并核对剩余空间，另核对全期净消耗。短测最高忙碌率和容量数字只描述所给样本，不能替代分项资源预算、全机峰值、归档恢复及更长期的增长模型。
4. 补充记录 `record.json` 使用新增的离线格式。包括 `schema_version=1`、`cutover_ms`、三个完整输入文件的原字节 SHA-256 小写十六进制摘要 `shadow_sha256`、`cutover_sha256`、`resources_sha256`，以及正整数 `shadow_comparisons`、整数零 `shadow_writes` 与 `shadow_mismatches`。数组 `events` 每项有 `kind`、带时区的 `observed_at`、`status=completed` 与不重复的 `receipt_sha256`。要求资源窗口内连续七个北京时间日期的上午批次 `morning`，至少一次 `maintenance`，另有 `archive` 或 `release`。

补充记录的比较计数和场景摘要需要另行核对来源。检查器不读取真实场景回执正文，无法证明无交易、对应任务确实运行或财务连续性。原始报告仅覆盖 Classic 采样，稀疏健康事件不能证明正式风险服务可用。自然日周月任务、发布及回退、保护和当前准入仍需分别审核。即使 `consistent=true`，输出也固定为 `production_verified=false`、`writers_may_stop=false`、`trading_may_resume=false`。

## 本地回归

Python 3.11.13 执行下列命令，共 88 项通过。其中新增和原有交接、观察检查共 43 项，其余为既有采样与资源测试。使用合成逐分钟记录调用原报告生成器，覆盖两窗与七日序列。负向覆盖跨代次、回执重用、漏写入者、未知提交、时间异常、混合账户、缺口、资源缺行、重启、OOM、容量不足和摘要不一致。测试未使用生产输入，也没有等待真实观察窗口。

```sh
python -B -m pytest -q -p no:cacheprovider \
  tests/test_scripts/test_{observation_check,handoff_inventory,resource_baseline}.py \
  ai_tuner/tests/test_risk_evidence_observation_report.py
```

## 跨窗口检查

原始报告增加 first_observed_ms 和 last_observed_ms。缺任一字段时须重算，不从请求时间猜测。核对实测跨度、两端留白、nearest rank 的 P99 所允许的总跨度。切换前后用两端真实采样时刻相减，300 秒允许，超过 1 毫秒也拒绝。两个窗口各自在边缘空 300 秒的合计 600 秒反例已纳入回归。
