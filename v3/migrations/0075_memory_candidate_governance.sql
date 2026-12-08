-- New approvals are tied to session owners and exact immutable source and candidate identities.
CREATE TABLE knowledge.memory_observation_fences (
    source_event_id uuid PRIMARY KEY REFERENCES knowledge.memory_source_events,
    run_id uuid NOT NULL REFERENCES app.runs, ticket_id uuid NOT NULL REFERENCES app.tickets,
    execution_epoch bigint NOT NULL, input_revision bigint NOT NULL, execution_mode text NOT NULL,
    graph_version text NOT NULL, mandate_id uuid NOT NULL REFERENCES app.mandates,
    policy_version text NOT NULL, authority_digest text NOT NULL,
    repo_authorization_hash text, repo_profile_hash text, repo_commit text
);
CREATE FUNCTION knowledge.capture_observation_fence() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO knowledge.memory_observation_fences
    SELECT NEW.source_event_id,r.run_id,r.ticket_id,r.execution_epoch,r.input_revision,r.execution_mode,
        r.graph_version,m.mandate_id,m.policy_version,encode(sha256(convert_to(m.scope::text,'UTF8')),'hex'),
        a.authorization_hash,a.profile_hash,a.resolved_commit
    FROM app.runs r JOIN app.tickets k USING(ticket_id) JOIN app.mandates m USING(mandate_id)
    LEFT JOIN app.repo_analysis_runs a ON a.run_id=r.run_id
    WHERE r.run_id=NEW.run_id AND r.ticket_id=NEW.ticket_id;
    RETURN NEW;
END $$;
CREATE TRIGGER capture_observation_fence AFTER INSERT ON knowledge.memory_source_events
    FOR EACH ROW WHEN (NEW.run_id IS NOT NULL) EXECUTE FUNCTION knowledge.capture_observation_fence();
CREATE TRIGGER immutable_observation_fence BEFORE UPDATE OR DELETE ON knowledge.memory_observation_fences
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();

