"""The HTTP surface. Thin by design, and tested for that as much as for behaviour."""

from __future__ import annotations

import ast
import pathlib

import pytest
from tests.doubles import claim, ok

from liveness.domain.models import DeckItem
from liveness.probes.http import FetchFailed, Response


def seed_deck(fake_store, n: int = 5, *, reserves: int = 2) -> None:
    claims = [claim(i) for i in range(1, n + 1)]
    fake_store._all.extend(claims)
    fake_store.known_jobs.update(c.listing.job_key for c in claims)
    fake_store.decks["deck-1"] = [
        DeckItem(job_key=c.listing.job_key, rank=i, is_reserve=i >= n - reserves)
        for i, c in enumerate(claims)
    ]


# --------------------------------------------------------------- deck


async def test_a_deck_comes_back_gated(client, fake_store, close_job) -> None:
    seed_deck(fake_store)
    await close_job("jobkey0000000002")

    body = (await client.get("/deck/deck-1")).json()

    assert [i["job_key"] for i in body["items"]] == [
        "jobkey0000000001",
        "jobkey0000000003",
        "jobkey0000000004",
    ]
    assert body["removed"] == ["jobkey0000000002"]
    assert body["verified"] is True


async def test_a_promoted_reserve_is_labelled_as_one(client, fake_store, close_job) -> None:
    """So the caller can tell a deck that needed repairing from one that did
    not — §4.6's reserves are what stop a removal leaving a short deck."""
    seed_deck(fake_store)
    await close_job("jobkey0000000001")

    body = (await client.get("/deck/deck-1")).json()

    assert any(item["promoted"] for item in body["items"])


async def test_an_unknown_deck_is_a_404_not_an_empty_deck(client) -> None:
    """An empty list would read as "we have nothing for you", which is a
    product statement. A missing deck is a different fact."""
    assert (await client.get("/deck/nobody")).status_code == 404


async def test_the_response_says_whether_liveness_was_actually_checked(client, fake_store) -> None:
    """`verified` is the field that makes an honest board possible. It is in
    the response rather than only in a log because the only place the
    distinction can be acted on is the thing rendering the page."""
    seed_deck(fake_store)
    body = (await client.get("/deck/deck-1")).json()
    assert body["verified"] is True
    assert body["source"] in {"cache", "store"}


# --------------------------------------------------------------- preflight


async def test_preflight_probes_and_reports(client, fake_store, fetcher) -> None:
    c = claim(1)
    fake_store._all.append(c)
    fake_store.known_jobs.add(c.listing.job_key)
    fetcher.script(c.listing.apply_url, ok(c.listing.apply_url))

    body = (await client.post("/preflight", json={"stable_job_id": "linkedin:1"})).json()

    assert body["state"] == "open"
    assert body["applyable"] is True
    assert body["probed"] is True


async def test_a_dead_link_is_reported_as_unapplyable(client, fake_store, fetcher) -> None:
    c = claim(1)
    fake_store._all.append(c)
    fake_store.known_jobs.add(c.listing.job_key)
    fetcher.script(c.listing.apply_url, Response(status=404, final_url="x", text=""))

    body = (await client.post("/preflight", json={"stable_job_id": "linkedin:1"})).json()

    assert body["state"] == "closed"
    assert body["applyable"] is False
    assert body["job_closed"] is True


async def test_an_unreachable_page_does_not_block_the_application(
    client, fake_store, fetcher
) -> None:
    """A 200 with `applyable: true` on an UNCERTAIN state. Refusing here would
    charge the system's failure to the user; the caller is given the state so
    it can warn instead."""
    c = claim(1)
    fake_store._all.append(c)
    fake_store.known_jobs.add(c.listing.job_key)
    fetcher.script(c.listing.apply_url, FetchFailed("timeout"))

    response = await client.post("/preflight", json={"stable_job_id": "linkedin:1"})
    body = response.json()

    assert response.status_code == 200
    assert body["state"] == "uncertain"
    assert body["applyable"] is True


async def test_preflight_on_an_unknown_listing_is_a_404(client) -> None:
    response = await client.post("/preflight", json={"stable_job_id": "nope:1"})
    assert response.status_code == 404


async def test_a_malformed_body_is_rejected_before_anything_is_touched(client, fetcher) -> None:
    response = await client.post("/preflight", json={"wrong": "field"})
    assert response.status_code == 422
    assert fetcher.urls == []


# --------------------------------------------------------------- report


async def test_one_report_records_without_closing(client, fake_store) -> None:
    c = claim(1)
    fake_store._all.append(c)
    fake_store.known_jobs.add(c.listing.job_key)

    body = (
        await client.post("/report", json={"job_key": c.listing.job_key, "user_id": "u1"})
    ).json()

    assert body["reports"] == 1
    assert body["closed"] is False


async def test_the_same_person_reporting_twice_is_one_report(client, fake_store) -> None:
    c = claim(1)
    fake_store._all.append(c)
    fake_store.known_jobs.add(c.listing.job_key)
    payload = {"job_key": c.listing.job_key, "user_id": "u1"}

    await client.post("/report", json=payload)
    body = (await client.post("/report", json=payload)).json()

    assert body["reports"] == 1
    assert body["closed"] is False


