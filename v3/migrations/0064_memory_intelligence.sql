-- Job ownership is independent of business-run epochs.
CREATE TABLE knowledge.memory_source_events (
    source_event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_key text NOT NULL UNIQUE,
    source_type text NOT NULL,
    project_id text NOT NULL, repository text NOT NULL, actor text NOT NULL,
    task_family_id text NOT NULL, run_id uuid REFERENCES app.runs,
    ticket_id uuid REFERENCES app.tickets, commit_sha char(40),
    report_hash text REFERENCES app.artifacts, outcome text NOT NULL
        CHECK (outcome IN ('success','failure','inconclusive')),
    envelope jsonb NOT NULL,
    source_hash text NOT NULL CHECK(source_hash ~ '^[0-9a-f]{64}$'),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE knowledge.memory_source_revocations (
    source_event_id uuid PRIMARY KEY REFERENCES knowledge.memory_source_events,
    reason text NOT NULL, revoked_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE knowledge.memory_jobs (
    job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_event_id uuid NOT NULL REFERENCES knowledge.memory_source_events,
    job_type text NOT NULL CHECK(job_type IN ('extract','promote')),
    input_hash text NOT NULL, status text NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued','claimed','completed','failed','blocked')),
    lease_epoch bigint NOT NULL DEFAULT 0, lease_owner uuid, lease_deadline timestamptz,
    attempt integer NOT NULL DEFAULT 0, next_retry_at timestamptz NOT NULL DEFAULT now(),
    reason text, created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(source_event_id,job_type,input_hash)
);
CREATE INDEX memory_jobs_ready ON knowledge.memory_jobs(status,next_retry_at);
CREATE TABLE knowledge.memory_model_calls (
    job_id uuid PRIMARY KEY REFERENCES knowledge.memory_jobs, profile_hash text NOT NULL,
    model text NOT NULL, request_hash text NOT NULL UNIQUE, request_version text NOT NULL,
    state text NOT NULL CHECK(state IN ('dispatched','known','unknown')),
    reserved_micros bigint NOT NULL CHECK(reserved_micros>=0),
    actual_micros bigint CHECK(actual_micros>=0),
    usage jsonb, provider_request_id text, response jsonb, response_hash text,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE knowledge.memory_candidates (
    candidate_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    job_id uuid NOT NULL REFERENCES knowledge.memory_jobs,
    ordinal integer NOT NULL, payload jsonb NOT NULL, status text NOT NULL CHECK
        (status IN ('accepted','pending_validation','quarantined','rejected')),
    reason text, UNIQUE(job_id,ordinal)
);
CREATE TABLE knowledge.memory_payloads_v2 (
    memory_id uuid PRIMARY KEY REFERENCES knowledge.memory_records,
    candidate_id uuid UNIQUE NOT NULL REFERENCES knowledge.memory_candidates,
    source_event_id uuid NOT NULL REFERENCES knowledge.memory_source_events,
    payload jsonb NOT NULL
);
CREATE TABLE knowledge.memory_usage_events (
    usage_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    memory_id uuid NOT NULL REFERENCES knowledge.memory_records, content_hash text NOT NULL,
    family_id text NOT NULL, run_id uuid NOT NULL REFERENCES app.runs,
    request_hash text, call_id uuid REFERENCES app.usage_calls, action_id uuid REFERENCES app.repo_tool_calls,
    parent_id bigint REFERENCES knowledge.memory_usage_events,
    stage text NOT NULL CHECK(stage IN ('retrieved','context_injected','application_claimed',
        'application_verified','outcome_recorded')),
    binding jsonb NOT NULL DEFAULT '{}', event_key text NOT NULL UNIQUE,
    outcome text CHECK(outcome IN ('success','failure','inconclusive')),
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX memory_usage_by_memory ON knowledge.memory_usage_events(memory_id,stage);
CREATE TABLE knowledge.memory_promotion_attempts (
    attempt_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    source_episode_id uuid NOT NULL REFERENCES knowledge.memory_records,
    support_hash text NOT NULL, candidate_hash text, candidate jsonb,
    status text NOT NULL CHECK(status IN ('pending_validation','validated','active','suspended')),
    validation_receipts jsonb NOT NULL DEFAULT '[]',
    child_id uuid UNIQUE REFERENCES knowledge.memory_records,
    UNIQUE(source_episode_id,support_hash)
);
CREATE VIEW knowledge.memory_active_procedures AS
    SELECT p.child_id AS memory_id FROM knowledge.memory_promotion_attempts p
    JOIN knowledge.memory_records e ON e.memory_id=p.source_episode_id AND e.status='active'
    JOIN knowledge.memory_payloads_v2 b ON b.memory_id=e.memory_id
    LEFT JOIN knowledge.memory_source_revocations r USING(source_event_id)
    WHERE p.status='active' AND r.source_event_id IS NULL AND p.child_id IS NOT NULL;
CREATE TRIGGER immutable_memory_source BEFORE UPDATE OR DELETE ON knowledge.memory_source_events
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();
CREATE TRIGGER immutable_memory_payload BEFORE UPDATE OR DELETE ON knowledge.memory_payloads_v2
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();
CREATE TRIGGER immutable_usage_event BEFORE UPDATE OR DELETE ON knowledge.memory_usage_events
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();
CREATE FUNCTION knowledge.hash_memory_envelope() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.source_hash := encode(sha256(convert_to(jsonb_build_array(NEW.project_id,NEW.repository,
        NEW.actor,NEW.task_family_id,NEW.run_id,NEW.ticket_id,NEW.commit_sha,NEW.report_hash,
        NEW.outcome,NEW.source_key,NEW.envelope)::text,'UTF8')),'hex');
    RETURN NEW;
END $$;
CREATE TRIGGER hash_memory_envelope BEFORE INSERT ON knowledge.memory_source_events
    FOR EACH ROW EXECUTE FUNCTION knowledge.hash_memory_envelope();
CREATE FUNCTION knowledge.enqueue_extraction() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO knowledge.memory_jobs(source_event_id,job_type,input_hash)
        VALUES(NEW.source_event_id,'extract',NEW.source_hash);
    RETURN NEW;
END $$;
CREATE TRIGGER enqueue_extraction AFTER INSERT ON knowledge.memory_source_events
    FOR EACH ROW EXECUTE FUNCTION knowledge.enqueue_extraction();
CREATE FUNCTION knowledge.capture_verdict() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO knowledge.memory_source_events(source_key,source_type,project_id,repository,
        actor,task_family_id,run_id,ticket_id,commit_sha,report_hash,outcome,envelope)
    SELECT 'verdict:'||NEW.verdict_id,'verdict',t.project_id,t.repository,m.actor,
        t.thread_id::text,r.run_id,k.ticket_id,a.resolved_commit,NEW.report_hash,
        CASE WHEN NEW.passed THEN 'success' ELSE 'failure' END,
        jsonb_build_object('verdict_id',NEW.verdict_id,'report_hash',NEW.report_hash,
            'passed',NEW.passed,'input_revision',r.input_revision)
    FROM app.runs r JOIN app.tickets k USING(ticket_id) JOIN app.threads t USING(thread_id)
    JOIN app.mandates m USING(mandate_id) LEFT JOIN app.repo_analysis_runs a USING(run_id)
    WHERE r.run_id=NEW.run_id AND m.project_id=t.project_id
    ON CONFLICT(source_key) DO NOTHING;
    RETURN NEW;
END $$;
CREATE TRIGGER capture_memory_verdict AFTER INSERT ON app.verdicts
    FOR EACH ROW EXECUTE FUNCTION knowledge.capture_verdict();
CREATE FUNCTION knowledge.retire_source_memories() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE knowledge.memory_records m SET status='revoked',revoked_at=now(),revoked_reason=NEW.reason
    FROM knowledge.memory_payloads_v2 p WHERE m.memory_id=p.memory_id
        AND p.source_event_id=NEW.source_event_id AND m.status IN ('active','stale');
    RETURN NEW;
END $$;
CREATE TRIGGER retire_source_memories AFTER INSERT ON knowledge.memory_source_revocations
    FOR EACH ROW EXECUTE FUNCTION knowledge.retire_source_memories();

-- A general task has an authoritative task/revision, independent of the Run API.
ALTER TABLE knowledge.memory_episodic ALTER COLUMN ticket_id DROP NOT NULL,
    ALTER COLUMN run_id DROP NOT NULL,
    ADD COLUMN general_task_id uuid,
    ADD COLUMN general_revision bigint,
    ADD FOREIGN KEY(general_task_id,general_revision)
        REFERENCES app.general_task_revisions(task_id,revision),
    ADD CHECK((ticket_id IS NOT NULL AND run_id IS NOT NULL AND general_task_id IS NULL
        AND general_revision IS NULL) OR (ticket_id IS NULL AND run_id IS NULL
        AND general_task_id IS NOT NULL AND general_revision IS NOT NULL));
CREATE TABLE knowledge.memory_strategies (
    lineage_id text PRIMARY KEY,
    project_id text NOT NULL, repository text NOT NULL, actor text NOT NULL,
    commit_sha char(40) NOT NULL, locator text NOT NULL, expected text NOT NULL,
    UNIQUE(project_id,repository,actor,commit_sha,locator,expected)
);
CREATE TABLE knowledge.memory_strategy_origins (
    memory_id uuid PRIMARY KEY REFERENCES knowledge.memory_payloads_v2(memory_id),
    lineage_id text NOT NULL REFERENCES knowledge.memory_strategies,
    evidence_id uuid NOT NULL REFERENCES app.evidence
);
ALTER TABLE knowledge.memory_promotion_attempts ADD COLUMN lineage_id text
    REFERENCES knowledge.memory_strategies;
CREATE UNIQUE INDEX memory_one_active_strategy ON knowledge.memory_promotion_attempts(lineage_id)
    WHERE status='active';
CREATE FUNCTION knowledge.suspend_dependents() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status <> 'active' AND OLD.status='active' THEN
        WITH paused AS (
            UPDATE knowledge.memory_promotion_attempts SET status='suspended'
            WHERE lineage_id=(SELECT lineage_id FROM knowledge.memory_strategy_origins
                              WHERE memory_id=NEW.memory_id)
                AND status='active' RETURNING child_id
        ) UPDATE knowledge.memory_records SET status='stale',stale_at=now(),
            stale_reason='SOURCE_INACTIVE' WHERE memory_id IN (SELECT child_id FROM paused)
            AND status='active';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER suspend_dependents AFTER UPDATE OF status ON knowledge.memory_records
    FOR EACH ROW EXECUTE FUNCTION knowledge.suspend_dependents();
-- Capture only known business outcomes. Repeated phase transitions have distinct revisions.
CREATE FUNCTION knowledge.capture_workbench_result() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO knowledge.memory_source_events(source_key,source_type,project_id,repository,actor,
        task_family_id,run_id,ticket_id,commit_sha,outcome,envelope)
    SELECT 'workbench:'||NEW.task_id||':'||NEW.revision,'workbench',t.project_id,t.repository,m.actor,
        t.thread_id::text,r.run_id,r.ticket_id,w.resolved_commit,
        CASE WHEN NEW.to_phase='failed' THEN 'failure' ELSE 'success' END,
        jsonb_build_object('task_id',NEW.task_id,'revision',NEW.revision,
            'from_phase',NEW.from_phase,'to_phase',NEW.to_phase)
    FROM app.workbench_tasks w JOIN app.runs r ON r.run_id=coalesce(w.verifier_run_id,
        w.repair_run_id,w.audit_run_id) JOIN app.tickets k USING(ticket_id)
    JOIN app.threads t ON t.thread_id=k.thread_id JOIN app.mandates m USING(mandate_id)
    WHERE w.task_id=NEW.task_id AND m.project_id=t.project_id AND w.repository=t.repository
    ON CONFLICT(source_key) DO NOTHING;
    RETURN NEW;
END $$;
CREATE TRIGGER capture_workbench_result AFTER INSERT ON app.workbench_transitions FOR EACH ROW
    WHEN (NEW.to_phase IN ('failed','patch_verified','pr_created'))
    EXECUTE FUNCTION knowledge.capture_workbench_result();
CREATE FUNCTION knowledge.suspend_revoked_support() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    WITH affected AS (
        SELECT p.attempt_id FROM knowledge.memory_promotion_attempts p JOIN
            knowledge.memory_payloads_v2 b ON b.memory_id=p.child_id
        WHERE p.status='active' AND b.payload->'support_event_refs' ? NEW.source_event_id::text
    ), paused AS (
        UPDATE knowledge.memory_promotion_attempts SET status='suspended'
        WHERE attempt_id IN (SELECT attempt_id FROM affected) RETURNING child_id
    ) UPDATE knowledge.memory_records SET status='stale',stale_at=now(),stale_reason='SUPPORT_REVOKED'
    WHERE memory_id IN (SELECT child_id FROM paused) AND status='active';
    RETURN NEW;
END $$;
CREATE TRIGGER suspend_revoked_support AFTER INSERT ON knowledge.memory_source_revocations
    FOR EACH ROW EXECUTE FUNCTION knowledge.suspend_revoked_support();
