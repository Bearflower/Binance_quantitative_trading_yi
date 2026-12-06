# New-symbol fill coverage and transient HRS source age

A new classic account symbol may have complete recent fills but no proof from the account-mode cutover to the rolling collection window. Whole-account financial reconciliation correctly remains blocked. Do not remove the symbol, assume its earlier history was empty from its listing/first-income date, mark an unqueried cursor complete or narrow the HRS accounting window. Export real native userTrades in at most7day windows; actualempty responses can certify those exact windows.

Keep current income/fill collection first. Bound historicalcatch-up to2windows/run, preserve pending/error diagnostics, retain historical candidates from bothincome andfill facts and rotate only pending work. A persistent historical failure must not stop the hourly live collector. Repeated actualexporter/sink tests verify cursor advancement across process-equivalent runs.

HRS equity capture can take92seconds before publication. A reader may fix its repeatable-read snapshot just before the newer state commits, correctly rejecting the previous source at141seconds under the120second rule. Split stale from noncausal diagnostics. Retry only exactstale in at most3 NEW snapshots (5/20second waits); durable failures remain blocked and no stalepassing result is reused. Preserve the existing short income-writer retry separately. Never widen the120second freshness threshold or postdate old account evidence. Include calculationtime in the900second cadence rather than adding900seconds after completion.

HRS boot claims belong to a process. After a terminated producer rollback, restore its exact original image in a fresh container identity and require independent host admission/own boot/natural observations. Preserve a still-running original process after partial activation. Unused never-started HRS staging objects require exactzero lifecycle proof and private inspection evidence before targeted no-volume removal, otherwise they poison raw producer inventory. Keep started candidates/predecessors and their real history.

## 2026-12-06 修订：先检查来源，再等待发布

12月5日的3次快照与5/20秒等待保留为当日实现历史，不再作为当前恢复方案。12月6日07:26再次出现 exact stale；运行代码要先完成数分钟技术证据读取才检查来源，重试不能快速等待真实提交。真实归档还观察到125.411秒的发布间隔和93.507秒的采集延迟，25秒总等待不能稳定覆盖边界。

修复 `e3ef985f`：`strategies/hrs/acceptance_report.py::build_report` 在技术扫描前校验同一RR快照的来源；`build_report_after_ingestion` 默认有限等待120秒、每10秒重读新事务，可通过 `HRS_ACCEPTANCE_SOURCE_RETRY_SECONDS/INTERVAL` 配置。仅 exact stale 重试，不放宽来源120秒门槛，不复用旧通过报告。收入完整性仍单独短重试，非因果、哈希、未知失败不等待。新失败测试覆盖早判顺序、40秒后真实发布模型和预算耗尽。

验证：本次相关本机整套789 passed、10 skipped，含真实PostgreSQL；Python3.10时间格式及源文件编译通过。生产部署验收仍在进行，不能把本机通过当作生产完成。来源：`/Users/yl/.codex/outputs/daily-remediation-20261206/{freshness.jsonl,full-final-tests.log}`。审查状态：运行修复独立复审通过，部署证据待补。

12月6日生产续证：源2a349e03、CI47590283671通过五层；后继b1a8b799保持本修复相同字节。01:06:32、01:21:32、01:31:54、01:46:45、02:01:45 UTC五份自然报告来源一致且financial READY，无source_error。中间存在已核验发布切换，不把跨进程间隔声称同进程15分钟。真实技术门槛仍0/24，历史扫描和SL/TP确认失败不篡改。