async def test_two_people_close_the_job_with_no_probe(client, fake_store, fetcher) -> None:
    """§4.3 rule 2 through the API. The cheapest evidence in the system, and
    the only kind that comes from somebody who actually tried to apply."""
    c = claim(1)
    fake_store._all.append(c)
    fake_store.known_jobs.add(c.listing.job_key)

    await client.post("/report", json={"job_key": c.listing.job_key, "user_id": "u1"})
    body = (
        await client.post("/report", json={"job_key": c.listing.job_key, "user_id": "u2"})
    ).json()

    assert body["reports"] == 2
    assert body["closed"] is True
    assert body["state"] == "closed"
    assert fetcher.urls == []


async def test_a_report_on_an_unknown_job_is_a_404(client) -> None:
    response = await client.post("/report", json={"job_key": "nope", "user_id": "u1"})
    assert response.status_code == 404


# --------------------------------------------------------------- metrics


async def test_metrics_reports_what_can_be_measured(client, fake_store, fetcher) -> None:
    c = claim(1)
    fake_store._all.append(c)
    fake_store.known_jobs.add(c.listing.job_key)
    fetcher.script(c.listing.apply_url, ok(c.listing.apply_url))
    await client.post("/preflight", json={"stable_job_id": "linkedin:1"})

    body = (await client.get("/metrics")).json()

    assert body["preflight_requests"] == 1
    assert body["preflight_probes"] == 1
    assert body["preflight_probe_rate"] == 1.0
    assert body["preflight_by_reason"] == {"uncertain": 1}
    assert body["expected_stale_impression_rate"] == pytest.approx(0.00095)


async def test_metrics_does_not_report_a_false_close_rate(client) -> None:
    """§10 names it the guardrail metric and it is **absent**.

    Measuring it needs ground truth about jobs we declared closed, which is
    exactly what nobody has. Reporting a zero there would be worse than
    reporting nothing — it would be a dashboard saying the dangerous error
    never happens, on no evidence at all.
    """
    body = (await client.get("/metrics")).json()
    assert "false_close_rate" not in body


async def test_health_answers_from_the_store_not_from_a_constant(client) -> None:
    """A health check that cannot fail is not a health check. This one reads
    the database, so a broken connection shows up as a 500 rather than an
    'ok'."""
    body = (await client.get("/health")).json()
    assert body["status"] == "ok"
    assert "jobs" in body


# --------------------------------------------------------------- the shape rule


def test_no_decision_lives_in_the_api() -> None:
    """**The rule Part 8 is defined by.**

    Logic in a handler is logic that can only be tested by starting a web
    server. The reason the 400-odd tests below this part run in five seconds
    is that none of them ever needed one — and that stays true only if this
    file keeps translating rather than deciding.

    Checked by walking the AST for the names that would give it away: the
    liveness states, the rollup, the probe layer, the clamps. A handler may
    *serialise* a `Liveness`, so what is banned is importing the vocabulary of
    a decision, not mentioning a field.
    """
    source = pathlib.Path("src/liveness/api/app.py").read_text()
    tree = ast.parse(source)

    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    forbidden = {
        "Liveness",
        "ProbeKind",
        "roll_up",
        "should_probe",
        "HttpProbe",
        "ttl_seconds",
        "solve_k",
        "interval_after_probe",
        "sweep_board",
    }
    assert not (imported & forbidden), imported & forbidden


def test_the_handlers_stay_short_enough_to_read() -> None:
    """A proxy for the rule above that catches it creeping back one line at a
    time. Fifteen statements is generous for parse-call-serialise."""
    tree = ast.parse(pathlib.Path("src/liveness/api/app.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef):
            assert len(node.body) <= 15, f"{node.name} is doing too much"


def test_only_the_composition_root_opens_a_connection() -> None:
    """Every other module takes its collaborators as arguments.

    That is not a style preference — it is the reason the rest of the suite
    needs no Docker, and it holds only while the set of modules that know
    where a connection comes from stays this small and stays named.

    Two kinds are exempt, and only two:

    * **entry points** — `api/runtime.py`, `__main__.py` and `demo.py`. A
      process has to start somewhere, and these are the somewheres. There are
      three because the API, the CLI and the demo are three processes; the
      first two being separate is itself deliberate, since a slow probe must
      not occupy a worker a user's Apply click needs.
    * **driver adapters** — `store/pg.py` and `store/redis_cache.py`, each of
      which exposes one small `connect`-shaped function *for an entry point to
      call*. The entry point still decides; the adapter just knows the dialect.

    Anything else reaching for a connection means a module has started
    deciding where its own dependencies come from, and the next test that
    touches it will need a database.
    """
    entry_points = {"runtime.py", "__main__.py", "demo.py"}
    driver_adapters = {"pg.py", "redis_cache.py"}
    openers = {"connect", "create_pool", "from_url", "AsyncClient"}

    offenders = []
    for path in pathlib.Path("src/liveness").rglob("*.py"):
        if path.name in entry_points | driver_adapters:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if name in openers:
                    offenders.append(f"{path.name}:{node.lineno} {name}")
    assert offenders == [], offenders


def test_the_rule_above_would_actually_catch_something() -> None:
    """A guard against the guard going vacuous.

    The test above passes partly because of an exemption list, and an
    exemption list that quietly grew to cover everything would still pass.
    So: the exempt modules must really be the ones opening connections.
    """
    found = set()
    for name in ("api/runtime.py", "demo.py", "store/pg.py", "store/redis_cache.py"):
        source = pathlib.Path("src/liveness") / name
        for node in ast.walk(ast.parse(source.read_text())):
            if isinstance(node, ast.Call):
                called = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
                if called in {"connect", "create_pool", "from_url", "AsyncClient"}:
                    found.add(name)
    assert found == {
        "api/runtime.py",
        "demo.py",
        "store/pg.py",
        "store/redis_cache.py",
    }
