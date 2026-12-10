# Job Liveness System 

---

## 1 · Requirements

| id | requirement |
|---|---|
| **R1** | No closed job is shown to a user. |
| **R2** | When a job closes *after* being shown, it disappears for **all** users. |
| **C1** | Database writes and outbound API calls must be bounded and controllable. |
| **S1** | 100,000 users × 10 jobs each = 1,000,000 impressions. Must stay correct as this grows. |


---

## 2 · Design principles

**P1 · Verify jobs, not impressions.**
A million impressions are not a million jobs. The same listing sits in thousands of decks.
Verification cost is `O(distinct jobs shown)`, never `O(users × jobs)`. Deduplicating first is
the single largest lever available and it costs one `SELECT DISTINCT`.

**P2 · Liveness lives in exactly one place.**
It is never copied into a user's deck row. This is what makes R2 free: closing a job is **one
write**, and every user's next render reflects it. The alternative — a flag on each deck row —
makes a popular job closing into thousands of updates.

**P3 · Three states, never two.**
`OPEN` / `CLOSED` / `UNCERTAIN`. The two errors are not symmetric: a wrongly-closed job is
deleted from every deck and the user never learns it existed, while a wrongly-open job costs
one click. `UNCERTAIN` means the system is never forced to guess, and the UI can label instead
of silently dropping.

**P4 · Free and authoritative before paid and inferential.**
An ATS feed returns every open requisition for a company in one request, and absence from it
is proof. Always exhaust that before spending a rate-limited scrape.

**P5 · Spend scarce quota where it buys the most.**
Impressions follow a power law. Recheck interval is tuned per job, derived in §7.2, not set
flat.

**P6 · Degrade, never block.**
If a source is rate-limited or down, mark `UNCERTAIN` and keep serving with a freshness label.
A verification outage must never empty a user's deck or add latency to a render.

**P7 · Every verdict carries provenance.**
Which probe decided, when, with what evidence. Without this the system cannot be debugged, and
a false close cannot be traced.

---

## 3 · High-level design

```
                    ┌────────────────────────────────────────────────┐
  user request ───► │  READ PATH                       target <1 ms  │
                    │  ┌──────────────┐    ┌───────────────────────┐ │
                    │  │ Deck Service │───►│ Liveness Gate (Redis) │ │
                    │  └──────────────┘    └───────────┬───────────┘ │
                    │         filter closed · backfill │ from reserve│
                    └──────────────────────────────────┼─────────────┘
                                                       │ read
            ┌──────────────────────────────────────────▼─────────────┐
            │  LIVENESS STORE                                        │
            │  Postgres  listing_liveness → job_liveness  (truth)    │
            │  Redis     closed set + per-job state       (hot copy) │
            └──────────────────────────▲─────────────────────────────┘
                                       │ write  (one per state change)
        ┌──────────────────────────────┼──────────────────────────────┐
        │                              │                              │
┌───────┴──────────┐      ┌────────────┴───────────┐      ┌───────────┴──────────┐
│  SWEEPER         │      │  PREFLIGHT             │      │  USER SIGNAL         │
│  async · batched │      │  sync · on apply or    │      │  "couldn't apply"    │
│  scheduler picks │      │  before tailoring      │      │  strongest evidence  │
│  what is due     │      │  1 probe · ~500 ms     │      │  cheapest to collect │
└───────┬──────────┘      └────────────┬───────────┘      └──────────────────────┘
        │                              │
        └──────────────┬───────────────┘
                       ▼
        ┌──────────────────────────────────────────┐
        │  PROBE LAYER        (pluggable per source)│
        │  A  ATS feed      1 request = N jobs      │
        │  B  HTTP probe    404/410 · soft-404 ·    │
        │                   JSON-LD validThrough    │
        │  C  Survival prior   free · never closes  │
        └──────────────────────────────────────────┘
```

### Components

