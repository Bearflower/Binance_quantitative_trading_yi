-- Additive, administrator-applied capture authority; no trading-role DDL.
BEGIN;
DO $$ BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='entry_protocol_reviewer') THEN
  CREATE ROLE entry_protocol_reviewer NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
 ELSIF EXISTS(SELECT FROM pg_roles WHERE rolname='entry_protocol_reviewer'
   AND (rolcanlogin OR rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)) THEN
  RAISE EXCEPTION 'entry protocol reviewer role drift';
 END IF;
END $$;

CREATE TABLE IF NOT EXISTS trading.entry_protocol_runtime_admission (
 id bigserial PRIMARY KEY,
 account_id text NOT NULL CHECK(account_id<>''),
 slot_id uuid NOT NULL,
 generation bigint NOT NULL CHECK(generation>0),
 container_id text NOT NULL CHECK(container_id ~ '^[0-9a-f]{64}$'),
 profile_boundary_id bigint NOT NULL REFERENCES trading.entry_activity_source_fact(id),
 profile_hash text NOT NULL CHECK(profile_hash ~ '^[0-9a-f]{64}$'),
 credential_fingerprint text NOT NULL CHECK(credential_fingerprint ~ '^[0-9a-f]{64}$'),
 producer_started_at timestamptz NOT NULL,
 admitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 runtime_metadata jsonb NOT NULL CHECK(jsonb_typeof(runtime_metadata)='object'),
 created_by text NOT NULL DEFAULT current_user,
 UNIQUE(account_id,slot_id,generation)
);
CREATE TABLE IF NOT EXISTS trading.entry_protocol_boot_claim (
 account_id text NOT NULL,
 slot_id uuid NOT NULL,
 generation bigint NOT NULL,
 boot_id uuid NOT NULL,
 credential_fingerprint text NOT NULL CHECK(credential_fingerprint ~ '^[0-9a-f]{64}$'),
 claimed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 created_by text NOT NULL DEFAULT current_user,
 PRIMARY KEY(account_id,slot_id,generation),
 UNIQUE(account_id,slot_id,boot_id),
 FOREIGN KEY(account_id,slot_id,generation) REFERENCES trading.entry_protocol_runtime_admission(account_id,slot_id,generation)
);
CREATE TABLE IF NOT EXISTS trading.entry_protocol_runtime_event (
 id bigserial PRIMARY KEY,
 account_id text NOT NULL,
 slot_id uuid NOT NULL,
 generation bigint NOT NULL,
 kind text NOT NULL CHECK(kind IN ('observed','stopped','missing','source_denied','continuity_gap')),
 event_time timestamptz NOT NULL,
 observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 event_key text NOT NULL UNIQUE CHECK(event_key ~ '^[0-9a-f]{64}$'),
 payload jsonb NOT NULL CHECK(jsonb_typeof(payload)='object'),
 created_by text NOT NULL DEFAULT current_user,
 FOREIGN KEY(account_id,slot_id,generation) REFERENCES trading.entry_protocol_runtime_admission(account_id,slot_id,generation)
);
CREATE TABLE IF NOT EXISTS trading.entry_protocol_transport_receipt (
 receipt_id uuid PRIMARY KEY,
 account_id text NOT NULL,
 client_order_id text NOT NULL CHECK(client_order_id ~ '^risk_[A-Za-z0-9_-]+$' AND length(client_order_id)<=36),
 intent_fact_id bigint NOT NULL REFERENCES trading.entry_activity_source_fact(id),
 slot_id uuid NOT NULL,
 generation bigint NOT NULL,
 boot_id uuid NOT NULL,
 profile_hash text NOT NULL CHECK(profile_hash ~ '^[0-9a-f]{64}$'),
 symbol text NOT NULL CHECK(symbol ~ '^[A-Z0-9_]{1,40}$'),
 side text NOT NULL CHECK(side IN ('BUY','SELL')),
 quantity numeric NOT NULL CHECK(quantity>0 AND quantity<'Infinity'::numeric),
 order_type text NOT NULL CHECK(order_type IN ('LIMIT','MARKET')),
 limit_price numeric,
 admitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 created_by text NOT NULL DEFAULT current_user,
 UNIQUE(account_id,client_order_id),
 FOREIGN KEY(account_id,slot_id,generation) REFERENCES trading.entry_protocol_boot_claim(account_id,slot_id,generation),
 CHECK((order_type='LIMIT' AND limit_price>0 AND limit_price<'Infinity'::numeric)
    OR (order_type='MARKET' AND limit_price IS NULL))
);
ALTER TABLE trading.entry_protocol_transport_receipt OWNER TO trading_migration_admin;

