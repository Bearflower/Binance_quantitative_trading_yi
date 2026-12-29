# 账户与交接证据（阶段 0、1、3、4、7 的本地子集）

## F 权益和持仓边界

shared/accounting/equity_bridge.py 仅为看板 classic_position_owner 删除以 classic_open 资金时点作为无条件空仓起点的 SQL 分支。只用账户、品种、切点匹配、exchange_qty=0 的 position_flat_baseline 或调用者已独立验证的 verified_flat_at，拒绝无时区、切点前或成交截止后时间，继续要求完整游标和唯一策略净量。无证明明确未归属，不以最近订单填充。read_anchors 防重复类型、非有限/非正金额及空 UID，保留历史 UID 和原有返回元组契约，不凭 evidence_ref 字符判断原始性，不动历史、原始金额、5% 限额、收益策略或实盘。只增加证明前提。测试临时 PG 缺少单独空仓而存在 classic_open，其他账户或品种、窗口外基准、后补签名基准、重复锚点和既有回放测试。

## M 离线交接核对

scripts/ops/handoff_inventory.py 从已有 check_account_cutover --before-close 的 main 和 grid 两轮 JSON（含日志时仅取最后一行）核对。只读、无网络、不写入，无交易、停机或恢复权限。每文件限 2 MiB，非 JSON、重复键、非有限数、时间戳/身份缺失或格式错均阻断。账户 scope、ID、mode、UID 必须逐轮一致且主网格隔离。两轮每账户间隔至少 5 秒，报告时各样本不超过 120 秒，拒绝未来。签名读取的两个仓位集合按 symbol、positionSide、精确数量一致，空仓须全部仓位、委托、条件单以及 main 返回的 claims/intents 均空。任何非空只报告阻断，当前保护核对复用 verify_exchange，仅作为当时保护诊断。只输出固定类别与计数，不含身份/订单号/原始异常。输出 inventory_clear 只表明这两个时点交易所盘点通过，固定 writers_may_stop=false，缺少全量本地账本、受控维护代次、持续保护与恢复演练时绝不能放行。保留真实历史样本做过期拒绝验证。禁止为测试而请求生产下单。

## 复核与验证

contracts_review 同模型独立设计复核、contract_c 独立代码复核均未发现 F/M 阻断项。实测使用先前脱敏盘点输入，主、网格各自以同一旧文件重复传入两轮，按预期因过期和时间间隔不足等原因拒绝，退出 1。只验证过期拒绝，不能当作两次实时观察。临时库测试还补齐采集器测试连接池租约、同键加解锁与释放断言。报告验证使用当前 exchange-income-v2，新增即使指针和正文同时是 v1 也必须拒绝的断言。正式资金、订单和风控执行路径没有因此放宽。