| component | responsibility | why it is separate |
|---|---|---|
| **Liveness Store** | the one true answer to "is this job open" | single writer target makes R2 one write |
| **Liveness Gate** | read-path filter + backfill | keeps all network work off the render path |
| **Sweeper** | async batch verification | decoupled so probe latency never touches users |
| **Scheduler** | decides *what* to verify next | the cost-control brain; isolated so it is testable alone |
| **Probe Layer** | source-specific verification | sources differ by 100x in cost and authority; one interface, many adapters |
| **Preflight** | synchronous check at the moment of intent | tiny volume, highest value |
| **Identity** | maps source listings to one canonical job | required for R2 correctness (§5.2) |

---

## 4 · Data model


### 4.1 · `job` — canonical identity

```sql
CREATE TABLE job (
    job_key        TEXT PRIMARY KEY,        -- canonical id, stable across sources
    title_norm     TEXT        NOT NULL,
    company_key    TEXT        NOT NULL,
    location_norm  TEXT,
    first_seen_at  TIMESTAMPTZ NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX job_company_idx ON job (company_key);
```

**Why this exists.** The same role is posted to several boards and arrives with a *different*
id each time. Observed directly: one internship arrived twice, two days apart, as
`a71a97a254` (zoho) and `5d97d50fdd` (a second feed) — same employer, same title. If liveness
were keyed on the source id, closing one copy would leave the other live, and R2 would be
violated in exactly the case that matters most.

The second copy is also the clearest example of why the delivered `source` field cannot be
trusted: it is labelled as one aggregator and its apply URL points at a different one
entirely. Part 9 classifies on the URL for that reason.

`job_key` is what we close. `company_key` is normalised (strip non-alphanumerics, then legal
suffixes — `mnrtechnologies` and `mnr technologies global pvt ltd` must collapse to one key).

### 4.2 · `listing_liveness` — per-source observation

```sql
CREATE TABLE listing_liveness (
    stable_job_id     TEXT PRIMARY KEY,     -- the source-scoped id, as received
    job_key           TEXT        NOT NULL REFERENCES job(job_key),
    source            TEXT        NOT NULL,
    apply_url         TEXT        NOT NULL,
    ats_board         TEXT,                 -- e.g. greenhouse board token; enables batching
    ats_req_id        TEXT,

    state             SMALLINT    NOT NULL, -- 0 open · 1 closed · 2 uncertain
    evidence          SMALLINT    NOT NULL, -- which probe decided (ProbeKind)
    confidence        REAL        NOT NULL,

    last_checked_at   TIMESTAMPTZ,          -- also the preflight freshness cache (§5.6)
    next_check_at     TIMESTAMPTZ NOT NULL,
    check_count       INTEGER     NOT NULL DEFAULT 0,
    consecutive_fail  SMALLINT    NOT NULL DEFAULT 0,
    closed_at         TIMESTAMPTZ,

    etag              TEXT,                 -- conditional request support
    last_modified     TEXT,

    posted_at         TIMESTAMPTZ,
    impressions       INTEGER     NOT NULL DEFAULT 0
);
-- There is deliberately no `priority` column. Priority is a function of
-- `now()` and of impressions that move between probes, so any stored copy is
-- stale the moment it is written -- and a column nothing maintains reads as
-- correct while the queue silently falls through to its tiebreaker. It is
-- computed in the claim query instead.

-- the scheduler's only hot query; closed listings are excluded from the index entirely
CREATE INDEX listing_due_idx ON listing_liveness (next_check_at)
    WHERE state <> 1;
CREATE INDEX listing_due_by_source_idx ON listing_liveness (source, next_check_at)
    WHERE state <> 1;
CREATE INDEX listing_job_idx ON listing_liveness (job_key);
CREATE INDEX listing_ats_idx ON listing_liveness (ats_board)
    WHERE ats_board IS NOT NULL;
```

**Why a partial index on `state <> 1`.** Closed is terminal for scheduling purposes. Over time
closed listings dominate the table, and a plain index on `next_check_at` would force the
scheduler to walk past them forever. Excluding them keeps the index proportional to *live*
work, not to history.

