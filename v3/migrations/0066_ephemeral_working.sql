-- Keep historical content, evidence references and terminal lineage intact.
UPDATE knowledge.memory_records SET status='revoked', revoked_at=now(),
    revoked_reason='MI2: retired persistent Working memory'
WHERE memory_kind='working' AND status IN ('active','stale');

-- NOT VALID retains historical rows and enforces the constraint for new writes.
ALTER TABLE knowledge.memory_records ADD CONSTRAINT mi2_no_new_working
    CHECK (memory_kind <> 'working') NOT VALID;
CREATE FUNCTION knowledge.reject_working_detail_insert() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Working memory is run-local' USING ERRCODE='23514';
END $$;
CREATE TRIGGER mi2_no_new_working_detail BEFORE INSERT ON knowledge.memory_working
    FOR EACH ROW EXECUTE FUNCTION knowledge.reject_working_detail_insert();
