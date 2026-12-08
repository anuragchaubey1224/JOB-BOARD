-- Liveness store, initial schema.
--
-- Five tables from architecture.md §4, plus two this part adds and justifies
-- below.  Every enum column is SMALLINT holding a liveness.domain IntEnum: the
-- enum member's value is part of this schema, so adding members is safe and
-- renumbering them is a migration.

-- ---------------------------------------------------------------------------
-- 4.1 · job — canonical identity
--
-- The same role reaches us from several boards with a different id each time.
-- Observed: one internship arrived twice, two days apart, as 5d97d50fdd (zoho)
-- and a71a97a254 (foundit).  job_key is what gets closed; keying liveness on a
-- source id would close one copy and leave the other live, which is R2
-- violated in exactly the case that matters most.
-- ---------------------------------------------------------------------------
CREATE TABLE job (
    job_key        TEXT PRIMARY KEY,
    title_norm     TEXT        NOT NULL,
    company_key    TEXT        NOT NULL,
    location_norm  TEXT,
    first_seen_at  TIMESTAMPTZ NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX job_company_idx ON job (company_key);

-- Ingest asks "which jobs already exist for this title and place" before it
-- compares company names (domain.identity.resolve_or_mint).  Narrowing first is
-- what keeps the loose company rule honest: it is only ever asked about two
-- employers already hiring for the same role in the same city.
CREATE INDEX job_title_location_idx ON job (title_norm, location_norm);

-- ---------------------------------------------------------------------------
-- 4.4 · source_policy — per-source behaviour as data, not code
--
-- Declared before listing_liveness because the listing references it.  Sources
-- differ enormously: median age at delivery ran from 0.4 days to 116 days
-- across the measured corpus, and 56% of apply URLs pointed at one
-- rate-limited host.  Rate limits change, a source gets blocked, a hazard gets
-- re-fitted.  None of that should require a deploy.
-- ---------------------------------------------------------------------------
CREATE TABLE source_policy (
    source          TEXT PRIMARY KEY,
    source_class    SMALLINT NOT NULL,  -- domain.SourceClass
    rps_limit       REAL     NOT NULL,
    daily_limit     INTEGER  NOT NULL,
    lambda_per_day  REAL     NOT NULL,  -- fitted close hazard for this source
    min_ttl_s       INTEGER  NOT NULL,
    max_ttl_s       INTEGER  NOT NULL,
    enabled         BOOLEAN  NOT NULL DEFAULT true,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT source_policy_ttl_window CHECK (min_ttl_s > 0 AND min_ttl_s < max_ttl_s),
    CONSTRAINT source_policy_hazard CHECK (lambda_per_day > 0 AND lambda_per_day < 1)
);

-- ---------------------------------------------------------------------------
-- 4.2 · listing_liveness — per-source observation
-- ---------------------------------------------------------------------------
CREATE TABLE listing_liveness (
    stable_job_id     TEXT PRIMARY KEY,     -- "<source>:<id as received>"
    job_key           TEXT        NOT NULL REFERENCES job (job_key) ON DELETE CASCADE,
    source            TEXT        NOT NULL REFERENCES source_policy (source),
    apply_url         TEXT        NOT NULL,
    ats_board         TEXT,                 -- greenhouse board token; enables batching
    ats_req_id        TEXT,

    state             SMALLINT    NOT NULL, -- domain.Liveness: 0 open · 1 closed · 2 uncertain
    evidence          SMALLINT    NOT NULL, -- domain.ProbeKind — which probe decided
    confidence        REAL        NOT NULL,

    last_checked_at   TIMESTAMPTZ,          -- also the preflight freshness cache (§5.6)
    next_check_at     TIMESTAMPTZ NOT NULL,
    check_count       INTEGER     NOT NULL DEFAULT 0,
    consecutive_fail  SMALLINT    NOT NULL DEFAULT 0,
    closed_at         TIMESTAMPTZ,

    etag              TEXT,                 -- conditional request support
    last_modified     TEXT,

    posted_at         TIMESTAMPTZ,
    impressions       INTEGER     NOT NULL DEFAULT 0,
    priority          REAL        NOT NULL DEFAULT 0,

    CONSTRAINT listing_confidence CHECK (confidence >= 0 AND confidence <= 1),
    -- A closed listing without a closure time cannot be audited, and
    -- JobVerdict refuses to be constructed from one.  Enforced in both places
    -- because the database outlives any particular version of the code.
    CONSTRAINT listing_closed_has_time CHECK ((state = 1) = (closed_at IS NOT NULL))
);

-- The scheduler's only hot query.  Closed is terminal for scheduling, and over
-- time closed listings dominate the table; a plain index on next_check_at
-- would make the scheduler walk past history forever.  The partial predicate
-- keeps the index proportional to live work.
CREATE INDEX listing_due_idx ON listing_liveness (next_check_at)
    WHERE state <> 1;
CREATE INDEX listing_due_by_source_idx ON listing_liveness (source, priority DESC, next_check_at)
    WHERE state <> 1;
CREATE INDEX listing_job_idx ON listing_liveness (job_key);
CREATE INDEX listing_ats_idx ON listing_liveness (ats_board)
    WHERE ats_board IS NOT NULL;

-- ---------------------------------------------------------------------------
-- 4.3 · job_liveness — the rolled-up verdict
--
-- A separate projection rather than an aggregate over listings, because the
-- read path must not join.  This is what the gate consumes and what gets
-- mirrored into Redis.
-- ---------------------------------------------------------------------------
CREATE TABLE job_liveness (
    job_key             TEXT PRIMARY KEY REFERENCES job (job_key) ON DELETE CASCADE,
    state               SMALLINT    NOT NULL,  -- domain.Liveness
    closed_at           TIMESTAMPTZ,
    decided_by          SMALLINT    NOT NULL,  -- domain.RollupRule, 1-5 as in §4.3

    -- Added here, not in §4.3.  That section calls decided_by "which
    -- listing/probe drove the verdict"; the rule number and the listing id
    -- answer different halves of it, and when a removal turns out to be wrong
    -- the question asked is always "which source told us that".  P7.
    decided_by_listing  TEXT,

    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT job_closed_has_time CHECK ((state = 1) = (closed_at IS NOT NULL))
);

-- Reconciliation cursor.  Redis is written after the transaction commits, so a
-- crash in between leaves the cache missing a closure.  Replaying every job
-- whose verdict changed since a watermark repairs that without an outbox
-- table; SADD is idempotent, so replaying more than necessary is harmless.
CREATE INDEX job_liveness_updated_idx ON job_liveness (updated_at);

-- Rebuilding closed:v1 from truth reads only closed jobs.
CREATE INDEX job_liveness_closed_idx ON job_liveness (job_key) WHERE state = 1;

-- ---------------------------------------------------------------------------
-- 4.5 · probe_log — audit and training data
--
-- Partitioned by time because retention here is dropping a partition rather
-- than deleting rows: this table grows by one row per probe, and DELETE on
-- tens of millions of rows costs more than the probes did.
--
-- A DEFAULT partition exists so an insert can never fail for want of one.
-- Monthly partitions are created ahead by maintenance; the default catches
-- anything that falls outside them.
-- ---------------------------------------------------------------------------
CREATE TABLE probe_log (
    id             BIGSERIAL,
    stable_job_id  TEXT        NOT NULL,
    probed_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    probe_kind     SMALLINT    NOT NULL,  -- domain.ProbeKind
    outcome        SMALLINT    NOT NULL,  -- domain.Liveness
    http_status    INTEGER,
    final_url      TEXT,                  -- soft-404 detection depends on this (§6)
    latency_ms     INTEGER,
    error          TEXT,

    PRIMARY KEY (id, probed_at)
) PARTITION BY RANGE (probed_at);

CREATE TABLE probe_log_default PARTITION OF probe_log DEFAULT;

CREATE INDEX probe_log_listing_idx ON probe_log (stable_job_id, probed_at DESC);

-- ---------------------------------------------------------------------------
-- user_report — the cheapest evidence there is
--
-- Not in §4, but rule 2 of the rollup needs a count and the count has to be of
-- distinct users: one person retrying a broken apply link three times is one
-- report, not three.  The primary key makes that true by construction rather
-- than by a query that has to remember DISTINCT.
-- ---------------------------------------------------------------------------
CREATE TABLE user_report (
    job_key      TEXT        NOT NULL REFERENCES job (job_key) ON DELETE CASCADE,
    user_id      TEXT        NOT NULL,
    reported_at  TIMESTAMPTZ NOT NULL DEFAULT now(),

    PRIMARY KEY (job_key, user_id)
);

-- ---------------------------------------------------------------------------
-- 4.6 · deck_item — shown for the seam, not owned by this system
--
-- A deck stores 13-15 items and shows 10.  When the gate drops a closed job
-- the next reserve takes its place; without it a removal either leaves a gap
-- or forces a re-rank on the read path.
-- ---------------------------------------------------------------------------
CREATE TABLE deck_item (
    deck_id     TEXT     NOT NULL,
    job_key     TEXT     NOT NULL REFERENCES job (job_key) ON DELETE CASCADE,
    rank        SMALLINT NOT NULL,
    is_reserve  BOOLEAN  NOT NULL DEFAULT false,

    PRIMARY KEY (deck_id, job_key)
);

CREATE INDEX deck_item_rank_idx ON deck_item (deck_id, rank);
