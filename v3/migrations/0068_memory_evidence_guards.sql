-- Bind immutable usage stages to the preceding stage and to actual request/action ownership.
ALTER TABLE knowledge.memory_usage_events ADD CHECK(
    (stage='retrieved' AND parent_id IS NULL AND call_id IS NULL AND action_id IS NULL
        AND request_hash IS NULL AND outcome IS NULL)
    OR (stage IN ('context_injected','application_claimed') AND parent_id IS NOT NULL
        AND call_id IS NOT NULL AND request_hash IS NOT NULL AND action_id IS NULL AND outcome IS NULL)
    OR (stage='application_verified' AND parent_id IS NOT NULL AND call_id IS NOT NULL
        AND request_hash IS NOT NULL AND action_id IS NOT NULL AND outcome IS NULL)
    OR (stage='outcome_recorded' AND parent_id IS NOT NULL AND call_id IS NOT NULL
        AND request_hash IS NOT NULL AND action_id IS NOT NULL AND outcome IS NOT NULL)
);
CREATE FUNCTION knowledge.bind_usage_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE parent knowledge.memory_usage_events%ROWTYPE;
BEGIN
    IF NOT EXISTS(SELECT 1 FROM knowledge.memory_records WHERE memory_id=NEW.memory_id
        AND summary_hash=NEW.content_hash) THEN
        RAISE EXCEPTION 'Memory usage content hash mismatch';
    END IF;
    IF NEW.call_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM app.usage_calls
        WHERE call_id=NEW.call_id AND run_id=NEW.run_id) THEN
        RAISE EXCEPTION 'Model request does not belong to this Run';
    END IF;
    IF NEW.action_id IS NOT NULL AND NOT EXISTS(SELECT 1 FROM app.repo_tool_calls
        WHERE call_id=NEW.action_id AND run_id=NEW.run_id) THEN
        RAISE EXCEPTION 'Action does not belong to this Run';
    END IF;
    IF NEW.parent_id IS NOT NULL THEN
        SELECT * INTO STRICT parent FROM knowledge.memory_usage_events WHERE usage_id=NEW.parent_id;
        IF ROW(parent.run_id,parent.memory_id,parent.content_hash,parent.family_id)
            IS DISTINCT FROM ROW(NEW.run_id,NEW.memory_id,NEW.content_hash,NEW.family_id)
            OR parent.stage <> (CASE NEW.stage
                WHEN 'context_injected' THEN 'retrieved'
                WHEN 'application_claimed' THEN 'context_injected'
                WHEN 'application_verified' THEN 'application_claimed'
                WHEN 'outcome_recorded' THEN 'application_verified' END)
            OR (parent.call_id IS NOT NULL AND
                ROW(parent.call_id,parent.request_hash) IS DISTINCT FROM
                ROW(NEW.call_id,NEW.request_hash))
            OR (parent.action_id IS NOT NULL AND parent.action_id<>NEW.action_id) THEN
            RAISE EXCEPTION 'Broken memory usage evidence chain';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER bind_usage_evidence BEFORE INSERT ON knowledge.memory_usage_events
    FOR EACH ROW EXECUTE FUNCTION knowledge.bind_usage_evidence();
CREATE TRIGGER immutable_strategy BEFORE UPDATE OR DELETE ON knowledge.memory_strategies
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();
CREATE TRIGGER immutable_strategy_origin BEFORE UPDATE OR DELETE ON knowledge.memory_strategy_origins
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();
CREATE TRIGGER immutable_source_revocation BEFORE UPDATE OR DELETE ON knowledge.memory_source_revocations
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();
