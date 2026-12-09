---
id: Binance_quantitative_trading-20261209-execution-facts-heartbeat-false-positive
类型: issue
项目: Binance_quantitative_trading
标题: execution-facts 采集器健康心跳被巡检误判为 error
日期: 2026-12-09
标签: [巡检, 日志分级, 误报, ai_tuner]
任务标识: execution-facts-heartbeat-false-positive_2026-12-09
状态: 已修复并发布（Run 48199684771，镜像 423dc4ba）；deploy job 因既有 income-attribution 步骤失败标红，非本次引入
审查: 已审查
---

## 现象与根因

巡检告警原文：`❌ 容器 trading_system-execution-facts 日志中发现 1565 个错误(共1565)`。

采集器 `scripts/continuous_execution_facts.py` 每 30 秒用 `print(json.dumps(report))` 输出一行周期报告，报告的顶层/嵌套键名含 `error_count`、`error_type`（但无 `level` 字段）。该行被巡检 `grep -i error` 命中后进入 `ai_tuner/ops/inspection_log_severity.py` 的 `severity()`；由于没有显式级别，函数在末尾兜底返回 `"error"`，于是健康的周期心跳被整行计成错误。

## 解决与验证

修复仅改分级器，未改巡检忽略正则、未改采集器输出。`ai_tuner/ops/inspection_log_severity.py` 在 `if level:` 判定块之后新增一段判定：同时满足「JSON dict」「顶层含 `common_covered_until_ms`」「顶层 `complete is True`」「顶层不含 `error_type`」四条时才返回 `"info"`。

优先级保持：显式 `level` 仍最高优先；`complete=false` 或存在顶层 `error_type` 仍判 `error`；缺 `common_covered_until_ms` 的普通 JSON 不放宽，仍兜底 `error`。

测试：同文件新增 6 条参数化用例（`test_execution_facts_complete_cycle_is_info_only_when_healthy`），覆盖健康→info、`complete=false`→error、顶层 `error_type`→error、attempt 内 `error_type`→error、`{"complete":true}` 缺身份字段→error、`level:error` 优先→error。结果：该测试文件 27 passed；`tests/test_shared/test_retry_exception_diagnostics.py` 5 passed；`py_compile` 通过；幻觉测试 10 项全部核对通过。

## 修复边界

- 只改 `ai_tuner/ops/inspection_log_severity.py` 的分级逻辑，不动采集器 `scripts/continuous_execution_facts.py` 的输出格式，不动巡检 `grep -i error` 的命中范围。
- 放宽条件严格收窄：`complete=false`（如覆盖滞后）或存在顶层 `error_type`（真实异常事件）仍为 `error`；缺 `common_covered_until_ms` 的普通 JSON 不享受本次放宽。

## 部署与回滚

已推送 main（`3df920e4..423dc4ba`），GitHub Actions Run `48199684771` 的 detect 与 13 个 build job 全绿，`ai-tuner` 镜像重建并 recreate，容器 `/app/VERSION` 为 `GIT_SHA=423dc4ba`、`DEPLOY_ID=00012C01`，容器内分级器 md5 `726116147dd6e603d9d9efab2a6b65b1b1` 与修复文件一致。deploy job 标红，失败点在既有 `income-attribution` 固定发布步骤 `run_income_attribution.sh --current-month`（`reconciliation failed: 经典实盘交易缺少账户身份、切点或数据库`），上一 Run `48038466867` 同一位置同样失败，非本次引入。

此前曾手动同步宿主文件：服务器 `root@43.156.242.184`（SSH 密钥 `/Users/yl/vscode/inspection_automation/docs/only.pem`）上 `/root/trading_system/ai_tuner/ops/inspection_log_severity.py` 原子替换（sha256 `d1ed60cd3fd85d0edf98f588caaec581542c76f856eb0dfd2a59a69400dca7b6`、`644 root:root`、2624 字节），备份 `inspection_log_severity.py.bak-20261209`。回滚方式＝用该备份覆盖原文件，或回退镜像到上一版本。

## 生产实测与残留

近 24h 日志重跑分级：被判 error 由 1669 条降为 33 条，warning 0 条。剩余真实事件含 14 条真实周期事件（其中可归类 10 条 deferred 写锁让位、1 条 FOXCONNUSDT TimeoutError、1 条覆盖滞后、1 条 InterfaceError）与 18 行 asyncpg「database system is in recovery mode」traceback；巡检包装器 `/root/inspection/inspection_event_history.py` 链路正常（15 条非完整行）。本轮未重跑全库巡检。

## 来源

本地提交 `3c395dd9`；测试 `tests/test_ai_tuner_mvp/test_inspection_log_severity.py`；[当日变更](../changelog/2026-12-09.md)、[巡检报告摘要](../../reports/2026-12-09-execution-facts-log-false-positive.md)。