ALTER TABLE trading.entry_protocol_runtime_admission OWNER TO trading_migration_admin;
ALTER TABLE trading.entry_protocol_boot_claim OWNER TO trading_migration_admin;
ALTER TABLE trading.entry_protocol_runtime_event OWNER TO trading_migration_admin;

CREATE OR REPLACE FUNCTION trading.guard_entry_protocol_admission() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE boundary trading.entry_activity_source_fact; previous trading.entry_protocol_runtime_admission; stopped_at timestamptz;
BEGIN
 IF current_user<>'entry_protocol_reviewer' THEN RAISE EXCEPTION 'entry protocol reviewer required'; END IF;
 NEW.created_by:=current_user; NEW.admitted_at:=clock_timestamp();
 PERFORM pg_advisory_xact_lock(hashtextextended('entry-protocol-runtime:'||NEW.account_id||':'||NEW.slot_id::text,0));
 SELECT * INTO boundary FROM trading.entry_activity_source_fact WHERE id=NEW.profile_boundary_id;
 IF NOT FOUND OR boundary.kind<>'capture_boundary' OR boundary.account_id<>NEW.account_id
   OR boundary.created_by IN ('trading_user','entry_protocol_reviewer')
   OR boundary.payload->>'source_version' IS DISTINCT FROM 'hrs_entry_transport_v2'
   OR boundary.payload->>'profile_hash' IS DISTINCT FROM NEW.profile_hash
   OR boundary.payload->>'credential_fingerprint' IS DISTINCT FROM NEW.credential_fingerprint
   OR NEW.producer_started_at>NEW.admitted_at THEN
  RAISE EXCEPTION 'reviewed entry protocol profile required';
 END IF;
 SELECT * INTO previous FROM trading.entry_protocol_runtime_admission
  WHERE account_id=NEW.account_id AND slot_id=NEW.slot_id ORDER BY generation DESC LIMIT 1;
 IF FOUND THEN
  SELECT max(event_time) INTO stopped_at FROM trading.entry_protocol_runtime_event
   WHERE account_id=NEW.account_id AND slot_id=NEW.slot_id AND generation=previous.generation
     AND kind='stopped' AND payload->>'container_id'=previous.container_id
     AND payload->'restart_disabled'='true'::jsonb;
  IF NEW.generation<>previous.generation+1 OR stopped_at IS NULL OR stopped_at>NEW.producer_started_at THEN
   RAISE EXCEPTION 'stopped predecessor required before runtime rearm';
  END IF;
 ELSIF NEW.generation<>1 THEN
  RAISE EXCEPTION 'first runtime admission must be generation one';
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE FUNCTION trading.guard_entry_protocol_boot() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE admission trading.entry_protocol_runtime_admission;
BEGIN
 IF current_user<>'trading_user' THEN RAISE EXCEPTION 'business boot claimant required'; END IF;
 NEW.created_by:=current_user; NEW.claimed_at:=clock_timestamp();
 PERFORM pg_advisory_xact_lock(hashtextextended('entry-protocol-runtime:'||NEW.account_id||':'||NEW.slot_id::text,0));
 SELECT * INTO admission FROM trading.entry_protocol_runtime_admission
  WHERE account_id=NEW.account_id AND slot_id=NEW.slot_id ORDER BY generation DESC LIMIT 1;
 IF NOT FOUND OR admission.generation<>NEW.generation
   OR admission.credential_fingerprint<>NEW.credential_fingerprint
   OR EXISTS(SELECT FROM trading.entry_protocol_runtime_event WHERE account_id=NEW.account_id
     AND slot_id=NEW.slot_id AND generation=NEW.generation AND kind IN ('stopped','missing','source_denied','continuity_gap')) THEN
  RAISE EXCEPTION 'current admission required for exclusive boot';
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE FUNCTION trading.guard_entry_protocol_event() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
 IF current_user<>'entry_protocol_reviewer' THEN RAISE EXCEPTION 'entry protocol reviewer required'; END IF;
 NEW.created_by:=current_user; NEW.observed_at:=clock_timestamp();
 IF NEW.event_time>NEW.observed_at THEN RAISE EXCEPTION 'entry protocol event cannot be future'; END IF;
 IF NEW.kind='stopped' AND (NEW.payload->'restart_disabled' IS DISTINCT FROM 'true'::jsonb
    OR NOT EXISTS(SELECT FROM trading.entry_protocol_runtime_admission WHERE account_id=NEW.account_id
      AND slot_id=NEW.slot_id AND generation=NEW.generation AND container_id=NEW.payload->>'container_id'
      AND producer_started_at<=NEW.event_time)) THEN
  RAISE EXCEPTION 'stopped runtime identity and restart fence required';
 END IF;
 RETURN NEW;
