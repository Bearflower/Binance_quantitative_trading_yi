-- 仅用独立 psql -XqAt -v ON_ERROR_STOP=1 会话运行。
-- 物理占用包含表外存储。按块采样，行间相关，不能据此推算可回收空间。
BEGIN READ ONLY;
SET LOCAL search_path = pg_catalog;
SET LOCAL statement_timeout = '4s';
SET LOCAL lock_timeout = '500ms';
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL work_mem = '2MB';
WITH relations AS (
    SELECT c.relname, c.oid AS relation_id, pg_relation_filenode(c.oid) AS filenode,
           pg_total_relation_size(c.oid) AS total_bytes,
           pg_relation_size(c.oid) AS heap_bytes,
           pg_indexes_size(c.oid) AS index_bytes,
           CASE WHEN c.reltoastrelid = 0 THEN 0
                ELSE pg_total_relation_size(c.reltoastrelid) END AS toast_bytes
    FROM pg_class c
    WHERE c.oid IN ('hrs.hrs_decision_evidence'::regclass,
                    'trading.hrs_equity_evidence'::regclass)
), decisions AS (
    SELECT kind, payload_sha256, pg_column_size(payload) AS nbytes
    FROM hrs.hrs_decision_evidence TABLESAMPLE SYSTEM (0.5) REPEATABLE (1212)
    LIMIT 20000
), equities AS (
    SELECT pg_column_size(payload) AS nbytes
    FROM trading.hrs_equity_evidence TABLESAMPLE SYSTEM (10) REPEATABLE (1212)
    LIMIT 5000
), samples AS (
    SELECT 'decision' AS source, kind, count(*) AS rows_seen,
           count(DISTINCT payload_sha256) AS distinct_digests,
           sum(nbytes) AS payload_bytes, max(nbytes) AS max_bytes
    FROM decisions GROUP BY kind
    UNION ALL
    SELECT 'equity', 'equity', count(*), NULL, sum(nbytes), max(nbytes)
    FROM equities HAVING count(*) > 0
)
SELECT jsonb_build_object(
    'schema_version', 1, 'observed_at', statement_timestamp(),
    'read_only', current_setting('transaction_read_only')::boolean,
    'database_bytes', pg_database_size(current_database()),
    'relations', (SELECT jsonb_agg(r ORDER BY r.relname) FROM relations r),
    'sample', coalesce((SELECT jsonb_agg(s ORDER BY s.payload_bytes DESC) FROM samples s), '[]'::jsonb)
);
ROLLBACK;
