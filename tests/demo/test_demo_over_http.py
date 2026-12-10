"""After `make demo`, the API must serve the state the demo just produced.

**The gap this file exists for.** The demo built its deck in memory and handed
it straight to the gate. That was enough to print a transcript, and it left
`GET /deck/demo-1` returning 404 against the demo's own database — so the one
endpoint that shows R2 working was the one you could not show. A demo whose
headline claim 404s over HTTP is worse than no demo.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from liveness.api.app import create_app
from liveness.api.runtime import Runtime, Tuning
from liveness.demo import DECK_ID, run
from liveness.gate.gate import LivenessGate
from liveness.preflight.service import PreflightService
from liveness.probes.http import HttpxFetcher
from liveness.store.redis_cache import RedisLivenessCache
from liveness.store.writer import LivenessWriter

pytestmark = pytest.mark.integration


@pytest.fixture
async def api(settings, store, pool, redis_client):
    """An app over the live stores, built after the demo has run."""
    await run(settings)

    import httpx

    cache = RedisLivenessCache(redis_client)
    writer = LivenessWriter(store, cache)
    tuning = Tuning()
    await tuning.refresh(store)
    client = httpx.AsyncClient()
    runtime = Runtime(
        settings=settings,
        store=store,
        cache=cache,
        writer=writer,
        gate=LivenessGate(cache, store, jobs_shown=settings.scale.jobs_shown),
        preflight=PreflightService(
            store, writer, HttpxFetcher(client), k_for=tuning.k_for, policies=tuning.policy_for
        ),
        tuning=tuning,
    )
    app = create_app(runtime=runtime)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://liveness.test") as c:
        yield c
    await client.aclose()


async def test_the_demo_deck_is_servable_over_http(api) -> None:
    """The regression. This was a 404."""
    response = await api.get(f"/deck/{DECK_ID}")
    assert response.status_code == 200, "make demo must leave a deck the API can serve"
    assert response.json()["items"]


async def test_the_api_and_the_demo_agree_on_the_deck(api, settings) -> None:
    """Both gate with `settings.scale.jobs_shown`.

    They used to disagree — the demo hardcoded 5 while the API read 10 from
    config — so the transcript said `short: 0` and `curl` said `short: 5` for
    the same database. In front of a founder that discrepancy costs ten
    minutes and the benefit of the doubt.
    """
    deck = (await api.get(f"/deck/{DECK_ID}")).json()
    assert len(deck["items"]) == settings.scale.jobs_shown
    assert deck["short"] == 0, "the reserve should cover the demo's closures"


async def test_the_deck_the_api_serves_is_already_gated(api) -> None:
    """Closed jobs are gone and reserves promoted, before anything is rendered."""
    deck = (await api.get(f"/deck/{DECK_ID}")).json()
    assert deck["removed"], "the demo closes jobs; the deck must show them removed"
    assert any(item["promoted"] for item in deck["items"])
    assert deck["verified"] is True
    assert deck["source"] in {"cache", "store"}


async def test_metrics_reports_the_demo_run(api) -> None:
    body = (await api.get("/metrics")).json()
    assert body["jobs_total"] > 0
    assert body["expected_stale_impression_rate"] > 0.0, (
        "the demo seeds a Zipf workload; a zero here means it did not"
    )
    assert body["verdicts_by_rule"], "verdict provenance should be populated"
    assert "false_close_rate" not in body


async def test_a_report_through_the_api_changes_the_demo_deck(api) -> None:
    """R2 end to end over HTTP: two users report a job that is on the deck,
    and the next deck read no longer has it — with no probe and no per-user
    write."""
    before = (await api.get(f"/deck/{DECK_ID}")).json()
    target = next(i["job_key"] for i in before["items"] if not i["promoted"])

    await api.post("/report", json={"job_key": target, "user_id": "u1"})
    body = (await api.post("/report", json={"job_key": target, "user_id": "u2"})).json()
    assert (body["reports"], body["closed"]) == (2, True)

    after = (await api.get(f"/deck/{DECK_ID}")).json()
    assert target not in [i["job_key"] for i in after["items"]]
    assert target in after["removed"]


async def test_the_transcript_prints_ids_that_actually_resolve(settings, api) -> None:
    """Section 7 prints curl commands with real ids. If they were stale or
    invented, the first thing anyone tries would fail."""
    transcript = await run(settings)
    line = next(ln for ln in transcript if "stable_job_id" in ln)
    stable_job_id = line.split('"stable_job_id": "')[1].split('"')[0]

    response = await api.post("/preflight", json={"stable_job_id": stable_job_id})
    assert response.status_code == 200, f"{stable_job_id} from the transcript does not resolve"


async def test_the_openapi_examples_resolve(api) -> None:
    """The ids Swagger UI pre-fills must work against a demo database.

    They are hardcoded in `schemas.py` so that "Try it out" works on the first
    click. Hardcoded ids rot; this is the test that makes them rot loudly
    instead of in front of an audience.
    """
    spec = (await api.get("/openapi.json")).json()
    schema = spec["components"]["schemas"]
    stable_job_id = schema["PreflightIn"]["properties"]["stable_job_id"]["examples"][0]
    job_key = schema["ReportIn"]["properties"]["job_key"]["examples"][0]

    preflight = await api.post("/preflight", json={"stable_job_id": stable_job_id})
    assert preflight.status_code == 200, f"{stable_job_id} does not resolve"

    report = await api.post("/report", json={"job_key": job_key, "user_id": "u"})
    assert report.status_code == 200, f"{job_key} does not resolve"

    # The path parameter too. `demo.py` cannot import `api` — the layering
    # test forbids it — so the deck id is spelled in both places. This is
    # what stops the two drifting apart.
    param = next(
        p for p in spec["paths"]["/deck/{deck_id}"]["get"]["parameters"] if p["name"] == "deck_id"
    )
    deck_id = param.get("example") or param["schema"].get("example")
    assert deck_id == DECK_ID, f"Swagger pre-fills {deck_id!r}, the demo builds {DECK_ID!r}"
    assert (await api.get(f"/deck/{deck_id}")).status_code == 200


async def test_the_state_counts_account_for_every_job(api) -> None:
    """`jobs_by_state` must sum to `jobs_total`.

    It did not. A job whose listings were never probed has no `job_liveness`
    row, and the counts only looked at rows that existed — so six never-probed
    jobs appeared in `jobs_total` and in no bucket. The totals disagreed, and
    they disagreed by *understating uncertainty*, which is the one direction
    this system must never round in its own favour.
    """
    body = (await api.get("/metrics")).json()
    by_state = body["jobs_by_state"]
    assert sum(by_state.values()) == body["jobs_total"], (
        f"{body['jobs_total']} jobs but the buckets hold {sum(by_state.values())}"
    )


async def test_a_job_that_was_never_probed_counts_as_uncertain(api, pool) -> None:
    """Not merely unaccounted for: UNCERTAIN is what no evidence means."""
    never_probed = await pool.fetchval(
        "SELECT count(*) FROM job j LEFT JOIN job_liveness jl USING (job_key) "
        "WHERE jl.job_key IS NULL"
    )
    if not never_probed:
        pytest.skip("this demo run probed everything; nothing to assert")

    body = (await api.get("/metrics")).json()
    assert body["jobs_by_state"]["uncertain"] >= never_probed
