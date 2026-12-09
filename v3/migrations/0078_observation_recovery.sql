-- Recovery has its own per-source cursor and lease, independent of the embedding queue.
CREATE TABLE knowledge.memory_observation_recovery (
    source_event_id uuid PRIMARY KEY REFERENCES knowledge.memory_source_events,
    attempt bigint NOT NULL CHECK (attempt > 0),
    state text NOT NULL CHECK (state IN ('claimed','complete','failed','blocked')),
    lease_id uuid NOT NULL,
    next_attempt_at timestamptz NOT NULL,
    reason text,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX observation_recovery_retry ON knowledge.memory_observation_recovery(next_attempt_at)
    WHERE state IN ('claimed','failed');
CREATE INDEX memory_source_recovery_scan ON knowledge.memory_source_events
    (project_id,repository,actor,created_at,source_event_id);
