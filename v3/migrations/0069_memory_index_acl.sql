-- ACL changes are source changes too. The ordinary view hides revoked memberships
-- immediately. Outbox processing then removes the previously published chunks.
ALTER VIEW knowledge.memory_index_sources RENAME TO memory_source_versions;
CREATE VIEW knowledge.memory_index_sources AS
SELECT s.* FROM knowledge.memory_source_versions s
WHERE s.namespace->>0='engineering' OR EXISTS (
    SELECT 1 FROM app.web_accounts a WHERE a.user_id::text=s.namespace->>2
    AND (s.project_filter IS NULL OR a.is_owner OR EXISTS (
        SELECT 1 FROM app.harness_project_memberships m WHERE m.user_id=a.user_id
        AND m.workspace_id=s.project_filter AND m.revoked_at IS NULL
    ))
);

CREATE FUNCTION knowledge.notify_memory_access_change(account uuid, project text)
RETURNS void LANGUAGE sql AS $$
    SELECT knowledge.memory_changed(jsonb_build_array('personal',i.tenant_id,i.user_id),i.memory_id)
    FROM app.personal_memory_items i WHERE i.user_id=account
    AND (project IS NULL OR i.project_id=project) ORDER BY i.tenant_id,i.memory_id
$$;
CREATE FUNCTION knowledge.membership_memory_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM knowledge.notify_memory_access_change(OLD.user_id, OLD.workspace_id);
    END IF;
    IF TG_OP='INSERT' OR (TG_OP='UPDATE' AND
        (OLD.user_id,OLD.workspace_id) IS DISTINCT FROM (NEW.user_id,NEW.workspace_id)) THEN
        PERFORM knowledge.notify_memory_access_change(NEW.user_id, NEW.workspace_id);
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER membership_memory_outbox AFTER INSERT OR UPDATE OR DELETE ON app.harness_project_memberships
FOR EACH ROW EXECUTE FUNCTION knowledge.membership_memory_changed();
CREATE FUNCTION knowledge.owner_memory_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM knowledge.notify_memory_access_change(NEW.user_id,NULL);
    RETURN NULL;
END $$;
CREATE TRIGGER owner_memory_outbox AFTER UPDATE OF is_owner ON app.web_accounts
FOR EACH ROW WHEN (OLD.is_owner IS DISTINCT FROM NEW.is_owner) EXECUTE FUNCTION knowledge.owner_memory_changed();

-- Reconcile access removals captured by the narrower view when upgrading a populated index.
SELECT knowledge.memory_changed(namespace,memory_id) FROM (
    SELECT namespace,memory_id FROM knowledge.memory_source_versions
    EXCEPT SELECT namespace,memory_id FROM knowledge.memory_index_sources
) unseen ORDER BY namespace,memory_id;
