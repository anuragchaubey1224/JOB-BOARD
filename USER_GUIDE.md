# User Guide

How to set this up, run it, and check that it does what it claims.

Five minutes from a clean checkout to a working demonstration.

---

## 1. What you need

| | |
|---|---|
| **Python** | 3.11 or newer |
| **Docker** | running, with `docker compose` |

Nothing else. Postgres and Redis come from `docker compose` on deliberately
non-default ports (`55432`, `56379`), so they cannot collide with anything
already on your machine.

---

## 2. Setup

```bash
make install     # creates .venv and installs the package with dev extras
make up          # starts postgres + redis, waits until both are healthy
```

`make install` uses [`uv`](https://docs.astral.sh/uv/) when it is on your PATH
and falls back to `venv` + `pip` when it is not. Either way the result is a
`.venv` in the project root.

**No `.env` is needed.** Every setting has a working default. `.env.example`
documents all of them and exists to be copied only if you want to override
something; a name that matches no setting makes the process refuse to start
rather than be ignored in silence.

---

## 3. The fastest way to see it work

```bash
make demo
```

One command, from a clean database to a narrated transcript. It needs nothing
running — it starts Postgres and Redis itself if they are not already up.

It prints seven sections:

| | |
|---|---|
| **1 · ingest** | a real delivery payload becomes jobs and listings; duplicates collapse |
| **2 · sweep** | listings are verified, cheapest evidence first; feeds batch per board |
| **3 · the gate** | closed jobs leave the deck, reserves are promoted — one write, every user |
| **4 · preflight** | a click on a job that closed after it was shown, caught synchronously |
| **5 · user reports** | two independent users close a job with no network call at all |
| **6 · hazard fit** | λ re-estimated from the probe log, with the trust guard |
| **7 · over HTTP** | the same state, as `curl` commands you can paste |

**The network is stubbed, and that is deliberate.** The demo must produce the
same transcript on a plane as in an office. For real network behaviour, see
§6 below.

---

## 4. Poking it over HTTP

The demo does **not** tear down. When it finishes, the database and Redis still
hold exactly what you just read:

```bash
make serve        # http://localhost:8000
```

Then open **http://localhost:8000/docs** — Swagger UI, every endpoint with
schemas. The request bodies come pre-filled with ids from the demo, so
*Try it out* works on the first click.

| | |
|---|---|
| `GET /deck/demo-1` | the gated deck — closed jobs gone, reserves promoted |
| `POST /preflight` | a user clicks: verified synchronously, verdict written back |
| `POST /report` | a user says "I cannot apply"; two distinct users close the job |
| `GET /metrics` | the §10 table, live |
| `GET /health` | liveness of the service itself |

### The thing worth demonstrating

```bash
curl localhost:8000/deck/demo-1                   # note which jobs are shown

curl -X POST localhost:8000/report -H "content-type: application/json" \
     -d '{"job_key": "11c8d2d8a447e59c", "user_id": "alice"}'
curl -X POST localhost:8000/report -H "content-type: application/json" \
     -d '{"job_key": "11c8d2d8a447e59c", "user_id": "bob"}'   # -> closed: true

curl localhost:8000/deck/demo-1                   # that job is gone
```

Two users reported it, no probe was made, and the job left **every** deck.
That is the whole invalidation argument in three commands.

### Cache failure, on purpose

```bash
docker exec $(docker ps -qf name=redis) redis-cli FLUSHALL
curl localhost:8000/deck/demo-1
```

The same answer, with `"source": "store"` instead of `"cache"` and `verified`
still `true`. Redis is a faithful copy, never the authority — losing it costs
latency, not correctness.

Run `make demo` again to reset to a known state.

---

## 5. Checking it properly

```bash
make test        # unit tests — runnable with nothing running
make test-int    # integration tests (needs `make up`)
make lint        # style and import order
```

Integration tests use their **own** database (`liveness_test`) and Redis index,
created on first run. They cannot touch what `make demo` and `make serve` use,
so running the suite will never destroy a demo you are about to give.

Three of these tests are worth knowing about:

- `tests/test_architecture.py` enforces the layering by walking the AST. A
  module that imports across a boundary fails the suite, not review.
- `tests/demo/test_demo_over_http.py` asserts the demo's own data is servable
  over HTTP, and that the ids Swagger pre-fills actually resolve.
- `tests/adapters/test_real_corpus.py` runs the adapter over a scrubbed copy
  of a real delivery payload.

---

## 6. Running against the real network

Everything above is hermetic. These talk to real job boards:

```bash
make ingest FILE=examples/delivery.json   # load a delivery
make sweep                                # one real sweep cycle
make metrics                              # the §10 table
make fit-hazard                           # fit lambda from probe_log
make fit-hazard WRITE=1                   # ...and apply it
```

`make sweep` respects every per-source rate limit and daily budget. If a source
rate-limits you, the sweeper stands down for that batch rather than retrying —
you will see it say so.

---

## 7. Seeing the numbers behind the design

```bash
make config   # every tuning value, with its provenance:
              #   MEASURED (from data), CHOSEN (a judgement call),
              #   or ASSUMED (a guess that should be replaced)
make sim      # recompute the scheduler's cost argument from scratch
```

`make sim` is the one to run if you doubt the central claim. It recomputes the
√-rule's saving against a flat-TTL baseline and prints both, so the number in
the README is never taken on trust.

---

## 8. If something goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| `Cannot connect to the Docker daemon` | Docker Desktop is not running | start Docker, then retry |
| `postgres unavailable ... Run make up` | containers not running | `make up` |
| Tests skip instead of running | same | `make up` |
| Port 55432 or 56379 in use | something else grabbed it | stop it, or edit `docker-compose.yml` |
| `/deck/demo-1` returns 404 | no demo has been run against this database | `make demo` |
| Demo data vanished | you ran `docker compose down -v` | `-v` deletes the volume; use `make down` |
| `make serve` port 8000 in use | another server | `.venv/bin/python -m uvicorn liveness.api.app:app --port 8001` |

To start completely over:

```bash
make down && make up && make demo
```

---

## 9. Where to read next

- **`README.md`** — why the system is shaped this way: the asymmetry between
  showing a dead job and hiding a live one, and what follows from it.
- **`architecture.md`** — the full design. Every `§` reference in the code,
  the demo and this guide points here.
- **`make config`** — every number, and whether it was measured or guessed.
- **`src/liveness/demo.py`** — the demo is written to be read, not just run.