**Reopening** is handled lazily: a closed listing that reappears in a fresh ATS feed is
reopened by the feed sweep. We do not poll closed listings to catch this; the case is rare and
polling it would cost more than it is worth. Stated as a known, deliberate gap.

**Why `etag` / `last_modified` are stored.** A conditional request answered with `304 Not
Modified` costs a fraction of a full fetch. On a C1-constrained system this is free money.

**Why `consecutive_fail` exists.** A probe that times out is not evidence of closure. The
counter lets repeated failure degrade a listing to `UNCERTAIN` without ever letting a network
problem masquerade as a closed job (P3).

### 4.3 · `job_liveness` — the rolled-up verdict

```sql
CREATE TABLE job_liveness (
    job_key     TEXT PRIMARY KEY REFERENCES job(job_key),
    state       SMALLINT    NOT NULL,
    closed_at   TIMESTAMPTZ,
    decided_by  SMALLINT    NOT NULL,   -- which listing/probe drove the verdict
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

**Why a separate rollup rather than reading listings at render.** The read path must not join
or aggregate. This table is the projection the gate consumes, and it is what gets mirrored
into Redis.

**Rollup precedence — authority-weighted, not majority.**

| order | condition | verdict |
|---|---|---|
| 1 | any Tier-A (ATS feed) listing says CLOSED | **CLOSED** |
| 2 | user reports ≥ threshold | **CLOSED** |
| 3 | all listings CLOSED | **CLOSED** |
| 4 | any listing OPEN and checked within its TTL | **OPEN** |
| 5 | otherwise | **UNCERTAIN** |

Rule 1 is the force multiplier: the employer's own ATS dropping the requisition kills every
aggregator copy at once, even those we have not probed and may not be able to probe.

### 4.4 · `source_policy` — per-source behaviour as data, not code

```sql
CREATE TABLE source_policy (
    source          TEXT PRIMARY KEY,
    source_class    SMALLINT NOT NULL,  -- A authoritative · B scrapeable · C hard · D unknown
    rps_limit       REAL     NOT NULL,
    daily_limit     INTEGER  NOT NULL,
    lambda_per_day  REAL     NOT NULL,  -- fitted close hazard for this source
    min_ttl_s       INTEGER  NOT NULL,
    max_ttl_s       INTEGER  NOT NULL,
    enabled         BOOLEAN  NOT NULL DEFAULT true
);
```

**Why a table and not constants.** Sources differ enormously — in the measured corpus the
median age at delivery ranged from 0.4 days to 116 days across sources, and 56% of apply URLs
pointed at a single rate-limited host. Rate limits change, a source gets blocked, a hazard gets
re-fitted. None of that should require a deploy.

### 4.5 · `probe_log` — audit and training data

```sql
CREATE TABLE probe_log (
    id             BIGSERIAL   PRIMARY KEY,
    stable_job_id  TEXT        NOT NULL,
    probed_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    probe_kind     SMALLINT    NOT NULL,
    outcome        SMALLINT    NOT NULL,
    http_status    INTEGER,
    final_url      TEXT,                     -- soft-404 detection needs the post-redirect URL
    latency_ms     INTEGER,
    error          TEXT
) PARTITION BY RANGE (probed_at);
```

**Why keep it.** Three reasons, and the third is the important one:
1. a false close must be traceable to the probe that caused it (P7),
2. per-source latency and block-rate drive the quota settings in `source_policy`,
3. **this is how `λ` stops being an assumption.** Observed open→closed transitions with
   censoring give a fitted hazard per source. Until then `λ` is seeded from historical data and
   is explicitly a guess.

Partitioned by day, 30-day retention. It is append-only and never read on the hot path.

### 4.6 · Deck tables — shown for the seam, not owned by this system

```sql
CREATE TABLE deck_item (
    deck_id    TEXT     NOT NULL,
    job_key    TEXT     NOT NULL,
    rank       SMALLINT NOT NULL,
    is_reserve BOOLEAN  NOT NULL DEFAULT false,
    PRIMARY KEY (deck_id, job_key)
);
```

**Note what is absent: there is no liveness column here.** That absence is the design. It is
the reason R2 costs one write instead of thousands.

**Why `is_reserve`.** A deck stores 13–15 items and shows 10. When the gate removes a closed
job, the next reserve item takes its place. Without the reserve, a removal either leaves a
short deck or forces a re-rank on the read path.

**Adapting to an existing platform.** Where decks already store a frozen copy of the job
document, none of that has to change — `stable_job_id` is already on the row, so it is the
join key, and `job_liveness` sits alongside. No migration, no backfill of historical decks,
and old decks become correct immediately because the gate is applied at read.

### 4.7 · Redis keys

| key | type | purpose |
|---|---|---|
| `closed:v1` | SET of `job_key` | the hot gate — one `SMISMEMBER` per render |
| `live:{job_key}` | HASH `state`, `checked_at` | freshness label for `UNCERTAIN` |
| `quota:{source}` | token bucket | per-source rate limiting across workers |

**Memory, stated honestly.** A Redis SET of 1M 16-character keys is roughly **80–100 MB**
including per-entry overhead — not the few megabytes a naive 8-bytes-per-id estimate suggests.
If that matters, assign integer surrogate ids and use a bitmap or roaring bitmap, which brings
1M entries to a few MB. Starting with the SET is the right call: it is simpler, and 100 MB is
not a problem until it is.

**Versioned key name (`:v1`)** so the set can be rebuilt from Postgres into `closed:v2` and
swapped atomically, rather than mutated in place during a rebuild.

---

## 5 · Flows

### 5.1 · Read path — showing a deck

```
1. fetch deck_item rows for the deck          (13–15 job_keys, existing query)
2. SMISMEMBER closed:v1 <job_key × 15>        (one Redis round trip, ~0.3 ms)
3. drop keys in the closed set
4. take top 10 by rank; promote reserves to fill gaps
5. for any UNCERTAIN key, attach a freshness label from live:{job_key}
```

No network probe. No join. No per-user state. Added latency is one pipelined Redis call.

**If Redis is unavailable**, fall back to a single indexed Postgres read of `job_liveness` —
slower, still correct. The system never fails *open* into showing known-closed jobs, and never
fails *closed* into an empty deck.

### 5.2 · Write path — a job closes

```
1. probe returns CLOSED for a listing
2. UPDATE listing_liveness  (state, evidence, closed_at, confidence)
3. recompute the job_liveness rollup for that job_key   (§4.3 precedence)
4. if the rollup flips to CLOSED:  SADD closed:v1 <job_key>
5. append to probe_log
```

**Step 4 is the whole answer to R2.** One `SADD`. Every user holding that job in any deck —
including decks assembled weeks ago — stops seeing it on their next render. The cost does not
depend on how many users those are.

### 5.3 · Sweeper

```
loop:
  for each source with quota remaining:
     claim a batch of due listings      (SKIP LOCKED, priority order)
     group Tier-A listings by ats_board → one feed fetch per board
     probe Tier-B listings individually, with conditional headers
     write verdicts · recompute rollups · set next_check_at
