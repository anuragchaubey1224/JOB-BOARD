-- `listing_liveness.priority` was dead weight.
--
-- The column was declared NOT NULL DEFAULT 0, an index was built on it, and
-- `claim_due` ordered by it twice -- but no statement anywhere ever wrote a
-- value, so every row held 0 and the queue's "highest expected harm first"
-- collapsed to its tiebreaker. The simulator, meanwhile, ranked listings with
-- `scheduler.policy.priority` and proved a budget argument the database did
-- not implement.
--
-- The ordering now computes that same expression in SQL at claim time, so
-- there is nothing to keep in step and nothing to go stale. The column and
-- its index go, and the index that remains serves the filter the claim
-- actually runs: due rows for one source.

DROP INDEX IF EXISTS listing_due_by_source_idx;

ALTER TABLE listing_liveness DROP COLUMN IF EXISTS priority;

CREATE INDEX IF NOT EXISTS listing_due_by_source_idx
    ON listing_liveness (source, next_check_at)
    WHERE state <> 1;