END $$;
CREATE OR REPLACE FUNCTION trading.guard_entry_protocol_transport() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE source trading.entry_activity_source_fact; admission trading.entry_protocol_runtime_admission; capture_owner text;
BEGIN
 IF current_user<>'trading_user' THEN RAISE EXCEPTION 'business transport claimant required'; END IF;
 NEW.created_by:=current_user; NEW.admitted_at:=clock_timestamp();
 PERFORM pg_advisory_xact_lock(hashtextextended('entry-protocol-runtime:'||NEW.account_id||':'||NEW.slot_id::text,0));
 SELECT * INTO admission FROM trading.entry_protocol_runtime_admission
  WHERE account_id=NEW.account_id AND slot_id=NEW.slot_id ORDER BY generation DESC LIMIT 1;
 IF NOT FOUND OR admission.generation<>NEW.generation OR admission.profile_hash<>NEW.profile_hash
   OR NOT EXISTS(SELECT FROM trading.entry_protocol_boot_claim WHERE account_id=NEW.account_id
     AND slot_id=NEW.slot_id AND generation=NEW.generation AND boot_id=NEW.boot_id)
   OR EXISTS(SELECT FROM trading.entry_protocol_runtime_event WHERE account_id=NEW.account_id
     AND slot_id=NEW.slot_id AND generation=NEW.generation AND kind IN ('stopped','missing','source_denied','continuity_gap')) THEN
  RAISE EXCEPTION 'current admitted boot required for transport';
 END IF;
 SELECT pg_get_userbyid(p.proowner) INTO capture_owner FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
  WHERE n.nspname='trading' AND p.proname='capture_entry_activity_intent' AND p.pronargs=0 AND p.prosecdef;
 SELECT * INTO source FROM trading.entry_activity_source_fact WHERE id=NEW.intent_fact_id;
 IF NOT FOUND OR capture_owner IS NULL OR source.created_by<>capture_owner
   OR source.account_id<>NEW.account_id OR source.kind<>'intent_state'
   OR source.payload->>'state' IS DISTINCT FROM 'submitting'
   OR source.payload->>'strategy_id' IS DISTINCT FROM 'hrs'
   OR source.payload->>'client_order_id' IS DISTINCT FROM NEW.client_order_id
   OR source.payload->>'symbol' IS DISTINCT FROM NEW.symbol
   OR (source.payload->>'quantity')::numeric IS DISTINCT FROM NEW.quantity
   OR (NEW.order_type='LIMIT' AND (source.payload->>'price')::numeric IS DISTINCT FROM NEW.limit_price)
   OR source.payload->'geometry'->>'entry_side' IS DISTINCT FROM NEW.side
   OR source.payload->'geometry'->>'entry_protocol_slot' IS DISTINCT FROM NEW.slot_id::text
   OR source.payload->'geometry'->>'entry_protocol_version' IS DISTINCT FROM 'hrs_entry_transport_v2' THEN
  RAISE EXCEPTION 'captured submitting identity required for transport';
 END IF;
 RETURN NEW;
END $$;
ALTER FUNCTION trading.guard_entry_protocol_transport() OWNER TO trading_migration_admin;

ALTER FUNCTION trading.guard_entry_protocol_admission() OWNER TO trading_migration_admin;
ALTER FUNCTION trading.guard_entry_protocol_boot() OWNER TO trading_migration_admin;
ALTER FUNCTION trading.guard_entry_protocol_event() OWNER TO trading_migration_admin;

-- Runtime collectors still cannot attest installation or protocol. The reviewer
-- is deliberately restricted to certificates and the independent runtime ledger.
CREATE OR REPLACE FUNCTION trading.guard_entry_activity_source() RETURNS trigger
LANGUAGE plpgsql AS $$ BEGIN
 NEW.created_by:=current_user;
 IF current_user='trading_user' AND NEW.kind IN ('protocol_window','capture_boundary','intent','legacy_intent','intent_state') THEN
  RAISE EXCEPTION 'Administrator/capture source required';
 END IF;
 IF current_user='entry_protocol_reviewer' AND NEW.kind<>'protocol_window' THEN
  RAISE EXCEPTION 'entry protocol reviewer may only append protocol windows';
 END IF;
 IF current_user='entry_protocol_reviewer' AND NEW.payload->>'version' IS DISTINCT FROM 'hrs_entry_protocol_v2' THEN
  RAISE EXCEPTION 'entry protocol reviewer requires v2 certificate';
 END IF;
 RETURN NEW;
END $$;

