-- Optional additive migration, PG15. Run once as trading_migration_admin.
-- All readers must use read mode before enabling write mode on the publisher.
BEGIN;
SET LOCAL lock_timeout='400ms';
SET LOCAL statement_timeout='5s';
SET LOCAL search_path=pg_catalog;
CREATE TABLE trading.hrs_equity_parts (
 account_id text NOT NULL,
 parts_sha256 text NOT NULL,
 body text NOT NULL CHECK (octet_length(body) BETWEEN 16384 AND 8388608),
 PRIMARY KEY(account_id,parts_sha256),
 CHECK (parts_sha256=encode(sha256(convert_to(body,'UTF8')),'hex'))
);
REVOKE ALL ON trading.hrs_equity_parts FROM PUBLIC, trading_user, hrs_acceptance_reader;
GRANT SELECT,INSERT ON trading.hrs_equity_parts TO trading_user;
GRANT SELECT ON trading.hrs_equity_parts TO hrs_acceptance_reader;
ALTER TABLE trading.hrs_equity_evidence ADD COLUMN parts_sha256 text;
ALTER TABLE trading.hrs_equity_evidence ADD CONSTRAINT hrs_equity_parts_fk
 FOREIGN KEY(account_id,parts_sha256) REFERENCES trading.hrs_equity_parts(account_id,parts_sha256) NOT VALID;

CREATE FUNCTION trading.hrs_expand_equity(acct text, ref text, doc jsonb)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog AS $$
DECLARE
 encoded text;
 parts jsonb;
 gap jsonb;
 varying jsonb;
 bounds jsonb;
BEGIN
 IF ref IS NULL THEN RETURN doc; END IF;
 SELECT body INTO STRICT encoded FROM trading.hrs_equity_parts
 WHERE account_id=acct AND parts_sha256=ref;
 IF encode(sha256(convert_to(encoded,'UTF8')),'hex') IS DISTINCT FROM ref THEN
    RAISE EXCEPTION 'HRS equity parts checksum mismatch';
 END IF;
 parts := encoded::jsonb;
 gap := doc->'history_gap_bounds';
 IF parts->'version' IS DISTINCT FROM '1'::jsonb
    OR jsonb_typeof(parts->'root') IS DISTINCT FROM 'object'
    OR gap->>'version' IS DISTINCT FROM 'hrs_conservative_gap_bounds_v1'
    OR doc->>'account_id' IS DISTINCT FROM acct
    OR gap->>'account_id' IS DISTINCT FROM acct
    OR gap ?| ARRAY['bounds','receipts']
    OR EXISTS (SELECT FROM jsonb_object_keys(parts->'root') k WHERE
          k NOT IN ('historical_income_report','order_owners') OR doc ? k)
    OR jsonb_typeof(parts->'receipts') IS DISTINCT FROM 'array'
    OR jsonb_typeof(parts->'bounds') IS DISTINCT FROM 'array'
    OR jsonb_array_length(parts->'bounds') NOT BETWEEN 1 AND 65536 THEN
    RAISE EXCEPTION 'Invalid HRS equity parts';
 END IF;
 varying := jsonb_build_object('valuation_available_at',gap->'valuation_available_at',
                              'valuation_sha256',gap->'valuation_sha256');
 SELECT jsonb_agg(item || varying ORDER BY seq) INTO bounds
 FROM jsonb_array_elements(parts->'bounds') WITH ORDINALITY AS a(item,seq);
 RETURN doc || (parts->'root') || jsonb_build_object('history_gap_bounds',
     gap || jsonb_build_object('receipts',parts->'receipts','bounds',bounds));
END $$;
REVOKE ALL ON FUNCTION trading.hrs_expand_equity(text,text,jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trading.hrs_expand_equity(text,text,jsonb) TO trading_user,hrs_acceptance_reader;
COMMIT;
