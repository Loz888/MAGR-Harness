-- Scope keys are arrays so no tenant, repository or owner can collide via delimiters.
CREATE TABLE knowledge.memory_namespace_revisions (
    namespace jsonb PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 0,
    historical boolean NOT NULL DEFAULT false,
    pointer_version bigint NOT NULL DEFAULT 0
);
CREATE TABLE knowledge.memory_index_changes (
    namespace jsonb REFERENCES knowledge.memory_namespace_revisions,
    revision bigint NOT NULL,
    memory_id uuid NOT NULL,
    PRIMARY KEY(namespace,revision)
);
CREATE FUNCTION knowledge.memory_changed(ns jsonb, id uuid) RETURNS void LANGUAGE plpgsql AS $$
DECLARE r bigint;
BEGIN
    INSERT INTO knowledge.memory_namespace_revisions(namespace,revision) VALUES(ns,1)
    ON CONFLICT(namespace) DO UPDATE SET revision=knowledge.memory_namespace_revisions.revision+1
    RETURNING revision INTO r;
    INSERT INTO knowledge.memory_index_changes VALUES(ns,r,id);
END $$;
CREATE FUNCTION knowledge.engineering_memory_changed() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ns jsonb;
BEGIN
    ns := jsonb_build_array('engineering',NEW.project_id,lower(NEW.repository),NEW.actor);
    IF TG_TABLE_NAME='memory_records' THEN
        IF NEW.memory_kind='working' THEN RETURN NULL; END IF;
        IF NEW.legacy_memory_id IS NOT NULL THEN
            PERFORM knowledge.memory_changed(ns,NEW.legacy_memory_id);
        END IF;
    ELSE
        -- A legacy revocation also retires its mapped revision.
        PERFORM knowledge.memory_changed(ns,memory_id) FROM knowledge.memory_records
        WHERE legacy_memory_id=NEW.memory_id;
    END IF;
    PERFORM knowledge.memory_changed(ns,NEW.memory_id);
    RETURN NULL;
END $$;
CREATE TRIGGER engineering_memory_outbox AFTER INSERT OR UPDATE ON knowledge.memory_records
FOR EACH ROW EXECUTE FUNCTION knowledge.engineering_memory_changed();
CREATE TRIGGER legacy_memory_outbox AFTER INSERT OR UPDATE ON knowledge.memories
FOR EACH ROW EXECUTE FUNCTION knowledge.engineering_memory_changed();
CREATE FUNCTION knowledge.personal_memory_changed() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE item app.personal_memory_items%ROWTYPE;
BEGIN
    item := COALESCE(NEW,OLD);
    PERFORM knowledge.memory_changed(jsonb_build_array('personal',item.tenant_id,item.user_id),
        item.memory_id);
    RETURN NULL;
END $$;
CREATE TRIGGER personal_memory_outbox AFTER INSERT OR UPDATE OR DELETE ON app.personal_memory_items
FOR EACH ROW EXECUTE FUNCTION knowledge.personal_memory_changed();

-- Source identity and lifecycle are authoritative even while the rebuild is catching up.
CREATE VIEW knowledge.memory_index_sources AS
SELECT jsonb_build_array('engineering',m.project_id,m.repository,m.actor) namespace,
       m.memory_id,1::bigint version,m.memory_kind kind,m.scope_kind,m.commit_sha,
       NULL::text project_filter,NULL::text recall_policy,NULL::timestamptz valid_until
FROM knowledge.memory_records m
WHERE m.status='active' AND m.verification_status IN ('verified','supported')
AND (m.memory_kind IN ('episodic','semantic') OR
     (m.memory_kind='procedural' AND EXISTS (
       SELECT 1 FROM knowledge.memory_active_procedures a WHERE a.memory_id=m.memory_id)))
AND NOT EXISTS (SELECT 1 FROM knowledge.memories l
                WHERE l.memory_id=m.legacy_memory_id AND l.revoked_at IS NOT NULL)
UNION ALL
SELECT jsonb_build_array('engineering',l.project_id,lower(l.repository),l.actor),
       l.memory_id,1::bigint,'episodic','repository',NULL,NULL,NULL,NULL
FROM knowledge.memories l
WHERE l.revoked_at IS NULL AND NOT EXISTS (
    SELECT 1 FROM knowledge.memory_records m WHERE m.legacy_memory_id=l.memory_id)
UNION ALL
SELECT jsonb_build_array('personal',i.tenant_id,i.user_id),i.memory_id,v.version,i.kind,
       'project',NULL,i.project_id,v.recall_policy,v.valid_until
FROM app.personal_memory_items i JOIN app.personal_memory_versions v
ON i.memory_id=v.memory_id AND i.current_version=v.version WHERE v.status='active';

INSERT INTO knowledge.memory_namespace_revisions(namespace,historical)
SELECT DISTINCT namespace,true FROM knowledge.memory_index_sources;

CREATE TABLE knowledge.memory_index_generations (
    generation_id uuid PRIMARY KEY, namespace jsonb NOT NULL REFERENCES knowledge.memory_namespace_revisions,
    signature text NOT NULL, config_hash text NOT NULL,
    state text NOT NULL CHECK(state IN ('building','active','retiring','retired')),
    base_revision bigint NOT NULL, indexed_revision bigint NOT NULL,
    expected_pointer bigint NOT NULL,
    manifest_hash text, verified_revision bigint, error_code text, next_attempt timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX memory_index_active ON knowledge.memory_index_generations(namespace) WHERE state='active';
CREATE UNIQUE INDEX memory_index_building ON knowledge.memory_index_generations(namespace) WHERE state='building';
CREATE TABLE knowledge.memory_index_inputs (
    generation_id uuid REFERENCES knowledge.memory_index_generations, memory_id uuid,
    version bigint NOT NULL, PRIMARY KEY(generation_id,memory_id)
);
CREATE TABLE knowledge.memory_search_documents (
    generation_id uuid REFERENCES knowledge.memory_index_generations, memory_id uuid,
    version bigint NOT NULL, raw_hash text NOT NULL, projection_hash text NOT NULL,
    chunk_hashes text[] NOT NULL CHECK(cardinality(chunk_hashes)>0),
    PRIMARY KEY(generation_id,memory_id)
);
CREATE TABLE knowledge.memory_search_chunks (
    generation_id uuid, memory_id uuid, ordinal integer NOT NULL CHECK(ordinal>=0),
    start_char integer NOT NULL, body text NOT NULL, content_hash text NOT NULL,
    doc_length integer NOT NULL CHECK(doc_length>=0), token_count integer NOT NULL CHECK(token_count>0),
    embedding vector(1024) NOT NULL CHECK(vector_norm(embedding)>0),
    FOREIGN KEY(generation_id,memory_id) REFERENCES knowledge.memory_search_documents ON DELETE CASCADE,
    PRIMARY KEY(generation_id,memory_id,ordinal)
);
CREATE INDEX memory_search_cosine ON knowledge.memory_search_chunks USING hnsw (embedding vector_cosine_ops);
CREATE TABLE knowledge.memory_term_postings (
    generation_id uuid, memory_id uuid, ordinal integer, term text NOT NULL, tf integer NOT NULL CHECK(tf>0),
    FOREIGN KEY(generation_id,memory_id,ordinal) REFERENCES knowledge.memory_search_chunks ON DELETE CASCADE,
    PRIMARY KEY(generation_id,term,memory_id,ordinal)
);
CREATE INDEX memory_change_key ON knowledge.memory_index_changes(namespace,memory_id,revision);