CREATE TABLE knowledge.review_candidates (
    candidate_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), source_event_id uuid NOT NULL REFERENCES knowledge.memory_source_events,
    idempotency_key text NOT NULL, project_id text NOT NULL, repository text NOT NULL, actor text NOT NULL,
    execution_mode text NOT NULL CHECK(execution_mode IN ('fixture','live','host')), commit_sha char(40),
    kind text NOT NULL CHECK(kind IN ('episodic','semantic','procedural')),
    subject_key text NOT NULL, candidate_digest char(64) NOT NULL, content_hash char(64) NOT NULL,
    summary_hash char(64) NOT NULL, recipe_hash char(64), source_fingerprint char(64) NOT NULL,
    payload jsonb NOT NULL, observation jsonb NOT NULL,
    origin text NOT NULL CHECK(origin IN ('host','model','submitted')),
    risk text NOT NULL CHECK(risk IN ('low','high','unacceptable')),
    status text NOT NULL CHECK(status IN ('pending','awaiting_evidence','awaiting_approval','conflict',
        'accepted','duplicate','rejected')),
    issues text[] NOT NULL DEFAULT '{}', revision integer NOT NULL DEFAULT 1 CHECK(revision>0),
    predecessor_id uuid REFERENCES knowledge.memory_records,
    formal_id uuid REFERENCES knowledge.memory_records DEFERRABLE INITIALLY DEFERRED,
    expires_at timestamptz NOT NULL DEFAULT now()+interval '24 hours',
    created_at timestamptz NOT NULL DEFAULT now(),updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source_event_id,idempotency_key),
    CHECK((kind='procedural')=(recipe_hash IS NOT NULL)),
    CHECK((formal_id IS NOT NULL)=(status IN ('accepted','duplicate')))
);
CREATE INDEX memory_candidate_scope ON knowledge.review_candidates(project_id,repository,actor,created_at,candidate_id);
CREATE UNIQUE INDEX memory_candidate_one_acceptance ON knowledge.review_candidates(formal_id) WHERE status='accepted';
CREATE TABLE knowledge.memory_reviews (
    review_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), candidate_id uuid NOT NULL REFERENCES knowledge.review_candidates,
    reviewed_revision integer NOT NULL, candidate_digest char(64) NOT NULL, source_fingerprint char(64) NOT NULL,
    predecessor_id uuid REFERENCES knowledge.memory_records, scope jsonb NOT NULL, decision text NOT NULL
        CHECK(decision IN ('approve','reject')), reviewer_id uuid NOT NULL REFERENCES app.web_accounts,
    reason text NOT NULL, reviewed_at timestamptz NOT NULL DEFAULT now(), UNIQUE(candidate_id,reviewed_revision)
);
CREATE TABLE knowledge.memory_governance_events (
    sequence bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    candidate_id uuid REFERENCES knowledge.review_candidates, memory_id uuid REFERENCES knowledge.memory_records
        DEFERRABLE INITIALLY DEFERRED,
    event text NOT NULL, details jsonb NOT NULL, recorded_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE knowledge.memory_candidate_sources (
    memory_id uuid NOT NULL REFERENCES knowledge.memory_records,
    candidate_id uuid PRIMARY KEY REFERENCES knowledge.review_candidates,
    source_event_id uuid NOT NULL REFERENCES knowledge.memory_source_events, execution_mode text NOT NULL
);
CREATE FUNCTION knowledge.protect_review_candidate() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP='DELETE' OR (to_jsonb(NEW)-ARRAY['status','revision','issues','predecessor_id','updated_at','formal_id','expires_at'])
       IS DISTINCT FROM (to_jsonb(OLD)-ARRAY['status','revision','issues','predecessor_id','updated_at','formal_id','expires_at']) THEN
        RAISE EXCEPTION 'Candidate proposal is immutable';
    END IF;
    IF OLD.status IN ('accepted','duplicate','rejected') THEN RAISE EXCEPTION 'Terminal candidate'; END IF;
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END $$;
CREATE TRIGGER protect_review_candidate BEFORE UPDATE OR DELETE ON knowledge.review_candidates
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_review_candidate();
CREATE TRIGGER immutable_memory_review BEFORE UPDATE OR DELETE ON knowledge.memory_reviews
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();
CREATE TRIGGER immutable_governance_event BEFORE UPDATE OR DELETE ON knowledge.memory_governance_events
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();
CREATE TRIGGER immutable_candidate_support BEFORE UPDATE OR DELETE ON knowledge.memory_candidate_sources
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_memory_detail();

-- The trusted browser account decision must cover this exact revision at commit time.
CREATE FUNCTION knowledge.require_review_decision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status IN ('accepted','duplicate') AND NOT (
        (NEW.risk='low' AND NEW.origin='host' AND NEW.kind='episodic') OR
        (NEW.risk='high' AND EXISTS (
            SELECT 1 FROM knowledge.memory_reviews a
            JOIN app.web_accounts owner ON owner.user_id=a.reviewer_id AND owner.is_owner
            WHERE a.candidate_id=NEW.candidate_id AND a.decision='approve'
              AND a.reviewed_revision=NEW.revision-1 AND a.candidate_digest=NEW.candidate_digest
              AND a.source_fingerprint=NEW.source_fingerprint
              AND a.predecessor_id IS NOT DISTINCT FROM NEW.predecessor_id
              AND a.scope=jsonb_build_object('project_id',NEW.project_id,'repository',NEW.repository,
                'actor',NEW.actor,'execution_mode',NEW.execution_mode,'commit_sha',NEW.commit_sha)
        ))) THEN RAISE EXCEPTION 'Formal memory requires exact human review or admissible host provenance';
    END IF;
    RETURN NULL;
END $$;
CREATE CONSTRAINT TRIGGER require_review_decision AFTER INSERT OR UPDATE ON knowledge.review_candidates
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION knowledge.require_review_decision();

-- Previously auto-activated procedures retain their history. The new active selector demands an owner decision.
CREATE OR REPLACE VIEW knowledge.memory_active_procedures AS
SELECT c.formal_id AS memory_id FROM knowledge.review_candidates c
JOIN knowledge.memory_reviews a ON a.candidate_id=c.candidate_id AND a.decision='approve'
    AND a.candidate_digest=c.candidate_digest AND a.source_fingerprint=c.source_fingerprint
JOIN knowledge.memory_records m ON m.memory_id=c.formal_id AND m.memory_kind='procedural' AND m.status='active'
JOIN knowledge.memory_procedural p ON p.memory_id=m.memory_id AND p.recipe_hash=c.recipe_hash
WHERE c.kind='procedural' AND c.status='accepted' AND c.risk='high'
    AND NOT EXISTS (SELECT 1 FROM knowledge.memory_source_revocations revoked WHERE revoked.source_event_id=c.source_event_id);

CREATE FUNCTION knowledge.retire_review_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE knowledge.memory_records m SET status='revoked',revoked_at=now(),revoked_reason='SOURCE_REVOKED'
    WHERE m.status IN ('active','stale') AND EXISTS (
        SELECT 1 FROM knowledge.memory_candidate_sources x WHERE x.memory_id=m.memory_id
        AND x.source_event_id=NEW.source_event_id)
    AND NOT EXISTS (SELECT 1 FROM knowledge.memory_candidate_sources x WHERE x.memory_id=m.memory_id
        AND NOT EXISTS (SELECT 1 FROM knowledge.memory_source_revocations r WHERE r.source_event_id=x.source_event_id));
    RETURN NEW;
END $$;
CREATE TRIGGER retire_review_source AFTER INSERT ON knowledge.memory_source_revocations
    FOR EACH ROW EXECUTE FUNCTION knowledge.retire_review_source();
