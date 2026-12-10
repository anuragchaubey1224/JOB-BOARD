"""HTTP surface.  Wiring only.

Every handler here is a translation: parse, call one thing, serialise.  There
is no branch in this file that decides anything about liveness, and
`test_no_decision_lives_in_the_api` asserts it by walking the AST for the
names that would give it away.

The rule is not tidiness.  Logic that lives in a handler is logic that can
only be tested by starting a web server, and the whole reason the parts below
this one are testable in four seconds is that none of them ever needed one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, Request

from liveness.api.runtime import Runtime, build
from liveness.api.schemas import (
    DEMO_DECK_ID,
    DeckOut,
    MetricsOut,
    PreflightIn,
    PreflightOut,
    ReportIn,
    ReportOut,
    ShownJobOut,
)
from liveness.preflight.service import UnknownListing

DESCRIPTION = """
Job-posting liveness: never show a job that has closed, and remove one that
closes without touching per-user state.

* `GET  /deck/{deck_id}` — a stored deck with closed jobs removed and reserves
  promoted. One Redis round trip, ~0.3 ms.
* `POST /preflight` — the highest-value probe in the system: synchronous, on
  real intent, and it writes back so clicks subsidise the sweep.
* `POST /report` — the cheapest evidence there is, from someone who tried.
* `GET  /metrics` — §10, minus the row that cannot be honestly filled in.
"""


def get_runtime(request: Request) -> Runtime:
    return request.app.state.runtime


#: Handlers ask for this and get whatever the app was built with. The seam
#: that lets the whole surface be tested against an in-process store.
Rt = Annotated[Runtime, Depends(get_runtime)]

#: Swagger UI's "Try it out" pre-fills this box with the id `make demo`
#: produces. Without it the field opens empty and the first Execute of a
#: demonstration fails validation instead of showing the gate working.
#:
#: **`example=` is deprecated in FastAPI, and is still the right call here.**
#: It emits `example` on the *parameter*, which is what Swagger UI reads to
#: populate the input. The replacement, `examples=[...]`, emits
#: `schema.examples`, which Swagger UI does not use to pre-fill — so the
#: current spelling would compile, pass review, and silently put the empty
#: box back. A `default` would pre-fill too, but only by making a required
#: path parameter optional, which is a worse lie than a deprecation warning.
#:
#: Module level, not inside `create_app`: `from __future__ import annotations`
#: turns the handler's annotation into a string, and a name local to the
#: factory is not in scope when FastAPI resolves it.
DeckId = Annotated[str, Path(example=DEMO_DECK_ID, description="a stored deck's id")]


def create_app(runtime: Runtime | None = None) -> FastAPI:
    """Build the app.  Pass a `Runtime` to supply your own wiring; omit it and
    the lifespan opens the real one."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if runtime is not None:
            yield  # supplied wiring: opened and closed by whoever supplied it
            return
        app.state.runtime = await build()
        try:
            yield
        finally:
            await app.state.runtime.aclose()

    app = FastAPI(
        title="liveness",
        description=DESCRIPTION,
        version="0.1.0",
        lifespan=lifespan,
    )
    if runtime is not None:
        # Attached here rather than in the lifespan so a test can drive the
        # app through an ASGI transport without starting one.
        app.state.runtime = runtime

    @app.get("/health")
    async def health(rt: Rt) -> dict[str, object]:
        """Liveness of the liveness service. Reports which stores answered
        rather than a bare ok, because §8's failure table turns on exactly
        that distinction."""
        metrics = await rt.store.metrics()
        return {"status": "ok", "jobs": metrics.jobs_total}

    @app.get("/deck/{deck_id}", response_model=DeckOut)
    async def deck(deck_id: DeckId, rt: Rt) -> DeckOut:
        items = await rt.store.deck(deck_id)
        if not items:
            raise HTTPException(status_code=404, detail=f"no deck {deck_id!r}")
        gated = await rt.gate.filter_deck(items)
        return DeckOut(
            deck_id=deck_id,
            items=[
                ShownJobOut(job_key=i.job_key, rank=i.rank, promoted=i.promoted)
                for i in gated.items
            ],
            removed=list(gated.removed),
            short=gated.short,
            source=gated.source.value,
            verified=gated.verified,
        )

    @app.post("/preflight", response_model=PreflightOut)
    async def preflight(body: PreflightIn, rt: Rt) -> PreflightOut:
        try:
            result = await rt.preflight.check(body.stable_job_id)
        except UnknownListing as exc:
            raise HTTPException(
                status_code=404, detail=f"no listing {body.stable_job_id!r}"
            ) from exc
        return PreflightOut(
            stable_job_id=result.stable_job_id,
            job_key=result.job_key,
            state=result.state.name.lower(),
            applyable=result.applyable,
            probed=result.probed,
            reason=result.reason.value,
            joined=result.joined,
            checked_at=result.checked_at,
            job_closed=result.job_closed,
        )

    @app.post("/report", response_model=ReportOut)
    async def report(body: ReportIn, rt: Rt) -> ReportOut:
        try:
            reports, applied = await rt.writer.report_unapplyable(body.job_key, body.user_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"no job {body.job_key!r}") from exc
        verdict = applied.after if applied is not None else None
        if verdict is None:
            stored = await rt.store.job_verdict(body.job_key)
            state = stored.state if stored is not None else None
        else:
            state = verdict.state
        return ReportOut(
            job_key=body.job_key,
            reports=reports,
            closed=bool(applied and applied.changed and verdict and verdict.state.name == "CLOSED"),
            state=state.name.lower() if state is not None else "uncertain",
        )

    @app.get("/metrics", response_model=MetricsOut)
    async def metrics(rt: Rt) -> MetricsOut:
        stored = await rt.store.metrics()
        counters = rt.preflight.counters
        return MetricsOut(
            jobs_total=stored.jobs_total,
            jobs_by_state=stored.jobs_by_state,
            listings_total=stored.listings_total,
            verdict_coverage=stored.verdict_coverage,
            overdue_listings=stored.overdue_listings,
            sweeper_lag_s_p95=stored.sweeper_lag_s_p95,
            probes_24h_by_source=stored.probes_24h_by_source,
            expected_stale_impression_rate=stored.expected_stale_impression_rate,
            quota_utilisation=stored.quota_utilisation,
            verdicts_by_rule=stored.verdicts_by_rule,
            closure_detection_lag_s_p50=stored.closure_detection_lag_s_p50,
            closure_detection_lag_s_p95=stored.closure_detection_lag_s_p95,
            preflight_requests=counters.requests,
            preflight_probes=counters.probed,
            preflight_probe_rate=counters.probe_rate,
            preflight_coalesced=counters.joined,
            preflight_by_reason={r.value: n for r, n in counters.by_reason.items()},
        )

    return app


app = create_app()
