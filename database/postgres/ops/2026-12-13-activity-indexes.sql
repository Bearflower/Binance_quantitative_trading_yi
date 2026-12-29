-- Optional manual psql -X session only. Review free space, WAL and old
-- snapshots first. Concurrent builds are NOT atomic. On ANY failure inspect
-- pg_index.indisready/indisvalid and pg_get_indexdef for BOTH names before
-- planning recovery. Do not drop existing indexes or retry automatically.
\set ON_ERROR_STOP on
SET lock_timeout = '3s';
SET statement_timeout = '5min';
DO $$
BEGIN
  IF to_regclass('trading.activity_protocol_idx') IS NOT NULL OR
     to_regclass('trading.activity_flat_brin') IS NOT NULL THEN
    RAISE EXCEPTION 'activity index name exists, inspect both indexes before proceeding';
  END IF;
END $$;

CREATE INDEX CONCURRENTLY activity_protocol_idx
ON trading.entry_activity_source_fact (account_id,id)
WHERE kind IN ('capture_boundary','intent','legacy_intent','intent_state','protocol_window');
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_index WHERE indexrelid='trading.activity_protocol_idx'::regclass
                 AND indrelid='trading.entry_activity_source_fact'::regclass AND indisvalid AND indisready)
  THEN RAISE EXCEPTION 'protocol index not ready'; END IF;
END $$;

CREATE INDEX CONCURRENTLY activity_flat_brin
ON trading.entry_activity_source_fact USING brin (observed_at)
WITH (pages_per_range=16, autosummarize=on) WHERE kind='flat_position';
DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_index WHERE indexrelid='trading.activity_flat_brin'::regclass
                 AND indrelid='trading.entry_activity_source_fact'::regclass AND indisvalid AND indisready)
  THEN RAISE EXCEPTION 'flat index not ready'; END IF;
END $$;
RESET statement_timeout;
RESET lock_timeout;
