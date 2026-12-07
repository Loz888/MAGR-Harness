-- A partial repository-analysis report records an unresolved outcome while waiting
-- for input. Only the host-written partial verdict shape changes its classification.
CREATE FUNCTION knowledge.memory_verdict_outcome(passed boolean, details jsonb)
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT CASE
        WHEN passed THEN 'success'
        WHEN details->>'scope'='repository_analysis_partial'
             AND details->'checks'='["partial_report"]'::jsonb THEN 'inconclusive'
        ELSE 'failure' END
$$;

CREATE OR REPLACE FUNCTION knowledge.capture_verdict() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO knowledge.memory_source_events(source_key,source_type,project_id,repository,
        actor,task_family_id,run_id,ticket_id,commit_sha,report_hash,outcome,envelope)
    SELECT 'verdict:'||NEW.verdict_id,'verdict',t.project_id,t.repository,m.actor,
        t.thread_id::text,r.run_id,k.ticket_id,a.resolved_commit,NEW.report_hash,
        knowledge.memory_verdict_outcome(NEW.passed,NEW.details),
        jsonb_build_object('verdict_id',NEW.verdict_id,'report_hash',NEW.report_hash,
            'passed',NEW.passed,'input_revision',r.input_revision)
    FROM app.runs r JOIN app.tickets k USING(ticket_id) JOIN app.threads t USING(thread_id)
    JOIN app.mandates m USING(mandate_id) LEFT JOIN app.repo_analysis_runs a USING(run_id)
    WHERE r.run_id=NEW.run_id AND m.project_id=t.project_id
    ON CONFLICT(source_key) DO NOTHING;
    RETURN NEW;
END $$;

-- Preserve the immutable old event and its audit/fee history. Revoke its
-- derived memories and enqueue the corrected event only if the original was
-- still authorized. Never revive a previously revoked or deleted source.
WITH old AS MATERIALIZED (
    SELECT s.* FROM knowledge.memory_source_events s
    JOIN app.verdicts v ON s.source_key='verdict:'||v.verdict_id
        AND s.run_id=v.run_id AND s.report_hash=v.report_hash
    WHERE s.source_type='verdict' AND s.outcome='failure'
        AND knowledge.memory_verdict_outcome(v.passed,v.details)='inconclusive'
        AND NOT EXISTS (SELECT 1 FROM knowledge.memory_source_revocations r
            WHERE r.source_event_id=s.source_event_id)
), revoked AS (
    INSERT INTO knowledge.memory_source_revocations(source_event_id,reason)
    SELECT source_event_id,'PARTIAL_OUTCOME_RECLASSIFIED' FROM old
    ON CONFLICT DO NOTHING RETURNING source_event_id
)
INSERT INTO knowledge.memory_source_events(source_key,source_type,project_id,repository,actor,
    task_family_id,run_id,ticket_id,commit_sha,report_hash,outcome,envelope)
SELECT old.source_key||':partial-v2',source_type,project_id,repository,actor,
    task_family_id,run_id,ticket_id,commit_sha,report_hash,'inconclusive',envelope
FROM old JOIN revoked USING(source_event_id) ON CONFLICT(source_key) DO NOTHING;
