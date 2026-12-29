-- 保留暂停只减仓订单的完整来源。仅在已批准的维护窗口执行，不在服务启动时自动改列。
BEGIN;
SET LOCAL lock_timeout = '1s';
SET LOCAL statement_timeout = '8s';
DO $migration$
DECLARE
    old_table oid;
    old_type oid;
    old_width integer;
BEGIN
    SELECT c.oid, a.atttypid, a.atttypmod INTO STRICT old_table, old_type, old_width
    FROM pg_catalog.pg_class c
    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
    JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid
    WHERE n.nspname='trading' AND c.relname='trade_records' AND c.relkind='r'
      AND a.attname='close_reason' AND a.attnum>0 AND NOT a.attisdropped;
    IF old_type='pg_catalog.text'::regtype THEN
        RETURN;
    END IF;
    -- PostgreSQL 的 varchar(n) typmod 含 4 字节长度头。
    IF old_type<>'pg_catalog.varchar'::regtype OR old_width<>24 THEN
        RAISE EXCEPTION 'unexpected trade_records.close_reason type';
    END IF;
    LOCK TABLE trading.trade_records IN ACCESS EXCLUSIVE MODE NOWAIT;
    IF old_table<>'trading.trade_records'::regclass OR NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_attribute
        WHERE attrelid=old_table AND attname='close_reason' AND NOT attisdropped
          AND atttypid=old_type AND atttypmod=old_width
    ) THEN
        RAISE EXCEPTION 'trade_records changed during migration';
    END IF;
    ALTER TABLE trading.trade_records ALTER COLUMN close_reason TYPE text;
END
$migration$;
COMMIT;
