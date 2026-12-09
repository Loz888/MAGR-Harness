-- Retain historical origin records without assigning them a runtime mode retroactively.
ALTER TABLE knowledge.memory_strategies ADD COLUMN execution_mode text NOT NULL DEFAULT 'unknown'
    CHECK (execution_mode IN ('unknown','fixture','live','host'));
DO $$
DECLARE old_unique name;
BEGIN
    SELECT c.conname INTO STRICT old_unique
    FROM pg_constraint c
    WHERE c.conrelid='knowledge.memory_strategies'::regclass AND c.contype='u'
      AND (SELECT array_agg(a.attname::text ORDER BY k.n)
           FROM unnest(c.conkey) WITH ORDINALITY k(attnum,n)
           JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum)
          =ARRAY['project_id','repository','actor','commit_sha','locator','expected'];
    EXECUTE format('ALTER TABLE knowledge.memory_strategies DROP CONSTRAINT %I',old_unique);
END $$;
ALTER TABLE knowledge.memory_strategies ADD CONSTRAINT memory_strategy_scoped_mode
    UNIQUE(project_id,repository,actor,commit_sha,execution_mode,locator,expected);
ALTER TABLE knowledge.memory_strategy_origins
    DROP CONSTRAINT memory_strategy_origins_memory_id_fkey,
    ADD FOREIGN KEY(memory_id) REFERENCES knowledge.memory_records(memory_id);
CREATE FUNCTION knowledge.validate_governed_origin() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM knowledge.memory_records m
        JOIN knowledge.memory_strategies s ON s.lineage_id=NEW.lineage_id
            AND (s.project_id,s.repository,s.actor,s.commit_sha)=(m.project_id,m.repository,m.actor,m.commit_sha)
        JOIN app.evidence e ON e.evidence_id=NEW.evidence_id AND e.project_id=m.project_id
        JOIN knowledge.memory_source_events src ON src.run_id=e.run_id AND src.outcome='success'
            AND (src.project_id,src.repository,src.actor,src.commit_sha)=(s.project_id,s.repository,s.actor,s.commit_sha)
        JOIN knowledge.memory_observation_fences f ON f.source_event_id=src.source_event_id
            AND f.execution_mode=s.execution_mode
        WHERE m.memory_id=NEW.memory_id AND m.memory_kind='episodic' AND m.status='active'
        AND (EXISTS (SELECT 1 FROM knowledge.memory_payloads_v2 p WHERE p.memory_id=m.memory_id
                AND p.source_event_id=src.source_event_id)
            OR EXISTS (SELECT 1 FROM knowledge.memory_candidate_sources x JOIN knowledge.review_candidates c
                USING(candidate_id) WHERE x.memory_id=m.memory_id AND x.source_event_id=src.source_event_id
                AND c.formal_id=m.memory_id AND c.status='accepted' AND x.execution_mode=s.execution_mode))
    ) THEN RAISE EXCEPTION 'Origin does not match the accepted source, scope, mode and evidence'; END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER validate_governed_origin BEFORE INSERT ON knowledge.memory_strategy_origins
    FOR EACH ROW EXECUTE FUNCTION knowledge.validate_governed_origin();
