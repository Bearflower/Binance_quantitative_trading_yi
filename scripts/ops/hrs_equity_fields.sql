-- 仅用于已安装 hrs_equity_pm_lookup_idx 的独立 psql -XqAt -v ON_ERROR_STOP=1 会话。
-- 仅报告脱敏字段统计。内部 JSONB 字节与表实际占用不同，父子键不能相加。
BEGIN READ ONLY;
SET LOCAL search_path = pg_catalog;
SET LOCAL statement_timeout = '4s';
SET LOCAL lock_timeout = '300ms';
SET LOCAL max_parallel_workers_per_gather = 0;
SET LOCAL work_mem = '2MB';
WITH sample AS MATERIALIZED (
    SELECT payload FROM trading.hrs_equity_evidence
    WHERE account_id='default' AND (payload->'result' ? 'ledger_version')
    ORDER BY as_of DESC, available_at DESC LIMIT 8
), fields AS (
    SELECT path, pg_column_size(value) AS bytes, sha256(convert_to(value::text, 'UTF8')) AS fingerprint
    FROM sample CROSS JOIN LATERAL (VALUES
        ('capture.inventory', payload#>'{capture,inventory}'),
        ('capture.funding_publication', payload#>'{capture,funding_publication}'),
        ('history_gap_bounds', payload->'history_gap_bounds'),
        ('income_report', payload->'income_report'),
        ('historical_income_report', payload->'historical_income_report'),
        ('current_income_report', payload->'current_income_report'),
        ('order_owners', payload->'order_owners'),
        ('fills', payload->'fills')
    ) AS f(path,value)
    WHERE value IS NOT NULL AND value <> 'null'::jsonb
)
SELECT jsonb_build_object('field', path, 'samples', count(*), 'distinct_values', count(DISTINCT fingerprint),
                          'jsonb_bytes', sum(bytes), 'read_only', current_setting('transaction_read_only')::boolean)
FROM fields GROUP BY path ORDER BY sum(bytes) DESC, path;
ROLLBACK;
