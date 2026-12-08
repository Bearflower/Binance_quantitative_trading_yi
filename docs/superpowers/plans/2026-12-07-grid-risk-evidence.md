# Grid Risk Evidence Implementation Plan
> Inline execution with executing-plans; user approved the design direction.
**Goal:** 运行安全、可追溯预警与本地对照研究，保留实盘风控规则。
**Architecture:** 账本只读巡检 + schema_meta证据 + 已登记PG审计JSON + 本地冻结回放。
**Tech Stack:** Python/SQLite/PostgreSQL/pytest。

- [x] 为保护巡检、证据捕获、回放费用与空缺门禁编写失败测试。
- [x] 新增 strategies/grid/execution/risk_evidence.py；只读事务快照和幂等决策现场捕获，接入apply_decision包装。
- [x] 新增 ai_tuner/ops/grid_execution_check.py；动态容器挂载路径、心跳、保护与投影资格；接入grid_shadow_check.collect/render并落PG。
- [x] 新增 ai_tuner/research/grid_risk_replay.py，本地文件CLI，拒绝生产执行/缺失输入；确定性候选情景，输出成本和回撤。
- [x] 周度prompt明确盈利口径与研究限制；关联每日PG审计中的证据资格。
- [ ] 专项与相关回归、静态检查、权限审计、独立代码审查。
- [ ] 仅发布已验证任务文件；CI不可变镜像与五层验证，运行实际巡检，核对账本保护。

## 复核修正（2026-12-07 续）
- 修复：无新决策的 PAUSED 定时维护分支误调 `record_safely(store, None, 'after')`，`decision=None` 在 try 外抛 AttributeError，会中断 `PausedPairs.maintain`。已删除该调用，并补回归测试（先在旧代码上失败、修复后通过）。
- 补 docker-compose `grid-executor` 的 `GRID_ACCOUNT_ID` 声明：巡检从执行器容器 `Config.Env` 读取该值并与投影器交叉核对；生产容器当前已有该变量，但仓库 compose 未声明，重新落地 compose 后会丢失。
- 新增测试：暂停态下未确认 reduce-only 的挂单必须报异常、配对覆盖量；周度证据字符串负载/无关联证据分支；容器挂载路径下的账户与心跳采集。

## 生产核对（只读，未改动）
- `trading-grid-shadow.timer` 实际 07:12 运行 `ai_tuner/ops/grid_shadow_check.py`，07:35 由 `trading-daily-digest.timer` 汇总发送。
- `trading.grid_shadow_audit` 已存在，权限清单已登记；因此移除运行期 `CREATE TABLE IF NOT EXISTS` 不影响现有环境。
- 生产 `trading_system-grid-executor` 已声明 `GRID_SUBACCOUNT_MODE=classic`、`GRID_ACCOUNT_ID=grid_pm_ethusdt_01`、自定义 DB/心跳路径；巡检按容器环境动态解析，不写死路径。
- 宿主 `/root/trading_system/ai_tuner/ops/grid_shadow_check.py` 仍是旧版本（sha256 未更新），`/root/trading_system/strategies/` 无 `grid/execution/`。宿主脚本不在镜像里，必须随发布同步。

## 发布物料（待用户复审后执行）
- 镜像：`trading-grid`（含 `strategies/grid/execution/risk_evidence.py`）、`trading-ai-tuner`（含 `ai_tuner/research/`、`ai_tuner/adapters/grid_adapter.py`、`ai_tuner/prompts/grid_user.txt`）。
- 宿主文件（哈希钉住安装）：`ai_tuner/ops/grid_shadow_check.py`、`ai_tuner/ops/grid_execution_check.py`、`strategies/grid/execution/risk_evidence.py`（供 `TRADING_ROOT` 按路径加载）。
- compose：`grid-executor` 增加 `GRID_ACCOUNT_ID`。
- 数据库：无新表/新迁移，`trading.grid_shadow_audit` 沿用已登记对象；发布前执行 `python3 scripts/database_permissions.py audit --env prod`。