```

Claim query — no queue infrastructure needed:

```sql
SELECT stable_job_id, apply_url, source, etag, last_modified
FROM listing_liveness
WHERE state <> 1 AND next_check_at < now() AND source = $1
ORDER BY CASE
           WHEN last_checked_at IS NULL THEN impressions      -- no evidence = maximal harm
           ELSE impressions * (1 - exp(-(lambda/86400) * age_seconds))
         END DESC
LIMIT $2
FOR UPDATE SKIP LOCKED;
```

The ordering expression is §7.2's `priority`, computed here rather than read
from a stored column: it depends on `now()`, so there is no value that could
be written once and stay true.

**Why `SKIP LOCKED` and not Celery/SQS.** Many workers can claim disjoint batches safely with
one query against a table that already exists. Adding a broker would add an operational
component without removing one.

### 5.4 · Preflight — the highest-value probe in the system

One synchronous probe when the user presses Apply, and again **before a tailoring session
starts**. If closed: tell the user now, and the same write removes it for everyone (§5.2).

**Why before tailoring, not only on apply.** On a platform whose core workflow is per-job
resume tailoring, the cost of a false-open is not a wasted click — it is a wasted tailoring
session. The probe belongs at the start of the expensive thing, not only at the end.

Volume is small because it is gated by real intent: at a 5% apply rate over 1M impressions
that is 50,000 probes/day ≈ 0.58/s, about 5% of a full sweep.

### 5.5 · Decision — why not verify at board load?

The obvious alternative is to verify a user's 10 jobs when they open the board, instead of
maintaining a sweeper. It is rejected on three independent grounds, any one of which is
sufficient.

**Volume — about 40x.** A board load happens for every user, every session; an apply click
happens on roughly 5% of impressions.

| trigger | probes/day | sustained |
|---|---|---|
| verify-on-view, 2 sessions/user/day | 2,000,000 | 23.1/s |
| preflight, 5% apply rate | 50,000 | 0.58/s |

Worse than the ratio: ~95% of that work is spent on jobs the user scrolls past and never
clicks — and it is spent at the one moment when latency is least affordable.

**Latency — the decisive objection.** Verifying 10 jobs in parallel makes the page wait on the
*slowest* of the ten. That is a max-of-10 order statistic, and the tail dominates:

| single-probe latency | share of board loads with ≥1 probe at least that slow |
|---|---|
| p80 = 0.8 s | 89.3% |
| p95 = 1.5 s | **40.1%** |
| p99 = 3 s | 9.6% |

Against a 300–800 ms board-load budget, 40% of loads would stall past 1.5 s. Timeouts do not
rescue this: a timeout means *the job was not verified*, which was the entire objective. The
three available fallbacks are all bad — block the page, show unverified listings (R1 unmet), or
show-then-remove, which makes jobs vanish under the cursor. One probe on one job behind an
Apply spinner has none of these problems, because the user already expects a transition there.

**Caching collapses the alternative into this design.** "Verify on view, but cache verdicts for
T" is precisely "check each distinct job at most once per T" — which is the sweeper, scheduled
by demand instead of by priority. Demand scheduling is strictly worse: it is traffic-shaped
(evening peaks become probe bursts and 429s, where the sweeper is smooth by construction), and
it discards the popularity signal that §7.2 shows is worth ~2.6x at equal budget.

**The principle underneath.** *When the system learns the truth* and *when the system enforces
it* are different concerns with opposite constraints. Enforcement must be O(1), synchronous and
on every render — the gate. Learning must be rate-limited, asynchronous and smooth — the
sweeper. Preflight is a single targeted learning event, justified because the cost of being
wrong has just spiked. Verify-on-view couples the two, forcing learning to happen at the worst
possible moment: peak volume, zero latency budget, uncontrolled timing.

**What this design actually does.** It *does* verify on view — that is exactly what the gate is.
The difference is what gets queried: a local mirror at ~0.3 ms rather than a third-party host at
~1500 ms. The sweeper's whole job is keeping that mirror fresh. The choice was never
"verify on view or not"; it was "query Redis or query LinkedIn on the render path".

**When verify-on-view would be right.** If the source were local or a fast authoritative API
(<10 ms), or traffic were low enough that volume did not bind. This is already true for Tier-A
sources: the ATS feed sweep builds a local mirror, and checking against it at view time is free.
The objection is not to verifying at view time — it is to putting rate-limited third-party HTTP
on the render path.


### 5.6 · Decision — caching preflight probes

Preflight is a network probe on a rate-limited host, so the instinct is to cache it. Measured,
that instinct is right about the conclusion and wrong about the mechanism.

**A dedicated preflight cache is not worth building.** With a TTL cache on OPEN verdicts:

| TTL | probes/day | saving | staleness added |
|---|---|---|---|
| none | 50,000 | 1.0x | — |
| 60 s | 42,828 | 1.2x | 0.0007% |
| 5 min | 35,728 | 1.4x | 0.0035% |
| 1 h | 24,027 | 2.1x | 0.0417% |

Only 1.2x at a minute. Clicks are spread across too many jobs: even the single hottest job
draws ~4,770 clicks/day, which is 0.055/second. Two users clicking the same job in the same
second has probability ~0.1%, so **request coalescing is cheap insurance, not a win** — worth
adding to bound the tail, not worth designing around.

**The useful cache already exists: `listing_liveness.last_checked_at`.** The question is not
whether to add storage, it is whether preflight should trust a recent stored check. With a
freshness budget `F`:

| `F` | probes/day | saving | worst-case staleness |
|---|---|---|---|
| 0 — always probe | 50,000 | 1.00x | — |
| 5 min | 42,482 | 1.18x | 0.0035% |
| **15 min** | **27,446** | **1.82x** | **0.0104%** |
| 30 min | 21,036 | 2.38x | 0.0208% |

Against a sweeper residual of 0.095%, a 15-minute budget adds roughly a ninth of the error
already present. It is close to free in correctness terms.

**Why it works — an unplanned consequence of §7.2.** The √-rule gives popular jobs short
recheck intervals, and popular jobs are also the ones that get clicked:

| rank | clicks/day | sweeper TTL | P(checked within 15 min) |
|---|---|---|---|
| 1 | 4,770 | 15 min | **100%** |
| 10 | 477 | 16 min | 95% |
| 100 | 48 | 50 min | 30% |
| 20,000 | 0.2 | 11.8 h | 2% |

Sweeper freshness correlates with click demand without anything being added to make it so, so
preflight naturally skips exactly the jobs that generate most of its load.

**The primary benefit is latency, not cost.** When the store says "checked 30 s ago, open",
the Apply link opens immediately instead of waiting ~500 ms. That happens on the *common* case —
hot jobs — while the probe cost is paid only on cold ones. The 1.8x reduction in probes is the
secondary gain.

**The rule is asymmetric by verdict:**

| stored verdict | preflight behaviour | reason |
|---|---|---|
| `CLOSED` | never probe | terminal — and it never reaches preflight, the gate removed it already |
| `OPEN` | probe only if older than `F` | perishable, decays at λ |
| `UNCERTAIN` | **always probe, whatever `F` says** | the one case where the system genuinely does not know; the highest-value probe available |

`F` is set per source class, because the quota it protects differs by orders of magnitude:
Tier A needs no probe at all (the feed sweep maintains an authoritative local mirror),
Tier B can afford a short `F`, Tier C — the rate-limited majority — gets the longest `F`.

**Preflight is a producer, not only a consumer.** Every preflight verdict writes back to
`listing_liveness` and pushes `next_check_at` forward. User clicks therefore keep hot jobs
fresh for free, letting the sweeper redirect its budget to the cold tail — which is precisely
where the √-rule spends least and staleness accumulates most.


---

## 6 · Probe layer

One interface, adapters per source class.

```python
class Probe(Protocol):
    async def check(self, listing: Listing) -> Verdict: ...

