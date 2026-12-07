-- Coding tools use their Engine reservation ledger, independently of Repository Analysis.
ALTER TABLE knowledge.memory_usage_events
    ADD COLUMN harness_action_id uuid REFERENCES app.harness_operations(reservation_id),
    DROP CONSTRAINT memory_usage_events_check,
    ADD CONSTRAINT memory_usage_stage_evidence CHECK (
        (stage='retrieved' AND parent_id IS NULL AND call_id IS NULL AND request_hash IS NULL
            AND action_id IS NULL AND harness_action_id IS NULL AND outcome IS NULL)
        OR (stage IN ('context_injected','application_claimed') AND parent_id IS NOT NULL
            AND call_id IS NOT NULL AND request_hash IS NOT NULL
            AND action_id IS NULL AND harness_action_id IS NULL AND outcome IS NULL)
        OR (stage IN ('application_verified','outcome_recorded') AND parent_id IS NOT NULL
            AND call_id IS NOT NULL AND request_hash IS NOT NULL
            AND num_nonnulls(action_id,harness_action_id)=1
            AND (stage='outcome_recorded')=(outcome IS NOT NULL)));
CREATE FUNCTION knowledge.bind_harness_action() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.harness_action_id IS NOT NULL AND NOT EXISTS(
        SELECT 1 FROM app.harness_operations o WHERE o.reservation_id=NEW.harness_action_id
        AND o.run_id=NEW.run_id AND o.kind='tool' AND o.state='known'
    ) THEN RAISE EXCEPTION 'Unknown or foreign Coding tool action'; END IF;
    IF NEW.stage='outcome_recorded' AND NOT EXISTS(
        SELECT 1 FROM knowledge.memory_usage_events p WHERE p.usage_id=NEW.parent_id
        AND ROW(p.harness_action_id,p.action_id) IS NOT DISTINCT FROM
            ROW(NEW.harness_action_id,NEW.action_id)
    ) THEN RAISE EXCEPTION 'Outcome must bind the exact verified action'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER bind_harness_action BEFORE INSERT ON knowledge.memory_usage_events
    FOR EACH ROW EXECUTE FUNCTION knowledge.bind_harness_action();
