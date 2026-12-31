# Grid executor: explicit USDT risk limits supersede legacy percentages

The live executor retained hard-coded 3% daily loss and 15% drawdown checks from the initial implementation even after the user explicitly confirmed 15 USDT daily loss and 30 USDT historical-peak drawdown. Environment values alone therefore did not describe the effective policy.

On 2026-12-05 the user explicitly requested removal of both additional percentages. The executor now evaluates only positive configured absolute caps, inclusively (`loss >= cap`). Daily baseline, floating equity, historical peak continuity, complete income/transfer evidence and missing-evidence locks remain unchanged. Signal-board price-emergency percentages are a different control and remain unchanged.

Regression coverage includes below/exactly/above each absolute cap, percentage-only losses below both caps, simultaneous breaches, restart/rollover peak continuity, and incomplete evidence. A legacy percentage lock is not automatically reclassified or cleared: release-specific operator recovery requires the new version, exact original lock identity, signed flat/order/stop checks, fresh ALLOW risk evidence, durable ledger equality and an atomic recorded state transition. No daily baseline or peak reset is permitted.

## 后续演进（2026-12-31）

- 只有**纯回撤锁**（`lock_reason` 且 `grid_lock_origin.reason` 同为 `risk: drawdown_usdt`）在 `GRID_AUTO_UNLOCK_RISK_CYCLE=true` 下获得自动解锁路径，机制是新建风险周期（schema 6 `risk_cycle`），见[问题条目](./Binance_quantitative_trading-20261231-grid-drawdown-lock-no-recovery-path.md)与[决策条目](../decisions/Binance_quantitative_trading-20261231-grid-risk-cycle-auto-unlock.md)。
- 本次演进**仅重置峰值口径**（历史峰值 → 当前周期峰值），绝对限额（日亏 15 USDT、回撤 30 USDT）不变；**日基线不放宽**，按北京时间日仍从 `equity_checkpoint` 取，不因新周期重置。
- 仍要求**新鲜可执行信号**才解锁：锁后信号必须可开仓、`executable=true`、`feasibility.feasible=true`、K 线新鲜，并严格晚于锁定时刻与既有 cutoff；旧信号被 `risk_cycle_unlock_cutoff_ms` 挡掉，历史决策不重放。
- 原文的其他要求（不得重置日基线、人工恢复须精确锁身份与签名空仓/挂单/保护证据、不得用平仓或无效信号解锁）不变；本条不重新启用任何已被移除的百分比口径。
