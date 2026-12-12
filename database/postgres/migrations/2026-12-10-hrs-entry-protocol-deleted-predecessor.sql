-- 受控删除证据例外：放宽 guard_entry_protocol_admission 的前驱校验。
--
-- 原逻辑：最新 admission（previous）必须有 stopped 事件且 stopped_at <= NEW.producer_started_at，否则抛异常。
-- 新逻辑：若 boundary.payload.deleted_predecessors 是数组且包含 previous.container_id，
--         且 boundary.id > previous.profile_boundary_id（后序 boundary），
--         且 previous.admitted_at <= NEW.producer_started_at（时间单调），
--         则视为"容器已被宿主侧受控删除，无 stopped 事件也允许新 admission 插入"。
-- stopped 事件逻辑保持不变。其余函数（guard_entry_protocol_boot / event / transport）不动。
BEGIN;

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
  IF NEW.generation<>previous.generation+1 THEN
   RAISE EXCEPTION 'stopped predecessor required before runtime rearm';
  END IF;
  IF stopped_at IS NULL THEN
   IF NOT (boundary.payload ? 'deleted_predecessors'
     AND jsonb_typeof(boundary.payload->'deleted_predecessors')='array'
     AND boundary.payload->'deleted_predecessors' @> to_jsonb(previous.container_id)
     AND boundary.id > previous.profile_boundary_id
     AND previous.admitted_at <= NEW.producer_started_at) THEN
    RAISE EXCEPTION 'stopped predecessor required before runtime rearm';
   END IF;
  ELSIF stopped_at > NEW.producer_started_at THEN
   RAISE EXCEPTION 'stopped predecessor required before runtime rearm';
  END IF;
 ELSIF NEW.generation<>1 THEN
  RAISE EXCEPTION 'first runtime admission must be generation one';
 END IF;
 RETURN NEW;
END $$;

ALTER FUNCTION trading.guard_entry_protocol_admission() OWNER TO trading_migration_admin;

COMMIT;
