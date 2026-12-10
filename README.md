# Job-posting liveness

**Never show a job that has closed, and when one closes, remove it for everyone — without
spending more on verification than the product can afford.**

100,000 users × 10 jobs each is a million impressions a day, but only ~20,000 *distinct* jobs
behind them. The whole design follows from that number and from one asymmetry: showing a dead
job costs a user a wasted application; hiding a live one costs them the job. Those errors are
not the same size, so the system never has only two answers.

```
make install && make demo
```

That is the whole thing: it starts Postgres and Redis, applies the schema, ingests a delivered
payload, sweeps it, gates a deck, takes a click and two user reports, and prints §10's metrics
with `λ` fitted from what it just observed. The network is stubbed and nothing else is — see
[Running it](#running-it).

---

## What it does

| requirement | how |
|---|---|
| **R1** no closed job is shown | every shown job is verified or explicitly labelled unverified |
| **R2** a close removes it for *everyone* | liveness is keyed on the job, not on the user — one write, zero fan-out |
| **R3** it has to be affordable | the recheck interval is solved against a request budget, not guessed |

### Three states, never two

`OPEN` · `CLOSED` · `UNCERTAIN`.

A page that times out is not a closed job. Collapsing "we could not check" into "closed" is how
a system hides live jobs from the person who needed them, and a boolean has nowhere to put the
difference. `UNCERTAIN` is shown with a freshness label, and it is still applyable: refusing an
application because *we* could not reach a page charges our failure to the user.

### Verify by tier, not uniformly

| tier | what it is | what a check costs | what it proves |
|---|---|---|---|
| **A** authoritative | an ATS board feed (Greenhouse, Lever, Ashby) | one request **per board**, not per job | absence proves closure |
| **B** scrapeable | a direct apply page | one request | 404/410, soft-404, `validThrough` |
| **C** hard | rate-limited or bot-protected — the majority | expensive, often blocked | survival prior + user signals |

In the measured corpus three Greenhouse requisitions sat on one board: **one feed read verifies
all three.** `make demo` prints that line from a real sweep.

### Spend the budget where the harm is

Checking everything equally is the wrong shape, because impressions are not distributed equally
— the top 20% of jobs carry about half of them. Minimising expected stale impressions subject
to a fixed request budget gives

```
    Tᵢ ∝ 1 / √(impressionsᵢ)        clamped to each source's [min_ttl, max_ttl]
```

derived in `architecture.md` §7. `make sim` recomputes the comparison from the current config:

```
  budget req/s      flat      sqrt-rule     gain
       0.2315   1.0000%      0.3777%    2.65x
       0.9300   0.2489%      0.0947%    2.63x
       2.0000   0.1157%      0.0455%    2.55x
```

### The click is the last line of defence

A sweep can only ever be *recently* right. Preflight checks synchronously at the moment of
intent — tiny volume, highest value — and **writes back**, so a user's click pays down the
sweeper's queue instead of duplicating it.

---

## Running it

```bash
make install     # venv + dependencies
make demo        # ← the one command: starts the stores, then runs everything
```

Other entry points, once `make up` has run:

```bash
make test        # the unit suite — no database needed, a few seconds
make test-int    # integration tests against real Postgres + Redis
make serve       # the API on :8000, with /docs
make metrics     # the §10 table
make fit-hazard  # fit λ per source from probe_log
make config      # every tuning number, with its provenance
make sim         # recompute the cost argument above
```

**The demo does not tear down.** When it finishes, the database and Redis still hold exactly
what you just read, and it prints the `curl` commands — with real ids from that run — to poke
it:

```bash
make demo && make serve
curl localhost:8000/deck/demo-1      # the gated deck: closed jobs gone, reserves promoted
curl localhost:8000/metrics          # §10, live
open http://localhost:8000/docs      # every endpoint with schemas
```

The demo and the API gate with the same `jobs_shown`, so the transcript and the HTTP response
agree about every number.

**The demo stubs the network, and that is a decision.** A demo that really probed
`linkedin.com` and three ATS boards would be slow, irreproducible, and rude to hosts that never
agreed to be in anyone's README. Exactly one seam is replaced — `Fetcher.get` — and everything
else is the real system: the real schema, the real adapter, the real scheduler, the real
sweeper claiming with `SKIP LOCKED`, the real rollup, the real Redis-backed gate. `make sweep`
is the one that does talk to the network, and it says so.

---

## Shape

```
  adapters/     a delivered payload → job + listing_liveness
  domain/       pure: states, the rollup precedence, identity. imports nothing of ours
  store/        Postgres + Redis. takes a pool; never reads a DSN
  gate/         the read path: one Redis round trip, ~0.3 ms
  probes/       per-source verification behind one interface
  scheduler/    the budget solve and the √-rule. pure math, no IO
  sweeper/      claims with SKIP LOCKED, spends a token bucket, backs off
  preflight/    the synchronous check at the moment of intent
  metrics/      §10, including fitting λ from observations
  api/          four endpoints, and the only place that opens a connection
```

Dependencies point inward, and that is a test rather than a convention:
`tests/test_architecture.py` walks the AST of every module and fails the build on a violation.
It is why `domain` and `scheduler` are testable with nothing running, and why the whole unit
suite finishes in about five seconds.

---

## What is deliberately not here

| not built | why |
|---|---|
| per-user liveness state | the point is zero fan-out — R2 must cost one write |
| a message broker | Postgres `SKIP LOCKED` already is the queue |
| a learned closure classifier | a close must trace to an observation, or a false close is untraceable |
| full entity resolution | normalised triple plus a prefix resolver; the gap is stated |
| `false_close_rate` on the dashboard | **it is the guardrail metric and it is absent.** Measuring it needs ground truth about jobs we declared closed, which nobody has. A zero there would be a dashboard claiming the dangerous error never happens, on no evidence at all |

---

## Honesty about the numbers

Every tuning figure is tagged `MEASURED`, `CHOSEN` or `ASSUMED`, and `make config` prints the
tags. The one that matters most is `λ`, the per-day close hazard: every stale-impression figure
quoted above is linear in it, and it is seeded at 2%/day.

`make fit-hazard` replaces the assumption with an estimate — occurrences over censored
exposure, per source, from `probe_log` — and **refuses to write a fit below ten observed
closures**, because below that the estimate is noise and noise written into `source_policy`
reshapes the entire schedule. It also refuses to blend a weak fit with the seed: a blended
number is neither measured nor declared, and the provenance of every figure here is supposed to
be legible.

The design document is `architecture.md`. Where this README and that document disagree, the
tests are the tie-breaker.
