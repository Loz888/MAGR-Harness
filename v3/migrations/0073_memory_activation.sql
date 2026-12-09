-- The index, management API, and older scoped readers share this qualification.
-- A legacy confirmation, success_count, or a bare attempt row is insufficient.
CREATE OR REPLACE VIEW knowledge.memory_active_procedures AS
SELECT p.child_id AS memory_id
FROM knowledge.memory_promotion_attempts p
JOIN knowledge.memory_records e ON e.memory_id=p.source_episode_id
    AND e.memory_kind='episodic' AND e.status='active'
JOIN knowledge.memory_strategy_origins origin ON origin.memory_id=e.memory_id
    AND origin.lineage_id=p.lineage_id
JOIN knowledge.memory_payloads_v2 source ON source.memory_id=e.memory_id
JOIN knowledge.memory_records child ON child.memory_id=p.child_id
    AND child.memory_kind='procedural' AND child.status='active'
    AND (child.project_id,child.repository,child.actor,child.scope_key)
      =(e.project_id,e.repository,e.actor,e.scope_key)
JOIN knowledge.memory_payloads_v2 result ON result.memory_id=child.memory_id
    AND result.source_event_id=source.source_event_id
JOIN knowledge.memory_candidates candidate ON candidate.candidate_id=result.candidate_id
    AND candidate.status='accepted'
JOIN knowledge.memory_jobs job ON job.job_id=candidate.job_id AND job.job_type='promote'
    AND job.input_hash=p.support_hash AND job.source_event_id=source.source_event_id
LEFT JOIN knowledge.memory_source_revocations r ON r.source_event_id=source.source_event_id
WHERE p.status='active' AND r.source_event_id IS NULL AND p.candidate IS NOT NULL
    AND p.candidate_hash=p.validation_receipts->>'candidate_hash'
    AND p.support_hash=p.validation_receipts->>'support_hash'
    AND child.summary_hash=p.validation_receipts->>'artifact'
    AND p.validation_receipts @> '{"evaluation_only":true,"verifier":"read-document-replay-v1"}'
    AND p.validation_receipts->'checks' @>
        '[{"case":"missing_document","status":"stopped"},{"case":"missing_quote","status":"stopped"}]'
    AND jsonb_array_length(jsonb_path_query_array(
        p.validation_receipts,'$.checks[*] ? (@.status == "passed")')) >= 3;

UPDATE knowledge.memory_records m
SET status='stale',stale_at=now(),stale_reason='PENDING_V2_VALIDATION'
WHERE memory_kind='procedural' AND status='active' AND NOT EXISTS (
    SELECT 1 FROM knowledge.memory_active_procedures p WHERE p.memory_id=m.memory_id
);

CREATE FUNCTION knowledge.require_procedure_activation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM knowledge.memory_records WHERE memory_id=NEW.memory_id
                   AND status='active')
        AND NOT EXISTS (SELECT 1 FROM knowledge.memory_active_procedures
                        WHERE memory_id=NEW.memory_id) THEN
        RAISE EXCEPTION 'Active procedural memory requires independently verified promotion'
            USING ERRCODE='23514';
    END IF;
    RETURN NULL;
END $$;
-- The activation transaction inserts immutable content first, then binds the accepted
-- candidate, proof bundle and successful attempt before commit.
CREATE CONSTRAINT TRIGGER require_procedure_activation
AFTER INSERT OR UPDATE OF status ON knowledge.memory_records DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW WHEN (NEW.memory_kind='procedural' AND NEW.status='active')
EXECUTE FUNCTION knowledge.require_procedure_activation();

CREATE FUNCTION knowledge.reject_unattested_verification() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Claim references alone do not attest a verified memory'
        USING ERRCODE='23514';
END $$;
-- Present extraction and isolated promotion verify attributed observations only.
-- Preserve historical verification labels. Neither writer can mint a verified label.
CREATE TRIGGER reject_unattested_verification BEFORE INSERT ON knowledge.memory_records
FOR EACH ROW WHEN (NEW.verification_status='verified')
EXECUTE FUNCTION knowledge.reject_unattested_verification();