@dataclass(frozen=True)
class Verdict:
    state: Liveness          # OPEN | CLOSED | UNCERTAIN
    evidence: ProbeKind      # what decided it
    confidence: float
    observed_at: datetime
    detail: dict             # http status, final_url, validThrough, ...
```

| tier | adapter | cost | authority |
|---|---|---|---|
| **A** | ATS feed — Greenhouse, Lever, Ashby, Workday, Zoho | **one request returns every open req for a board** | absolute: absent from feed = closed |
| **B** | HTTP probe — HEAD, conditional GET, 404/410 | one request; `304` nearly free | strong |
| **B+** | JSON-LD `validThrough`, soft-404 redirect, closed-phrase | same request | strong |
| **C** | survival prior `P(open │ age, source)` | free | weak — orders and labels, **never closes** |

**Soft-404 is the trap that matters most here.** Expired postings on the largest source
redirect to a jobs-collection page and return **HTTP 200**. A checker that trusts status codes
alone will mark the majority of a real corpus as "open" forever. The adapter must compare the
*final* URL after redirects against the canonical job-URL pattern for that source — which is
why `final_url` is a column in `probe_log` and not just a local variable.

**Tier A is batched by `ats_board`, not by job.** This is why `ats_board` is denormalised onto
`listing_liveness`: it turns N probes into one.

---

## 7 · Cost control

### 7.1 · Where the cost actually is

Impressions are not the unit of work; distinct shown jobs are.

| overlap | distinct `D` | daily sweep |
|---|---|---|
| none (worst case) | 1,000,000 | 11.57 req/s |
| weak — 10 users/job | 100,000 | 1.16 req/s |
| cohort-shaped — 50 users/job | 20,000 | **0.23 req/s** |

**Compute and money are not the binding constraint — per-source quota is.** At `D = 100,000`
with 56% of apply URLs on one host, a daily sweep means 56,000 requests/day at that host,
which gets blocked long before the rate itself is a problem. So the goal is not "fewer
requests"; it is *spend the scarce source's quota where it buys the most, and push everything
else onto free channels* (P4, P5).

### 7.2 · The scheduler, derived

Impressions follow a power law — at `D = 20,000`, the top 100 jobs (0.5%) carry about half of
all impressions. A flat recheck interval therefore wastes most of the budget on the tail.

```
minimise   Σ impᵢ · λ · Tᵢ / 2            expected stale impressions
subject to Σ 1 / Tᵢ = B                   probe budget

