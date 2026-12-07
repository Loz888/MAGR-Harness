-- Prefer observed repair/publication receipts to phase labels for new work.
DROP TRIGGER capture_workbench_result ON app.workbench_transitions;
CREATE FUNCTION knowledge.capture_workbench_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE source_task uuid; receipt jsonb; result text; identity text; kind text;
BEGIN
    source_task := NEW.task_id;
    IF TG_TABLE_NAME='workbench_events' THEN
        kind := 'repair_receipt';
        receipt := jsonb_build_object('task_id',source_task,'seq',NEW.seq,'status',NEW.status,
            'finding',NEW.payload->>'finding_id','receipts',coalesce(NEW.payload->'receipts','[]'));
        IF NEW.status='waiting_approval' AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(receipt->'receipts') r
            WHERE r->>'status'='passed' AND r->>'artifact_hash' IS NOT NULL
        ) THEN result := 'success';
        ELSIF NEW.status IN ('public_tests_failed','verification_failed','exhausted','patch_rejected')
            THEN result := 'failure';
        ELSE result := 'inconclusive';
        END IF;
        identity := 'repair:'||source_task||':'||encode(sha256(convert_to(
            (receipt-'seq')::text,'UTF8')),'hex');
    ELSE
        kind := 'publication_receipt';
        receipt := jsonb_build_object('task_id',source_task,'publication_id',NEW.publication_id,
            'status',NEW.status,'proposal_id',NEW.proposal_id,'payload_hash',NEW.payload_hash,
            'external_id',NEW.external_id);
        result := CASE WHEN NEW.status='succeeded' AND NEW.external_id IS NOT NULL THEN 'success'
            WHEN NEW.status='failed' THEN 'failure' ELSE 'inconclusive' END;
        identity := 'publication:'||NEW.publication_id||':'||encode(sha256(convert_to(
            receipt::text,'UTF8')),'hex');
    END IF;
    INSERT INTO knowledge.memory_source_events(source_key,source_type,project_id,repository,actor,
        task_family_id,run_id,ticket_id,commit_sha,outcome,envelope)
    SELECT identity,kind,t.project_id,t.repository,m.actor,t.thread_id::text,r.run_id,r.ticket_id,
        w.resolved_commit,result,receipt FROM app.workbench_tasks w JOIN app.runs r
        ON r.run_id=coalesce(w.repair_run_id,w.audit_run_id,w.verifier_run_id)
    JOIN app.tickets k USING(ticket_id) JOIN app.threads t ON t.thread_id=k.thread_id
    JOIN app.mandates m USING(mandate_id) WHERE w.task_id=source_task AND t.repository=w.repository
        AND m.project_id=t.project_id ON CONFLICT(source_key) DO NOTHING;
    RETURN NEW;
END $$;
CREATE TRIGGER capture_repair_memory_receipt AFTER INSERT ON app.workbench_events
    FOR EACH ROW WHEN (NEW.kind='repair.outcome') EXECUTE FUNCTION knowledge.capture_workbench_receipt();
CREATE TRIGGER capture_publication_memory_receipt AFTER INSERT OR UPDATE OF status,external_id,proposal_id,payload_hash ON app.workbench_publications
    FOR EACH ROW WHEN (NEW.status IN ('succeeded','failed','exported'))
    EXECUTE FUNCTION knowledge.capture_workbench_receipt();

CREATE FUNCTION knowledge.revoke_replaced_source() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME='general_tasks' THEN
        INSERT INTO knowledge.memory_source_revocations(source_event_id,reason)
        SELECT source_event_id,'GENERAL_TASK_REVISION_CHANGED' FROM knowledge.memory_source_events
        WHERE source_type='general' AND envelope->>'task_id'=OLD.task_id::text
          AND (envelope->>'revision')::bigint<>NEW.current_revision ON CONFLICT DO NOTHING;
    ELSIF TG_TABLE_NAME='workbench_events' THEN
        INSERT INTO knowledge.memory_source_revocations(source_event_id,reason)
        SELECT source_event_id,'REPAIR_RECEIPT_CHANGED' FROM knowledge.memory_source_events
        WHERE source_type='repair_receipt' AND envelope->>'task_id'=OLD.task_id::text
          AND (envelope->>'seq')::int=OLD.seq ON CONFLICT DO NOTHING;
    ELSIF TG_TABLE_NAME='workbench_publications' THEN
        INSERT INTO knowledge.memory_source_revocations(source_event_id,reason)
        SELECT source_event_id,'PUBLICATION_RECEIPT_CHANGED' FROM knowledge.memory_source_events
        WHERE source_type='publication_receipt' AND envelope->>'publication_id'=OLD.publication_id::text
          AND envelope->>'status'=OLD.status
          AND envelope->>'external_id' IS NOT DISTINCT FROM OLD.external_id
          AND envelope->>'payload_hash'=OLD.payload_hash AND envelope->>'proposal_id'=OLD.proposal_id
          ON CONFLICT DO NOTHING;
    ELSE
        INSERT INTO knowledge.memory_source_revocations(source_event_id,reason)
        SELECT source_event_id,'VERDICT_CHANGED' FROM knowledge.memory_source_events
        WHERE source_type='verdict' AND envelope->>'verdict_id'=OLD.verdict_id::text
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$;
CREATE TRIGGER general_source_revision AFTER UPDATE OF current_revision ON app.general_tasks
    FOR EACH ROW WHEN (OLD.current_revision<>NEW.current_revision)
    EXECUTE FUNCTION knowledge.revoke_replaced_source();
CREATE TRIGGER invalidate_publication_source AFTER UPDATE ON app.workbench_publications
    FOR EACH ROW WHEN (ROW(OLD.status,OLD.external_id,OLD.proposal_id,OLD.payload_hash)
        IS DISTINCT FROM ROW(NEW.status,NEW.external_id,NEW.proposal_id,NEW.payload_hash))
    EXECUTE FUNCTION knowledge.revoke_replaced_source();
CREATE TRIGGER invalidate_deleted_publication_source AFTER DELETE ON app.workbench_publications
    FOR EACH ROW EXECUTE FUNCTION knowledge.revoke_replaced_source();
CREATE TRIGGER invalidate_repair_source AFTER UPDATE OF payload,status,kind OR DELETE
    ON app.workbench_events FOR EACH ROW WHEN (OLD.kind='repair.outcome')
    EXECUTE FUNCTION knowledge.revoke_replaced_source();

CREATE TRIGGER invalidate_verdict_source AFTER UPDATE OR DELETE ON app.verdicts
    FOR EACH ROW EXECUTE FUNCTION knowledge.revoke_replaced_source();
