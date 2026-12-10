"""The demo, asserted on.

A README that claims something is the easiest kind of documentation to let
rot. These tests run the same function `make demo` runs and check the claims
it prints — so the README stays true because the build says so, not because
somebody remembered to re-read it.
"""

from __future__ import annotations

import re

import pytest

from liveness.demo import DELIVERY, SCRIPT, ScriptedHosts, run

pytestmark = pytest.mark.integration


@pytest.fixture
async def transcript(settings) -> list[str]:
    return await run(settings)


def find(lines: list[str], needle: str) -> str:
    for line in lines:
        if needle in line:
            return line
    raise AssertionError(f"no line containing {needle!r}")


async def test_the_demo_runs_the_whole_pipeline(transcript) -> None:
    for heading in (
        "1 · ingest",
        "2 · sweep",
        "3 · the gate",
        "4 · preflight",
        "5 · user reports",
        "6 · metrics",
    ):
        find(transcript, heading)


async def test_it_can_be_run_twice_and_say_the_same_thing(settings) -> None:
    """A demo that only works on an empty database is a demo nobody can run
    twice, which in practice means nobody runs it at all."""
    first = await run(settings)
    second = await run(settings)
    assert find(first, "listings  ->") == find(second, "listings  ->")
    assert find(first, "Tier-A listings cost") == find(second, "Tier-A listings cost")


# --------------------------------------------------------------- the claims


async def test_the_duplicate_pair_collapses(transcript) -> None:
    """One employer, two spellings, two sources — one job_key. Asserted as a
    relationship rather than a literal count, so growing the demo payload does
    not break a test about identity."""
    line = find(transcript, "listings  ->")
    listings, jobs = (int(n) for n in re.findall(r"(\d+) listings  ->  (\d+) jobs", line)[0])
    assert listings > jobs, "nothing collapsed"
    assert f"({listings - jobs} collapsed as duplicates)" in line


async def test_tier_a_costs_one_request_per_board_not_per_listing(transcript) -> None:
    """§6's claim, and the reason 8.5% of listings are nearly free to keep
    fresh. Three Northwind requisitions, one feed read."""
    line = find(transcript, "Tier-A listings cost")
    tier_a, reads = (int(n) for n in re.findall(r"(\d+) Tier-A listings cost (\d+)", line)[0])
    assert reads < tier_a, "a feed read per listing is not batching"
    assert "all 3 Northwind requisitions came from one call" in find(
        transcript, "Northwind requisitions"
    )


async def test_absence_from_a_feed_closes_a_listing(transcript) -> None:
    """The Greenhouse board lists two of the three requisitions we hold, so
    the third is closed by absence — the only evidence that proves closure."""
    line = find(transcript, "verdicts written")
    assert int(re.search(r"closed: (\d+)", line).group(1)) >= 1


async def test_the_sweep_verifies_more_listings_than_it_makes_requests(
    transcript,
) -> None:
    """The whole cost argument in one line."""
    line = find(transcript, "HTTP requests verified")
    parts = line.split()
    requests, listings = int(parts[0]), int(parts[4])
    assert requests < listings


async def test_a_click_removes_the_job_from_the_deck(transcript) -> None:
    """R2, visible: the clicked job is in the deck before and gone after, and
    a reserve took its place."""
    from liveness.config import load_settings

    shown = load_settings().scale.jobs_shown
    before = find(transcript, "ranked by impressions")
    after = find(transcript, "promoted from reserve — *")
    assert f"->  {shown} shown" in before, (
        "the demo must gate with the same jobs_shown the API is configured for, "
        "or `make demo` and `curl /deck/demo-1` disagree about `short`"
    )
    promoted = int(re.search(r"(\d+) promoted from reserve", after).group(1))
    assert promoted >= 1


async def test_preflight_catches_a_job_that_died_after_the_sweep(transcript) -> None:
    line = find(transcript, "a user clicks it")
    assert "state=CLOSED" in line
    assert "applyable=False" in line
    assert "probed=True" in line


async def test_two_reports_close_a_job_with_no_network_at_all(transcript) -> None:
    """§4.3 rule 2. The cheapest evidence in the system, and the only kind
    that comes from somebody who actually tried."""
    line = find(transcript, "reports=2")
    assert "closed=True" in line
    assert "HTTP requests used: 0" in line


async def test_the_primary_metric_is_not_a_vacuous_zero(transcript) -> None:
    """`stale_impression_rate` is impression-weighted, so with every listing
    at zero impressions it reads 0.000000 and means nothing. The demo seeds
    the same Zipf curve the cost model uses."""
    line = find(transcript, "expected stale-impression rate")
    rate = float(line.split(":")[1].split()[0])
    assert 0.0 < rate < 0.01


async def test_the_guardrail_metric_is_absent_and_says_why(transcript) -> None:
    assert not any("false_close_rate:" in line for line in transcript)
    assert "nobody has" in find(transcript, "which nobody has")


async def test_the_hazard_fit_runs_and_refuses_to_write_noise(transcript) -> None:
    """One demo cycle cannot produce ten closures per source, so every row
    keeps its seed. That is the correct outcome: the arithmetic is exercised
    and the verdict is honest."""
    assert "λ, the per-day close hazard" in find(transcript, "close hazard")
    assert any("keep seed" in line for line in transcript)
    assert not any("USE FIT" in line for line in transcript)


async def test_the_fit_explains_what_its_exposure_window_excludes(transcript) -> None:
    assert "left truncation" in find(transcript, "left truncation")
    assert "censoring means" in find(transcript, "censoring means")


# --------------------------------------------------------------- the stub


async def test_the_demo_touches_no_real_host() -> None:
    """The network is the one seam replaced, and nothing else. A demo that
    really probed linkedin.com and three ATS boards would be slow,
    non-reproducible, and rude to hosts that never agreed to be in anyone's
    README.
    """
    hosts = ScriptedHosts()
    for url in SCRIPT:
        assert (await hosts.get(url)).status == 200
    unknown = await hosts.get("https://anything.invalid/x")
    assert unknown.status == 200
    assert "Apply" in unknown.text


async def test_the_delivery_file_ships_with_the_repo() -> None:
    assert DELIVERY.exists(), f"{DELIVERY} is what `make demo` reads"
