# 回撤预算发布操作约定

本目录只生成 CI 候选。完成根任务静态检查、配置检查、风险回归、权限审计及独立审查之前不得激活。生产不构建镜像，不运行回测。

## 审阅输入

`plan.json` 由当前生产只读快照生成并随发布提交审阅：

- `schema_version: 1`；`source_base_sha` 为任务前提交。
- `permission_manifest_sha256` 为生产与发布共同使用的权限契约摘要。
- `changed_files` 为任务基线到发布提交之间全部运行时 Python 变更的路径到 SHA256 映射；新增文件也必须登记。
- `guard_files` 为当前 HRS 主进程精确十一项 guard 的前任摘要，不能增加项。
- `services` 覆盖八个镜像族：`btc-eth`、`btc-eth-aggr`、`new-coin`、`grid`、`hrs`、`ai-tuner`、`data-backend`、`dashboard-api`。每个族可以有多条记录，但 `variant` 必须全局唯一；缺省等于 `name`。
- 每条服务记录包括 `name`（镜像族）、`variant`、`base_image`（该组当前实际 GHCR digest）、`files`（该基础镜像中本次变更源码的前任摘要，新文件为 null）、`containers`。
- `containers` 每项包括 `service`（compose 服务名）、`container`、`container_id`（完整 ID）、`image_id`、`files`（这个运行中消费者的前任源码摘要）。同一变体只允许同一个实际 image ID。各消费者仍独立做 ID、源码和挂载检查。
- HRS 变体可用自己的 `guard_files` 覆盖全局前任 guard；不同实际镜像必须分别构建，不能用主进程的代表镜像覆盖观察器的其他补丁。

`protocol.json` 由激活前最后一次只读快照审阅后放进发布包：`account_id`、`boundary_id`、`profile_hash`、`slot`，以及 `active_pin_hashes`（生产 `.deploy_tmp/*active.json` 的文件名到原始字节 SHA256 映射）、`inspection_inventory_sha256`（`/root/inspection/inspection_container_inventory.py` 摘要）、`compose_files`（有序的 compose 语义基线文件路径）及 `compose_file_hashes`（各文件原始字节摘要）。可选 `consumer_compose_stacks` 按容器保存原 compose 标签中的文件顺序、`hashes` 及已缺失的历史来源。Compose 语义基线使用 CI 跟踪的当前 `docker-compose.yml` 原始字节，审阅后复制到生产私有稳定路径 `/root/trading_system/.ops/hrs-drawdown-budget/semantic-compose-<sha256前12位>.yml`，并在协议中固定路径和摘要。它仅用于本次追加镜像 overlay 的语义比较，不能声称复原全部实际生产配置。只读 `config --format json` 渲染明确启用 `--profile '*'`，因此包括 funding 等 profile 服务；此命令不会启动任何服务。实际运行配置始终来自各原容器的完整克隆；历史风险 overlay 不合并、不丢弃、不覆写。它无需包含凭证。并发部署使任何身份或 pin 漂移时，重新审阅快照；不得绕过 CAS。

原始 baseline 私有文件必须保留在生产。只将其路径作为 `--baseline-path` 传入；不要放入 Git、CI artifact 或公共日志。

## 构建与激活

1. 合并已验证的当前任务提交到 main，dispatch `hrs-drawdown-budget-release.yml`，输入完整 `expected_sha`。
2. CI 按每个实际基础镜像变体构建独立 GHCR digest；验证文件摘要、十一项 guard 和 CI VERSION。合并本次所有 `hrs-drawdown-candidate-*` artifacts 到发布包 `release-candidates/`。其中每个变体一个 JSON receipt，另有共同 `manifest.json` 与 HRS 变体 guard manifest。
3. 仅上传对应提交的发布包，保留原 `.deploy_tmp` pins 和服务配置。不得在生产执行准备器或镜像构建。
4. 通过所有根任务门禁和独立审查后，在生产运行：

```sh
python3 <本次发布包绝对路径>/scripts/hrs_drawdown_release.py \
  --bundle <本次发布包绝对路径> \
  --project /root/trading_system \
  --baseline-path <原始私有基线绝对路径>
```

驱动持有三把既有部署锁，先完成全体消费者 CAS、权限审计及候选创建，再停机接替。HRS 顺序为真实停机证明提交、启动新容器、前瞻 boundary、独立 reviewer admission、真实业务 boot、已沉淀证书。原 baseline 只验证并继承摘要；不重新捕获订单，不写仓位、成交或 boot。所有旧事实及负面区间保留。完整快照、基线校验及 Docker 预核在账户 writer fence 外执行；短事务重新审计 catalog 并比较全部五类不可变输入计数，只做当前容器的最小元数据核验后追加 boundary。返回 `writer_fence_ms`；前缀漂移返回 WAITING 后重新预核。

5. `.releases/hrs-drawdown-budget-<sha>/verified.json` 与每服务验收记录覆盖容器、镜像时间、CI VERSION、文件 SHA256/MD5 和真实启动日志。最终核验 kline 与 kline-monitor，追加本次退役登记，写独立 `hrs-drawdown-budget-active.json`。其他部署 pins 原字节必须不变。新增 immutable `compose.images.json` 逐消费者绑定实际候选 digest，HRS 单 boot 进程保持 `restart=no`，其他服务验收后恢复原 restart policy。新 activepin 登记 `compose_validation_only: true`、语义基线链、追加 overlay 路径及摘要、每消费者原 compose 来源。其全局 `compose_files` 只描述只读语义检查上下文，绝不可作为完整实际运行配置的重建清单；每消费者原实际 stack 与缺失来源继续独立保存，重建必须另行证明完整配置来源。任何后续 scoped release 必须读取并冻结这个新 pin，且在其原实际配置链末尾追加本次 overlay；不能仅沿用历史 ledger/full-regression pins。旧 generic auto 已因 ledger-risk-active pin 阻断，旧冻结 scoped drivers 会因消费者 ID/源码 CAS 漂移拒绝，旧 HRS source 也无法通过新 profile guard。

任何失败会停止候选并保留证据，不自动重启已提交 stopped 的旧 HRS。恢复旧代码也必须走新的前瞻 generation/profile 流程。`blocked.json` 中存在未成功停止的候选时，先处理该阻断。首次候选生成尚未证明实盘接替成功。
