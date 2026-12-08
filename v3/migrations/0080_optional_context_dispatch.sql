-- The prepared request remains the idempotency key across suspend/resume.
-- Keep a separate digest when optional memory was removed before dispatch.
ALTER TABLE app.harness_operations ADD COLUMN dispatched_request_hash char(64)
    CHECK (dispatched_request_hash ~ '^[a-f0-9]{64}$');
