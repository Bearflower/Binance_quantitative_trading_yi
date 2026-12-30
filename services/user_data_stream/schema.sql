-- User Data Stream 本地证据库（SQLite，幂等）
-- 仅保存公开事件结构（订单/持仓/成交），不保存 apiKey/secret/listenKey 明文。

CREATE TABLE IF NOT EXISTS stream_events (
  event_id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  event_time_ms INTEGER NOT NULL,
  transaction_time_ms INTEGER,
  symbol TEXT,
  order_id INTEGER,
  trade_id INTEGER,
  client_order_id TEXT,
  dedupe_key TEXT NOT NULL,
  raw_json TEXT NOT NULL,
  received_at_ms INTEGER NOT NULL,
  UNIQUE(account_id, dedupe_key)
);

CREATE INDEX IF NOT EXISTS idx_stream_events_type_time
  ON stream_events(account_id, event_type, event_time_ms);
CREATE INDEX IF NOT EXISTS idx_stream_events_symbol_time
  ON stream_events(account_id, symbol, event_time_ms);
CREATE INDEX IF NOT EXISTS idx_stream_events_order
  ON stream_events(account_id, order_id);

CREATE TABLE IF NOT EXISTS stream_connections (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id TEXT NOT NULL,
  listen_key_fingerprint TEXT NOT NULL,
  connected_at_ms INTEGER NOT NULL,
  disconnected_at_ms INTEGER,
  disconnect_reason TEXT,
  events_received INTEGER NOT NULL DEFAULT 0,
  gap_requires_reconcile INTEGER NOT NULL DEFAULT 0
    CHECK(gap_requires_reconcile IN (0,1)),
  updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_stream_connections_account_time
  ON stream_connections(account_id, connected_at_ms DESC);

CREATE TABLE IF NOT EXISTS stream_state (
  account_id TEXT PRIMARY KEY,
  ws_connected INTEGER NOT NULL DEFAULT 0,
  last_event_time_ms INTEGER,
  last_event_received_at_ms INTEGER,
  last_connected_at_ms INTEGER,
  last_disconnected_at_ms INTEGER,
  last_listen_key_created_at_ms INTEGER,
  last_listen_key_renewed_at_ms INTEGER,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  last_snapshot_error TEXT,
  updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS account_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  account_id TEXT NOT NULL,
  snapshot_kind TEXT NOT NULL,
  fetched_at_ms INTEGER NOT NULL,
  payload_json TEXT NOT NULL,
  payload_sha256 TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_account_snapshots_account_time
  ON account_snapshots(account_id, fetched_at_ms DESC);

CREATE TABLE IF NOT EXISTS service_heartbeat (
  account_id TEXT PRIMARY KEY,
  updated_at_ms INTEGER NOT NULL,
  ws_connected INTEGER NOT NULL CHECK(ws_connected IN (0,1)),
  listen_key_created_at_ms INTEGER,
  listen_key_renewed_at_ms INTEGER,
  last_event_time_ms INTEGER,
  connection_id INTEGER,
  detail TEXT
);
