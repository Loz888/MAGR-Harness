-- Expiration is authoritative at lookup time. The worker emits one durable
-- reindex notification per expired personal version to reclaim its derived rows.
ALTER VIEW knowledge.memory_index_sources RENAME TO memory_authorized_versions;
CREATE VIEW knowledge.memory_index_sources AS
SELECT * FROM knowledge.memory_authorized_versions
WHERE valid_until IS NULL OR valid_until > now();

CREATE TABLE knowledge.personal_memory_index_expirations (
    memory_id uuid, version bigint,
    PRIMARY KEY(memory_id,version),
    FOREIGN KEY(memory_id,version) REFERENCES app.personal_memory_versions ON DELETE CASCADE
);
CREATE INDEX personal_memory_expiration_deadlines ON app.personal_memory_versions(valid_until)
WHERE valid_until IS NOT NULL AND status='active';