DO $$ DECLARE name text; BEGIN
 FOREACH name IN ARRAY ARRAY['entry_protocol_runtime_admission','entry_protocol_boot_claim','entry_protocol_runtime_event','entry_protocol_transport_receipt'] LOOP
  IF NOT EXISTS(SELECT FROM pg_trigger WHERE tgrelid=('trading.'||name)::regclass AND tgname=name||'_immutable') THEN
   EXECUTE format('CREATE TRIGGER %I BEFORE UPDATE OR DELETE ON trading.%I FOR EACH ROW EXECUTE FUNCTION trading.reject_entry_activity_mutation()',name||'_immutable',name);
  END IF;
  IF NOT EXISTS(SELECT FROM pg_trigger WHERE tgrelid=('trading.'||name)::regclass AND tgname=name||'_no_truncate') THEN
   EXECUTE format('CREATE TRIGGER %I BEFORE TRUNCATE ON trading.%I FOR EACH STATEMENT EXECUTE FUNCTION trading.reject_entry_activity_mutation()',name||'_no_truncate',name);
  END IF;
  EXECUTE format('ALTER TABLE trading.%I ENABLE ALWAYS TRIGGER %I',name,name||'_immutable');
  EXECUTE format('ALTER TABLE trading.%I ENABLE ALWAYS TRIGGER %I',name,name||'_no_truncate');
 END LOOP;
 IF NOT EXISTS(SELECT FROM pg_trigger WHERE tgrelid='trading.entry_protocol_runtime_admission'::regclass AND tgname='entry_protocol_admission_guard') THEN
  CREATE TRIGGER entry_protocol_admission_guard BEFORE INSERT ON trading.entry_protocol_runtime_admission FOR EACH ROW EXECUTE FUNCTION trading.guard_entry_protocol_admission();
 END IF;
 IF NOT EXISTS(SELECT FROM pg_trigger WHERE tgrelid='trading.entry_protocol_boot_claim'::regclass AND tgname='entry_protocol_boot_guard') THEN
  CREATE TRIGGER entry_protocol_boot_guard BEFORE INSERT ON trading.entry_protocol_boot_claim FOR EACH ROW EXECUTE FUNCTION trading.guard_entry_protocol_boot();
 END IF;
 IF NOT EXISTS(SELECT FROM pg_trigger WHERE tgrelid='trading.entry_protocol_transport_receipt'::regclass AND tgname='entry_protocol_transport_guard') THEN
  CREATE TRIGGER entry_protocol_transport_guard BEFORE INSERT ON trading.entry_protocol_transport_receipt FOR EACH ROW EXECUTE FUNCTION trading.guard_entry_protocol_transport();
 END IF;
 IF NOT EXISTS(SELECT FROM pg_trigger WHERE tgrelid='trading.entry_protocol_runtime_event'::regclass AND tgname='entry_protocol_event_guard') THEN
  CREATE TRIGGER entry_protocol_event_guard BEFORE INSERT ON trading.entry_protocol_runtime_event FOR EACH ROW EXECUTE FUNCTION trading.guard_entry_protocol_event();
 END IF;
END $$;
ALTER TABLE trading.entry_protocol_runtime_admission ENABLE ALWAYS TRIGGER entry_protocol_admission_guard;
ALTER TABLE trading.entry_protocol_boot_claim ENABLE ALWAYS TRIGGER entry_protocol_boot_guard;
ALTER TABLE trading.entry_protocol_runtime_event ENABLE ALWAYS TRIGGER entry_protocol_event_guard;

ALTER TABLE trading.entry_protocol_transport_receipt ENABLE ALWAYS TRIGGER entry_protocol_transport_guard;
GRANT USAGE ON SCHEMA trading TO entry_protocol_reviewer;
GRANT SELECT,INSERT ON trading.entry_activity_source_fact,trading.entry_protocol_runtime_admission,trading.entry_protocol_runtime_event TO entry_protocol_reviewer;
GRANT SELECT ON trading.entry_risk_reservation,trading.entry_order_observation,trading.entry_protocol_boot_claim,trading.entry_protocol_transport_receipt TO entry_protocol_reviewer;
GRANT SELECT,USAGE ON SEQUENCE trading.entry_activity_source_fact_id_seq,trading.entry_protocol_runtime_admission_id_seq,trading.entry_protocol_runtime_event_id_seq TO entry_protocol_reviewer;
GRANT SELECT ON trading.entry_protocol_runtime_admission,trading.entry_protocol_runtime_event TO trading_user;
GRANT SELECT,INSERT ON trading.entry_protocol_boot_claim,trading.entry_protocol_transport_receipt TO trading_user;
COMMIT;
