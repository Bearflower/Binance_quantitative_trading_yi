---
id: Binance_quantitative_trading-20261210-hrs-entry-protocol-rearm-four-layer-defense
类型: decision
项目: Binance_quantitative_trading
标题: HRS 入场协议 rearm 采用「显式授权 + 审计证据 + 链自洽 + 其余证明不放松」四层防线
日期: 2026-12-10
标签: [HRS, 入场协议, rearm, fail-closed, 安全, 受控删除证据]
任务标识: hrs_rearm_host_reboot_2026-12-10
状态: 已采纳
审查: 待审查
---

# HRS 入场协议 rearm 采用「显式授权 + 审计证据 + 链自洽 + 其余证明不放松」四层防线

## 背景

主机重启后 `host_boot_id` / `daemon_epoch` 必然变化，旧边界的认证锚点永久失效，入场协议无法再签发证书。若简单放宽 epoch 校验，则可能被用来「用重启洗白未知运行时」。

## 备选方案

- A：运维手工 INSERT 新 `capture_boundary` 绕过 successor。放弃——绕过全部不变量，不可审计。
- B：删除/放宽 epoch 绑定校验，允许静默变更。放弃——等于放弃认证锚点，未知运行时可直接通过。
- C：保留其余全部证明，仅对 epoch 变更开放**显式授权**通道，并要求可审计证据与链自洽。采用。

## 决策

采用 C，四层防线，并在其上追加受控删除证据例外（第五层）：

1. **显式授权**：`--rearm-authorized-by` + `--rearm-reason` 必须成对、非空、长度受限（64/256）、可打印 Unicode（禁控制字符），共享校验 `validate_rearm_args`。
2. **审计证据**：授权人、理由、前任 epoch 写入新边界 payload 的 `rearm` 字段，落库可追溯；`rearm` 在 `profile_digest` 之前写入，**参与 `profile_hash` 计算**。
3. **链自洽**：publisher `_check_rearm_consistency` 六层校验——首装跳过、`0 < pred_id < 当前 id` 防自引用/造环、全量 facts 定位 predecessor、`predecessor_profile_hash` 链绑定、epoch 相同放行、epoch 不同须完备 rearm（键集合恰 4 个 + 前任 epoch 完全匹配 + 参数合法）。
4. **其余证明不放松**：`account_mode`、`credential_fingerprint`、11 个 guard 哈希、私有原基线 digest、目录审计、writer fence CAS、终止证明全部保持。
5. **受控删除证据（第五层 / 例外，2026-12-10 追加）**：仅当「Docker `docker inspect` 明确报告对象不存在（返回码非 0，且 stdout+stderr 合并转小写后含 `no such object` / `no such container`）」+「显式 `--rearm-accept-deleted`」+「合法 rearm 授权」三者同时成立，才允许对缺失 `stopped` 的历史 admission 采用删除证据；删除证据容器写入 `deleted_predecessors`（排序去重，在 `profile_hash` 之前），**不进入 `retired_ids`**；容器仍存在、网络/权限/超时/其他 Docker 错误、boot claim 晚于 `cutoff` 一律 fail-closed。

**第五层的三层一致（2026-12-10 第二批扩展）**：受控删除证据不再只是 successor 单点能力，而是 successor + publisher + DB 触发器**三层读同一份 payload 字段**：

- **successor（写入）**：生成新边界 `deleted_predecessors`，参与 `profile_hash`。
- **publisher（读取）**：`_deleted_predecessors` 仅对 `list[str]` 返回集合、否则空集 fail-closed；`_observe` 两条放行路径——历史 admission 无 descriptor/无 `stopped` 但命中该集合则不写 `missing`；新容器 admission 要求前驱 `container_id in deleted` 且 `previous.admitted_at <= 新容器 started_at`。
- **DB 触发器（读取）**：`CREATE OR REPLACE trading.guard_entry_protocol_admission()`，前驱无 `stopped` 时要求新边界 `deleted_predecessors` 为数组且 `@>` 前驱 `container_id` + `boundary.id > previous.profile_boundary_id` + `previous.admitted_at <= NEW.producer_started_at`，其余校验不变。
- **闭环**：HRS `run_entry_protocol_registrar` 为 `while True` 重试循环，generation 27 插入后自动 claim 新 generation 的 boot，**无需重启容器**。

## 理由

- epoch 变更只能通过「合法 rearm 证据 + predecessor 绑定」达成，无法手工构造 payload 绕过 publisher。
- 重启只能改变 epoch，无法改变「镜像是否 reviewed、账户/凭证是否同一、历史 admission 是否有终止证明」。
- 自洽校验进共享 `_profile`，同时保护 successor 与 publisher 的 predecessor 链。

## 后果

- 收益：主机重启后可在受控授权下恢复签发证书，且保留完整审计链。
- 技术债：每次重启需人工授权；predecessor 是硬依赖（跨 `source_version` 已放宽到全量 facts，但 predecessor 缺失或 `predecessor_profile_hash` 不符仍 fail-closed）；上线必须创建新容器并先关 restart 才能产生终止证明。受控删除证据另有三项现场依赖：`--expected-container-id` 须用 DB 最新 admission 的完整 64-hex `container_id`（当前运行容器不属于任何 admission）、不同 Docker 版本的「对象不存在」措辞需现场核对是否含 `no such object` / `no such container`、以及**必须先把 DB 触发器迁移应用到生产库**（否则 generation 27 admission 会被旧触发器拒绝）。

## 适用范围与修订

- 适用：`scripts/hrs_entry_protocol_successor.py` / `scripts/hrs_entry_protocol_publish.py` / `database/postgres/migrations/2026-12-10-hrs-entry-protocol-deleted-predecessor.sql`（仅替换触发器函数体，不动表结构）；协议版本与证书结构不变（`entry_protocol_contract.py` 未改）。
- 修订：2026-12-10 首次沉淀；同日追加「受控删除证据」例外（第五层）；同日第二批把第五层从「仅 successor」扩展为「successor + publisher + DB 触发器三层一致」，四层防线本体不变；无替代。

## 关联与证据

- [需求分析](../../plans/2026-12-10-hrs-rearm需求分析.md)（FR-1..FR-7 / INV-1..INV-3）
- [架构设计 §2.1.9/§2.1.10/§3/§8.2](../../plans/2026-12-10-hrs-rearm设计.md)
- [关联问题条目](../issues/Binance_quantitative_trading-20261210-hrs-entry-protocol-host-reboot-permanent-block.md)
- 证据摘要：`validate_rearm_args` 位于 publish；`_check_rearm_consistency(boundary, facts, account)` 六层校验；successor 新增 `container_absent` / `_terminal_evidence` / `deleted_predecessors`；publisher 新增 `_deleted_predecessors`（`list[str]` 否则空集）与 `_observe` 两条放行路径；DB 迁移新增触发器删除证据三条件；两测试文件合计 **154 passed**（本机；第一批 147 含 14 个删除证据用例，第二批 publisher 4 组；DB 触发器测试需 `ENTRY_PROTOCOL_TEST_DSN`，本地不可执行），未部署、未 push。
