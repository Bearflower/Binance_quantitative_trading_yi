---
id: Binance_quantitative_trading-20261210-hrs-entry-protocol-host-reboot-permanent-block
类型: issue
项目: Binance_quantitative_trading
标题: 主机重启致 host_boot_id/daemon_epoch 失效，HRS 入场协议永久 BLOCKED_DATA
日期: 2026-12-10
标签: [bug, HRS, 入场协议, fail-closed, 主机重启, rearm, 证书]
任务标识: hrs_rearm_host_reboot_2026-12-10
状态: 待复查
审查: 待审查
---

# 主机重启致 host_boot_id/daemon_epoch 失效，HRS 入场协议永久 BLOCKED_DATA

## 现象

- 2026-12-09 主机重启后，HRS 入场协议持续 `BLOCKED_DATA`，无法再签发证书。
- publisher 每轮观测对运行中容器实测的 `host_boot_id` / `daemon_epoch` 与旧 `capture_boundary` payload 记录值比较，持续判 `continuity_gap`（[hrs_entry_protocol_publish.py `_observe`](../../../scripts/hrs_entry_protocol_publish.py#L297-L302)）。
- 运行时已自动 rearm 到 admission generation 26，但每个 admission 仍引用旧边界（id=331434），故仍被旧锚点卡死。
- 旧边界信息（已核实采信）：id=`331434`、release_sha=`cd34e3cb82b752a4acfc8dac76966fc508d0cf6f`、profile_hash=`62e5dca0c5b35a137201b94f0f929e54859379b352ff076f1640dc014512e35f`、slot=`38b155d8-9904-411b-a708-73fc64819588`；重启前的 `host_boot_id` / `daemon_epoch` 已失效。

## 根因

1. `host_epoch` 绑定**主机 boot id**（`/proc/sys/kernel/random/boot_id`）与 **dockerd 进程实例**（`/proc/<pid>/stat` starttime 参与哈希，见 [hrs_entry_protocol_host.py](../../../scripts/hrs_entry_protocol_host.py)）。主机重启后二者必然变化。
2. 旧 successor 对 `account_mode` / `credential_fingerprint` / `host_boot_id` / `daemon_epoch` **四项全等**强校验，epoch 变化即恒拒绝；而边界表 append-only、旧边界不可改，故无任何正常路径产出新边界。
3. publisher 形状校验只校验格式（UUID / 64 hex），不校验新边界自身链路自洽；若无额外校验，手工构造 payload 可绕过。
4. 上线序列存在隐藏约束：`DockerInstallation.prepare` 要求**运行中、healthy、`restart_count==0`** 的容器；publisher 仅在容器 `restart_disabled=True` 时写 `stopped` 终止证明；重启同一容器 ID 不变。故「停 HRS → 跑 successor → 启 HRS」不可执行。

## 解决

- successor 新增 rearm 三分支（epoch 变+授权 / epoch 变+无授权 / epoch 未变+传 rearm），显式授权参数 `--rearm-authorized-by` / `--rearm-reason`，证据写入新边界 payload 的 `rearm` 字段并纳入 `profile_hash`。
- publisher 新增共享 `validate_rearm_args`、`_check_rearm_consistency(boundary, facts, account)` 六层自洽校验（首装跳过 / 自引用与更大 id 防御 / 全量 facts 定位 predecessor / `predecessor_profile_hash` 链绑定 / epoch 相同放行 / epoch 不同须完备 rearm 且参数合法）。
- 上线序列校正为：只读预检 → `docker update --restart=no trading_system-hrs` → `docker compose stop hrs-strategy` → 等 publisher 写 `stopped` 并 SQL 验证 → `docker compose up -d --force-recreate hrs-strategy` 等 healthy → 跑 successor（显式授权）→ 观察 publisher 恢复。
- 受控删除证据（FR-6/FR-7）：容器已被 Docker 删除、无 `stopped` 时，仅当「`docker inspect` 返回码非 0 且输出含 `no such object`/`no such container`」+ 显式 `--rearm-accept-deleted` + 合法 rearm 授权三者齐备，才采用删除证据；`deleted_predecessors` 排序去重写入 payload 并参与 `profile_hash`，不进入 `retired_ids`；容器仍存在、网络/权限/超时/其他错误、boot claim 晚于 `cutoff` 一律 fail-closed。
- 第二批扩展为三层一致：publisher `_deleted_predecessors`（`list[str]` 否则空集）+ `_observe` 两条放行路径；DB 迁移 `guard_entry_protocol_admission` 三条件放行；HRS registrar 自动 claim generation 27、无需重启。上线序列前追加「应用 migration 并确认 `migration_applied=true`」。

## 验证

- 本机测试：`tests/test_scripts/test_hrs_entry_protocol_successor.py` + `tests/test_scripts/test_hrs_entry_protocol_publish.py` 合计 **154 passed**（含自引用、更大 pred id、`profile_hash` 链不符、跨 `source_version` predecessor、锁内异常回滚，以及 14 个删除证据用例；第二批 publisher 新增 4 组删除证据放行/fail-closed 用例）。DB 触发器测试需 `ENTRY_PROTOCOL_TEST_DSN`，本地不可执行，上线前用服务器只读 SQL 验证。
- 代码位置：[hrs_entry_protocol_successor.py](../../../scripts/hrs_entry_protocol_successor.py) 的 `SuccessorBlocked` / `_resolve_rearm` / `succeed`；[hrs_entry_protocol_publish.py](../../../scripts/hrs_entry_protocol_publish.py) 的 `validate_rearm_args` / `_check_rearm_consistency` / `_deleted_predecessors` / `_observe`；迁移 [2026-12-10-hrs-entry-protocol-deleted-predecessor.sql](../../../database/postgres/migrations/2026-12-10-hrs-entry-protocol-deleted-predecessor.sql) 的 `guard_entry_protocol_admission`。
- **未部署、未 push**；服务器现场值（baseline/guard-manifest 路径、当前 GIT_SHA、slot、旧 admission container_id）与上线验收**待现场确认**，文档侧未独立复跑生产库。

## 适用范围与修订

- 适用：HRS 入场协议 host 侧脚本 `scripts/hrs_entry_protocol_successor.py` / `scripts/hrs_entry_protocol_publish.py`，以及 DB 触发器迁移 `database/postgres/migrations/2026-12-10-hrs-entry-protocol-deleted-predecessor.sql`（仅替换函数体）；`entry_protocol_contract.py` 未改。
- 不适用：install 首装路径（rearm 不走 install）；镜像内策略代码。
- 修订：2026-12-10 首次沉淀；同日追加受控删除证据（FR-6/FR-7）与 147 passed 实测；同日第二批扩展为 successor + publisher + DB 触发器三层一致、154 passed；无替代条目。

## 教训

- 「认证锚点绑定主机实例」的协议必须显式设计**重启后的恢复路径**，否则 append-only 边界 + 全等校验会把系统永久锁死（AI 归纳，仅供参考）。
- 恢复路径不能只看「停/启容器」两个命令：要同时核对**运行中容器前置条件**、`restart_disabled` 才能写终止证明、以及「新容器 ID」要求（AI 归纳，仅供参考）。

## 关联

- 本地补充来源: 无（本次未生成 handoff）
- 持久证据: [需求分析](../../plans/2026-12-10-hrs-rearm需求分析.md)、[架构设计 §8.2 上线序列](../../plans/2026-12-10-hrs-rearm设计.md)
- 必要证据摘要: 旧边界 id=331434 与 profile_hash；publisher `_observe` 的 epoch 比较与 `deleted_predecessors` 两条放行路径；`_event` 写 `stopped` 需 `restart_disabled=True`；`DockerInstallation.prepare` 需运行中容器；`container_absent` 仅认 `no such object`/`no such container`；DB 触发器三条件放行；154 passed 为本机实测（DB 触发器测试需 `ENTRY_PROTOCOL_TEST_DSN`，本地未执行），生产未验证。
- 相关: [决策：四层防线](../decisions/Binance_quantitative_trading-20261210-hrs-entry-protocol-rearm-four-layer-defense.md)
