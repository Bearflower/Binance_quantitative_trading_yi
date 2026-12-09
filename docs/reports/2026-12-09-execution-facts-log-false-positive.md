# 2026-12-09 execution-facts 采集器日志误报修复摘要

## 告警原文

`❌ 容器 trading_system-execution-facts 日志中发现 1565 个错误(共1565)`。

## 根因

采集器 `scripts/continuous_execution_facts.py` 每 30 秒用 `print(json.dumps(report))` 输出一行周期报告，顶层/嵌套键名含 `error_count`、`error_type`（但无 `level` 字段），被巡检 `grep -i error` 命中后，`ai_tuner/ops/inspection_log_severity.py::severity()` 在无显式级别时兜底返回 `"error"`，健康心跳被整行计成错误。

## 修复规则

仅改分级器，未改巡检忽略正则、未改采集器输出。在 `if level:` 判定块之后新增健康心跳判定，同时满足以下四条才返回 `"info"`：

- 判定为 JSON dict；
- 顶层含 `common_covered_until_ms`；
- 顶层 `complete is True`；
- 顶层不含 `error_type`。

优先级：显式 `level` 仍最高优先；`complete=false` 或存在顶层 `error_type` 仍判 `error`；缺 `common_covered_until_ms` 的普通 JSON 不放宽，仍兜底 `error`。

## 验证数字

- 本地提交 `3c395dd9`（2 文件 +27 行）。
- `tests/test_ai_tuner_mvp/test_inspection_log_severity.py`：27 passed（新增 6 条参数化用例：健康→info、complete=false→error、顶层 error_type→error、attempt 内 error_type→error、缺身份字段→error、level:error 优先→error）。
- `tests/test_shared/test_retry_exception_diagnostics.py`：5 passed。
- `py_compile` 通过；幻觉测试 10 项全部核对通过。
- 生产实测（近 24h 日志重跑分级）：error 由 1669 条降为 33 条，warning 0 条。

## 残留真实事件

剩余约 33 条中，约 14 条为真实周期事件（可归类：10 条 deferred 写锁让位、1 条 FOXCONNUSDT TimeoutError、1 条覆盖滞后、1 条 InterfaceError，其余为同类零散事件），另有约 18 行为 asyncpg「database system is in recovery mode」traceback；计数口径存在少量交叉，故此处按近似值记录。巡检包装器 `/root/inspection/inspection_event_history.py` 链路正常（15 条非完整行）。

## 部署与回滚

仅手动同步宿主文件，未重建容器、未 push、未走 GitHub Actions。服务器 `root@43.156.242.184`（SSH 密钥 `/Users/yl/vscode/inspection_automation/docs/only.pem`）上 `/root/trading_system/ai_tuner/ops/inspection_log_severity.py` 已原子替换：sha256 `d1ed60cd3fd85d0edf98f588caaec581542c76f856eb0dfd2a59a69400dca7b6`、md5 `726116147dd6e603d9d9efab2a6b65b1b1`、权限 `644 root:root`、2624 字节；备份 `inspection_log_severity.py.bak-20261209`。

回滚：用备份覆盖原文件（`cp /root/trading_system/ai_tuner/ops/inspection_log_severity.py.bak-20261209 /root/trading_system/ai_tuner/ops/inspection_log_severity.py`）。

## 未 push 声明

本轮未 push、未走 GitHub Actions、未重建容器；仅手动同步宿主文件，容器内镜像尚未携带该修复。

## 后续待办

- push main → GitHub Actions 重建镜像，方为正式交付。
- 或经确认后继续按需同步宿主文件。
- 本轮未重跑全库巡检；残留真实事件按既有运维跟踪，不在本轮修复范围。
