# Reviewed market-value reconstruction release

Explicitly activated only for the reviewed main account. The private source bundle stays outside Git at the absolute path pinned in plan.json; SHA256 and source field comparisons are mandatory. It contains support transcripts, the original flat snapshot, historical SOL index candle, signed SOL scope transfer and reconciled closing/interval evidence.

This is an approved USDT market-value measurement method, not recovery of Binance's original PM USD/collateral or available-balance fields. The minute price range does not bound unknown differences between those native measurement bases. No raw account_mode_equity anchors are inserted and original timestamps are unchanged.

Legacy capital and raw ATH amounts remain unchanged; additive performance carries losses without ratio shrinking. Current native income coverage/conservation/UID, single-USDT scope and attribution remain required. Deposits do not count as profit, removed SOL does not count as a trading loss, and subsequent withdrawals conservatively reduce remaining advisory headroom. Eligible profit is also capped by realized net income and current available balance.

Account/cutover advisory transaction serializes assessment, all carried upper peaks and durable weekly claim; no publication occurs before successful commit. A receipt replacement inherits previous receipt peaks. The delivery path retains the existing digest outbox behavior; this release does not add external notification dispatch, withdrawals or trading actions.

Two immutable overlays preserve the actual currently deployed AI/HRS bases. HRS rebuild is mandated for every project change; it receives the same source bytes without activating this profit receipt or changing risk configuration. The existing tested release driver is reused with a narrow preparation and actual business-verification adapter. Its original behavior remains the default for the risk-alert release.

Preflight: matching tests with real isolated local PostgreSQL, compile/static workflow validation, predecessor runtime/content pins, configuration and production permission audit. Activate only built immutable images matching source SHA and CI VERSION. Global deployment locks, protected-service checks, rollback and retirement registration remain in force. Postflight includes five layers, file MD5, native-anchor/raw-peak preservation, K-line monitor and a real GET-only profit check in the newly deployed container.

Future release clones must retain both PROFIT_RECONSTRUCTION_* variables and the read-only /app/profit_reconstruction mount. Plain Compose definitions lacking those pins fail closed to missing native evidence; do not fabricate anchors to compensate.
