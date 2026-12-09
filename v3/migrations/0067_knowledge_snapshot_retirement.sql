-- Retire an exact inventory entry only after the replacement is active. Historical
-- membership IDs and source hashes remain available after deleting retired vectors.
ALTER TABLE knowledge.snapshots DROP CONSTRAINT snapshots_status_check;
ALTER TABLE knowledge.snapshots ADD CHECK (status IN ('building','ready','failed','retired'));

CREATE TABLE knowledge.snapshot_retirements (
    snapshot_id uuid PRIMARY KEY REFERENCES knowledge.snapshots,
    replacement_id uuid NOT NULL REFERENCES knowledge.snapshots,
    source_manifest_hash text NOT NULL,
    membership jsonb NOT NULL CHECK (jsonb_typeof(membership) = 'array'),
    retired_at timestamptz NOT NULL DEFAULT now(),
    CHECK (replacement_id <> snapshot_id)
);
CREATE FUNCTION knowledge.protect_retirement() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'snapshot retirement records are immutable';
END $$;
CREATE TRIGGER immutable_retirement BEFORE UPDATE OR DELETE ON knowledge.snapshot_retirements
    FOR EACH ROW EXECUTE FUNCTION knowledge.protect_retirement();

CREATE OR REPLACE FUNCTION knowledge.protect_r4_snapshot() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'ready' AND NEW.status = 'retired'
        AND to_jsonb(OLD) - 'status' = to_jsonb(NEW) - 'status'
        AND EXISTS (
            SELECT 1 FROM knowledge.snapshot_retirements r
            JOIN knowledge.active_snapshots a ON a.snapshot_id = r.replacement_id
            JOIN knowledge.snapshots s ON s.snapshot_id = a.snapshot_id
            WHERE r.snapshot_id = OLD.snapshot_id
              AND (a.project_id,a.repository,a.actor) = (OLD.project_id,OLD.repository,OLD.actor)
              AND s.status = 'ready' AND s.dimension = 1024
              AND s.config->>'embedding_model' = 'BAAI/bge-m3'
              AND s.config->>'embedding_signature' ~ '^[a-f0-9]{64}$'
        ) AND NOT EXISTS (SELECT 1 FROM knowledge.active_snapshots WHERE snapshot_id=OLD.snapshot_id)
        THEN RETURN NEW;
    END IF;
    IF OLD.status IN ('ready','retired') OR NEW.status = 'retired' THEN
        RAISE EXCEPTION 'ready or retired knowledge snapshots are immutable';
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION knowledge.protect_r4_membership() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' AND EXISTS (
        SELECT 1 FROM knowledge.snapshots WHERE snapshot_id=OLD.snapshot_id AND
        (status='ready' OR (status='retired' AND TG_OP <> 'DELETE'))
    ) THEN RAISE EXCEPTION 'ready knowledge membership is immutable'; END IF;
    IF TG_OP <> 'DELETE' AND EXISTS (
        SELECT 1 FROM knowledge.snapshots WHERE snapshot_id=NEW.snapshot_id AND status <> 'building'
    ) THEN RAISE EXCEPTION 'membership target must be building'; END IF;
    RETURN COALESCE(NEW,OLD);
END $$;
