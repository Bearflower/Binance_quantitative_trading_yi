---
id: Binance_quantitative_trading-20261202-gap-waiver-blocks-denial-publication
类型: issue
项目: Binance_quantitative_trading
标题: 段级临时授权拦住普通拒绝投影落库
日期: 2026-12-02
标签: [HRS, 权益门禁, 拒绝投影, 临时授权]
任务标识: server-inspection-recurrence_2026-12-02
状态: 已解决
审查: 待审查
---

# 段级临时授权拦住普通拒绝投影落库

## 现象与根因

生产报 hrs_equity_denial_not_persisted，error_type 为 ValueError。_deny 构造没有 segment_id 的普通拒绝证据，_projection 无条件进入临时历史缺口授权。授权验证发现账本段身份不匹配后抛出异常，阻止拒绝投影写入。

## 修复

apply_temporary_gap_waiver 只处理已经 ready、非空理由且全部属于 ROLLING_REASONS 的结果。其他拒绝以及正常放行直接发布原结果。原授权身份、哈希、时限和风险边界校验保留。

## 验证

单元测试先复现了错误授权读取。真实 PostgreSQL 测试验证，在已有段级临时授权时仍可发布 local_position_inventory_conflict 拒绝，ready/allowed 均为 false，valid_until 等于 as_of。CI 46828298321 成功，发布 9bcfca70 后验证健康、文件 MD5 与真实日志。8c21e2c8 后继版本继续保留修复。

## 适用范围与来源

适用于段级授权与普通门禁投影共用 _projection 的实现。源码为提交 9bcfca70 的 strategies/hrs/temporary_gap_waiver.py，函数 apply_temporary_gap_waiver。测试位于 tests/test_strategies/test_hrs_temporary_gap_waiver.py 和 test_hrs_equity_service.py。

[完整处理记录](../../reports/patrol-errors-2026-12-02.md)

## 教训

AI 归纳，仅供参考。附加授权逻辑应先核对适用结果，确保原有拒绝状态仍可独立发布。
