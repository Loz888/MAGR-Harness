-- Distinguish the next dirty item inspected from the contiguous dense watermark.
ALTER TABLE knowledge.memory_index_generations ADD COLUMN scanned_revision bigint,
    ADD COLUMN last_serviced timestamptz;
UPDATE knowledge.memory_index_generations SET scanned_revision=indexed_revision;
ALTER TABLE knowledge.memory_index_generations ALTER COLUMN scanned_revision SET NOT NULL;
ALTER TABLE knowledge.memory_search_chunks ALTER COLUMN embedding DROP NOT NULL,
    ALTER COLUMN token_count DROP NOT NULL;
ALTER TABLE knowledge.memory_search_chunks ADD CHECK ((embedding IS NULL)=(token_count IS NULL));
ALTER TABLE knowledge.memory_search_chunks ADD CONSTRAINT memory_search_unit_vector
    CHECK (embedding IS NULL OR abs(vector_norm(embedding)-1.0)<0.00003) NOT VALID;
ALTER TABLE knowledge.memory_index_generations ADD CHECK(scanned_revision>=indexed_revision);
CREATE TABLE knowledge.memory_index_retries (
    generation_id uuid NOT NULL REFERENCES knowledge.memory_index_generations,
    revision bigint NOT NULL CHECK(revision>=0), memory_id uuid NOT NULL,
    reason text NOT NULL, attempts int NOT NULL DEFAULT 1,
    lexical_ready boolean NOT NULL, retry_at timestamptz NOT NULL,
    PRIMARY KEY(generation_id,revision,memory_id)
);
CREATE INDEX memory_retry_schedule ON knowledge.memory_index_retries(generation_id,retry_at);
ALTER VIEW knowledge.memory_index_sources RENAME TO memory_index_source_versions;
CREATE VIEW knowledge.memory_index_sources AS
SELECT s.*, coalesce(c.execution_mode, evidence.execution_mode, 'unknown') AS source_mode
FROM knowledge.memory_index_source_versions s
LEFT JOIN knowledge.review_candidates c ON c.formal_id=s.memory_id AND c.status='accepted'
    AND (c.project_id,c.repository,c.actor)=(s.namespace->>1,s.namespace->>2,s.namespace->>3)
LEFT JOIN knowledge.memory_episodic e ON e.memory_id=s.memory_id
LEFT JOIN knowledge.memory_payloads_v2 p ON p.memory_id=s.memory_id
LEFT JOIN knowledge.memory_source_events ev ON ev.source_event_id=p.source_event_id
    AND (ev.project_id,ev.repository,ev.actor)=(s.namespace->>1,s.namespace->>2,s.namespace->>3)
LEFT JOIN knowledge.memories l ON l.memory_id=s.memory_id
LEFT JOIN (
    SELECT r.run_id,r.execution_mode,t.project_id,lower(t.repository) repository,m.actor
    FROM app.runs r JOIN app.tickets k USING(ticket_id) JOIN app.threads t USING(thread_id)
    JOIN app.mandates m USING(mandate_id)
) evidence ON evidence.run_id=coalesce(ev.run_id,e.run_id,l.run_id) AND
    (evidence.project_id,evidence.repository,evidence.actor)=(s.namespace->>1,s.namespace->>2,s.namespace->>3);