L       = Σ impᵢ·λ·Tᵢ/2 + μ(Σ 1/Tᵢ − B)
∂L/∂Tᵢ  = impᵢ·λ/2 − μ/Tᵢ² = 0
⇒ Tᵢ    = √( 2μ / (λ·impᵢ) )   ∝  1/√impᵢ
```

**Recheck interval scales with the inverse square root of popularity.** Not flat, not linear.

Implementation:

```
next_check_at = now() + clamp( k_source / sqrt(max(impressions, 1)),
                               min_ttl_s, max_ttl_s )
priority      = impressions × (1 − exp(−λ · age_since_last_check))   # expected harm
```

`k_source` is tuned so that `Σ 1/T` equals the source's budget — solved **through** the
`[min_ttl, max_ttl]` clamps, not scaled and then clamped, which would quietly spend less than
the budget and make every comparison below a comparison at two different budgets.

At equal budget this is **~2.6x fewer stale impressions than a flat TTL**. `make sim`
recomputes the whole of this section from the configuration.

A hand-made tiering — "top 200 hourly, everything else every 72h" — is the obvious intuition,
and it is wrong:

| policy | req/s | stale impressions |
|---|---|---|
| hand-tiered | 0.132 | 1.341% |
| sweep everything daily | 0.232 | 1.000% |
| flat, at the tiering's budget | 0.132 | 1.754% |
| **√-rule, at the tiering's budget** | 0.132 | **0.663%** |

Read all four rows. The tiering loses to the most boring policy there is while spending 43%
less, so that alone is not an equal-budget defeat — at its own budget it does beat flat. The
indictment is the last row: the same money, allocated by the rule, loses half as much. The
reason is the tail. Everything below rank 200 still carries **44%** of impressions, and a
72-hour interval on 44% of impressions swamps whatever the hourly tier saves on the other 56%.

The √-rule is a correction of that intuition, not a refinement of it.

### 7.3 · Impressions are counted for free

Decks are assembled in batches, so the number of decks containing a job is known **at assembly
time**. `impressions` is a by-product of deck assembly — there is no counter on the render
path and no per-impression row anywhere.

This is a direct C1 win: the obvious design (a row or `INCR` per impression) would be 1,000,000
writes per cycle for a number we already know.

---

## 8 · Failure modes

| failure | behaviour | principle |
|---|---|---|
| source returns 429 / 403 | exponential backoff, release quota, listing stays `UNCERTAIN` | P6 — never infer closure from being blocked |
| probe times out | `consecutive_fail++`; after N → `UNCERTAIN`, never `CLOSED` | P3 |
| ambiguous page (200, no signal) | `UNCERTAIN` + label; do not drop | P3 |
| Redis down | fall back to Postgres `job_liveness` read | correctness over latency |
| Postgres down | serve last-known Redis state; sweeper halts | gate must not fail open |
| sweeper falls behind | oldest-verified jobs carry a freshness label; SLO metric fires | P6 |
| survival prior says "probably closed" | ordering and labelling only — **never a close** | P3 |

---

## 9 · What we deliberately do not do

Stating these up front, because each is a reasonable-sounding thing to ask for and each is
wrong for this problem:

- **Do not verify the catalogue.** Only the shown set is verified. An unshown job has zero
  expected harm, so probing it has zero value regardless of how stale it is.
- **Do not write per-impression rows.** §7.3.
- **Do not store liveness on deck rows.** §4.6 — this is what makes R2 expensive.
- **Do not close a job on the survival prior alone.** It is a scheduling input, not evidence.
- **Do not block a render on a network probe.** Verification is asynchronous by construction; the reasoning, and the rejected verify-on-board-load alternative, is in §5.5.
- **Do not filter out employers with a thin footprint.** Unverifiable ≠ closed, and a genuine
  two-person startup is not a dead listing. Label, never exclude.

---

## 10 · Metrics and the honest SLO

| metric | meaning | role |
|---|---|---|
| `stale_impression_rate` | share of impressions showing an already-closed job | **primary** |
| `false_close_rate` | jobs marked closed that were open | **guardrail** — the costly error |
| `verdict_coverage` | share of shown jobs with a non-`UNCERTAIN` verdict | health |
| `quota_utilisation{source}` | budget consumed per source | cost |
| `gate_latency_p99` | read-path overhead | must stay ~1 ms |
| `sweeper_lag_p95` | time past `next_check_at` | capacity signal |

**What can honestly be claimed.** "Not one closed job" cannot be guaranteed — a job can close
one second after it is verified. That is physics, not engineering.

```
E[stale impressions] = Σ impᵢ × λ × Tᵢ / 2
```

At 0.93 req/s with the √-rule this is **≈ 0.095%, about 950 per million** — and on the apply
path, where it actually costs the user something, preflight drives it to effectively zero.

> ⚠️ `λ` (the per-day close hazard) is currently **assumed at 2%/day**. Every figure in §7.2
> and §10 scales with it. It must be fitted from data — historical `listed → closed`
> transitions with open listings treated as censored — before any of these numbers is quoted
> as measured.

---

## 11 · Where this touches Problems 2 and 3

One seam, and it runs in a useful direction.

`D`, the number of distinct jobs that must be verified, is set by how much users' decks
overlap. Tighter cohorts mean a smaller `D`, and the cost of this entire system scales with
`D` — 50x between no overlap and cohort-shaped overlap (§7.1).

**Cohorting is not only a relevance mechanism; it is what makes liveness affordable.**

The reverse holds too: `P(job is actionable)` is the first term of placement probability, so
what this system computes is an input to ranking, not merely a filter in front of it.

---

## 12 · Technology choices

| choice | why | what was rejected and why |
|---|---|---|
| **Postgres** | the scheduler is a priority queue over an indexed table; `SKIP LOCKED` gives safe concurrent claiming | a broker (Celery/SQS) adds an operational component without removing one |
| **Redis** | the gate needs one sub-millisecond set-membership check per render | Postgres on the hot path would add a round trip to every render |
| **Python + asyncio / httpx** | probing is IO-bound; hundreds of concurrent requests on one worker | threads scale worse for this shape |
| **FastAPI** | thin HTTP surface over the gate and preflight | — |
| **No ML on the critical path** | the survival model informs scheduling only; a verdict is always traceable to an observation | a learned classifier deciding closure would make false closes untraceable (P7) |

---
