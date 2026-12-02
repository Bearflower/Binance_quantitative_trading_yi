-- Administrative DDL only. No facts, owners, ACLs, triggers or risk state change.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';
SELECT pg_advisory_xact_lock(hashtextextended('dividend-attribution-schema-v1', 0));
DO $migration$
DECLARE
    table_name text;
    constraint_name text;
    actual text;
    expected_old text := 'CHECK ((income_type = ANY (ARRAY[''REALIZED_PNL''::text, ''COMMISSION''::text, ''FUNDING_FEE''::text])))';
    expected_new text := 'CHECK ((income_type = ANY (ARRAY[''REALIZED_PNL''::text, ''COMMISSION''::text, ''FUNDING_FEE''::text, ''SPECIAL_FUNDING_FEE''::text])))';
    attribute smallint;
    checks integer;
BEGIN
    FOREACH table_name IN ARRAY ARRAY['reviewed_income_attribution','derived_income_attribution'] LOOP
        constraint_name := table_name || '_income_type_check';
        SELECT attnum INTO STRICT attribute FROM pg_attribute
          WHERE attrelid=format('trading.%I',table_name)::regclass AND attname='income_type' AND NOT attisdropped;
        SELECT count(*) INTO checks FROM pg_constraint
          WHERE conrelid=format('trading.%I',table_name)::regclass AND contype='c' AND attribute=ANY(conkey);
        IF checks <> 1 THEN RAISE EXCEPTION 'income type constraint scope drift: %',table_name; END IF;
        SELECT pg_get_constraintdef(oid) INTO STRICT actual FROM pg_constraint
          WHERE conrelid=format('trading.%I',table_name)::regclass AND conname=constraint_name
            AND contype='c' AND conkey=ARRAY[attribute];
        IF actual=expected_old THEN
            EXECUTE format('ALTER TABLE trading.%I DROP CONSTRAINT %I',table_name,constraint_name);
            EXECUTE format('ALTER TABLE trading.%I ADD CONSTRAINT %I CHECK (income_type IN (''REALIZED_PNL'',''COMMISSION'',''FUNDING_FEE'',''SPECIAL_FUNDING_FEE'')) NOT VALID',table_name,constraint_name);
        ELSIF actual<>expected_new THEN
            RAISE EXCEPTION 'unexpected income type definition: %',table_name;
        END IF;
        EXECUTE format('ALTER TABLE trading.%I VALIDATE CONSTRAINT %I',table_name,constraint_name);
    END LOOP;
END;
$migration$;
COMMIT;
