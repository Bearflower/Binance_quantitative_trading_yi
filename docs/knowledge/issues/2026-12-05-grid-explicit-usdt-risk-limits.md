# Grid executor: explicit USDT risk limits supersede legacy percentages

The live executor retained hard-coded 3% daily loss and 15% drawdown checks from the initial implementation even after the user explicitly confirmed 15 USDT daily loss and 30 USDT historical-peak drawdown. Environment values alone therefore did not describe the effective policy.

On 2026-12-05 the user explicitly requested removal of both additional percentages. The executor now evaluates only positive configured absolute caps, inclusively (`loss >= cap`). Daily baseline, floating equity, historical peak continuity, complete income/transfer evidence and missing-evidence locks remain unchanged. Signal-board price-emergency percentages are a different control and remain unchanged.

Regression coverage includes below/exactly/above each absolute cap, percentage-only losses below both caps, simultaneous breaches, restart/rollover peak continuity, and incomplete evidence. A legacy percentage lock is not automatically reclassified or cleared: release-specific operator recovery requires the new version, exact original lock identity, signed flat/order/stop checks, fresh ALLOW risk evidence, durable ledger equality and an atomic recorded state transition. No daily baseline or peak reset is permitted.
