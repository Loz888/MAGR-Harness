-- A binding is written by the Engine while creating a task, before it can execute.
CREATE TABLE knowledge.memory_recipe_bindings (
    run_id uuid PRIMARY KEY REFERENCES app.runs,
    ticket_id uuid NOT NULL REFERENCES app.tickets,
    family_id uuid NOT NULL REFERENCES app.threads,
    candidate_id uuid NOT NULL REFERENCES knowledge.review_candidates,
    candidate_digest char(64) NOT NULL,
    recipe_hash char(64) NOT NULL,
    recipe_version bigint NOT NULL CHECK (recipe_version > 0),
    execution_mode text NOT NULL CHECK (execution_mode IN ('fixture','live')),
    input_revision bigint NOT NULL,
    execution_epoch bigint NOT NULL CHECK (execution_epoch > 0),
    mandate_id uuid NOT NULL REFERENCES app.mandates,
    authorization_hash char(64) NOT NULL,
    case_hash char(64) NOT NULL,
    validation_task boolean NOT NULL,
    path text NOT NULL,
    success_quote text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE TABLE knowledge.memory_recipe_verdicts (
    run_id uuid PRIMARY KEY REFERENCES knowledge.memory_recipe_bindings,
    recipe_hash char(64) NOT NULL,
    source_event_id uuid NOT NULL REFERENCES knowledge.memory_source_events,
    verdict_id uuid NOT NULL REFERENCES app.verdicts,
    tool_call_id uuid REFERENCES app.repo_tool_calls,
    evidence_id uuid REFERENCES app.evidence,
    execution_epoch bigint NOT NULL,
    input_revision bigint NOT NULL,
    report_hash text NOT NULL REFERENCES app.artifacts,
    passed boolean NOT NULL,
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (NOT passed OR (tool_call_id IS NOT NULL AND evidence_id IS NOT NULL))
);
CREATE INDEX recipe_bound_candidate ON knowledge.memory_recipe_bindings(candidate_id, recipe_hash);
CREATE INDEX recipe_verdict_source ON knowledge.memory_recipe_verdicts(source_event_id);
CREATE FUNCTION knowledge.recipe_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'Recipe binding and verification receipts are immutable'; END $$;
CREATE TRIGGER immutable_recipe_binding BEFORE UPDATE OR DELETE ON knowledge.memory_recipe_bindings
    FOR EACH ROW EXECUTE FUNCTION knowledge.recipe_immutable();
CREATE TRIGGER immutable_recipe_verdict BEFORE UPDATE OR DELETE ON knowledge.memory_recipe_verdicts
    FOR EACH ROW EXECUTE FUNCTION knowledge.recipe_immutable();

-- A changed support cannot continue to confer active status between maintenance passes.
CREATE FUNCTION knowledge.retire_invalid_recipe() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE knowledge.memory_records m SET status='stale',stale_at=now(),
        stale_reason='RECIPE_SUPPORT_REVOKED' FROM knowledge.review_candidates c
        WHERE m.memory_id=c.formal_id AND m.status='active' AND EXISTS (
            SELECT 1 FROM knowledge.memory_recipe_verdicts v JOIN knowledge.memory_recipe_bindings b
            USING(run_id) WHERE b.candidate_id=c.candidate_id AND v.source_event_id=NEW.source_event_id
        );
    UPDATE knowledge.review_candidates c SET status='awaiting_evidence',revision=revision+1
        WHERE c.status='awaiting_approval' AND EXISTS (
            SELECT 1 FROM knowledge.memory_recipe_verdicts v JOIN knowledge.memory_recipe_bindings b
            USING(run_id) WHERE b.candidate_id=c.candidate_id AND v.source_event_id=NEW.source_event_id
        );
    RETURN NEW;
END $$;
CREATE TRIGGER reevaluate_revoked_recipe AFTER INSERT ON knowledge.memory_source_revocations
    FOR EACH ROW EXECUTE FUNCTION knowledge.retire_invalid_recipe();
