-- Optional migration. Execute as the decision evidence owner.
BEGIN;
SET LOCAL lock_timeout='400ms';
SET LOCAL statement_timeout='5s';
SET LOCAL search_path=pg_catalog;
CREATE TABLE hrs.hrs_public_bodies (
 payload_sha256 text PRIMARY KEY,
 body text NOT NULL CHECK (octet_length(body) BETWEEN 4096 AND 1048576),
 CHECK (payload_sha256=encode(sha256(convert_to(body,'UTF8')),'hex'))
);
REVOKE ALL ON hrs.hrs_public_bodies FROM PUBLIC, trading_user, hrs_acceptance_reader, ai_tuner_snapshot_writer;
GRANT SELECT,INSERT ON hrs.hrs_public_bodies TO ai_tuner_snapshot_writer;
GRANT SELECT ON hrs.hrs_public_bodies TO trading_user,hrs_acceptance_reader;
ALTER TABLE hrs.hrs_decision_evidence ADD COLUMN public_body_sha256 text;
ALTER TABLE hrs.hrs_decision_evidence ADD CONSTRAINT hrs_public_body_fk
 FOREIGN KEY(public_body_sha256) REFERENCES hrs.hrs_public_bodies(payload_sha256) NOT VALID;
ALTER TABLE hrs.hrs_decision_evidence ADD CONSTRAINT hrs_public_body_kind CHECK (
 CASE WHEN public_body_sha256 IS NULL THEN kind <> 'public_market_response' OR NOT payload ? '__hrs_public_ref__'
 ELSE kind='public_market_response' AND payload_sha256=public_body_sha256 AND
 payload='{"__hrs_public_ref__":1}'::jsonb END
) NOT VALID;
COMMIT;
