"""Tier A: parsers against real responses, and the rule about failed feeds.

The fixtures under `fixtures/ats/` are trimmed copies of live responses from
public job boards, so the field names and id types below are observed rather
than assumed. `ashby_board_unlisted.json` is the exception and says so in the
file.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from liveness.domain.enums import Liveness, ProbeKind, SourceClass
from liveness.domain.models import Listing
from liveness.probes.ats import (
    FEEDS,
    AshbyFeed,
    BoardSnapshot,
    GreenhouseFeed,
    LeverFeed,
    snapshot_from_payload,
    sweep_board,
    unreachable_board,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def listing(req_id: str, *, board: str = "acme", source: str = "greenhouse") -> Listing:
    return Listing(
        stable_job_id=f"{source}:{req_id}",
        job_key=f"job-{req_id}",
        source=source,
        source_class=SourceClass.AUTHORITATIVE,
        apply_url=f"https://boards.greenhouse.io/{board}/jobs/{req_id}",
        ats_board=board,
        ats_req_id=req_id,
    )


# --------------------------------------------------------------- parsers


@pytest.mark.parametrize(
    ("feed", "fixture"),
    [
        (GreenhouseFeed(), "greenhouse_board.json"),
        (LeverFeed(), "lever_board.json"),
        (AshbyFeed(), "ashby_board.json"),
    ],
    ids=lambda value: getattr(value, "source", value),
)
def test_each_feed_yields_its_open_requisitions(feed, fixture: str, feed_payload) -> None:
    """Three ATSs, three different response shapes: an object with a `jobs`
    list and integer ids, a bare array with UUID ids, and an object with UUID
    ids plus a listing flag. One interface over all three."""
    ids = feed.open_req_ids(feed_payload(fixture))
    assert len(ids) == 5
    assert all(isinstance(value, str) and value for value in ids)


def test_an_unlisted_ashby_posting_is_not_open(feed_payload) -> None:
    """Found by reading a real response rather than assuming presence was the
    whole story. A posting can be in the feed and not published; treating it
    as open would keep a withdrawn role visible for as long as the ATS kept
    the record."""
    listed = AshbyFeed().open_req_ids(feed_payload("ashby_board.json"))
    with_unlisted = AshbyFeed().open_req_ids(feed_payload("ashby_board_unlisted.json"))
    assert len(with_unlisted) == len(listed) - 1


@pytest.mark.parametrize("feed", [GreenhouseFeed(), AshbyFeed()], ids=lambda f: f.source)
def test_a_payload_of_the_wrong_shape_raises_rather_than_returning_nothing(feed) -> None:
    """An empty set and an unparseable response must not be the same value.

    Returning `set()` here would close every requisition on the board the
    moment an ATS changed its response format — the largest single mistake
    available in this tier, caused by the quietest possible failure.
    """
    with pytest.raises(ValueError):
        feed.open_req_ids({"unexpected": "shape"})
    with pytest.raises(ValueError):
        feed.open_req_ids("not json at all")


def test_feed_urls_are_the_documented_endpoints() -> None:
    assert FEEDS["greenhouse"].url("acme").endswith("/v1/boards/acme/jobs")
    assert "api.lever.co/v0/postings/acme" in FEEDS["lever"].url("acme")
    assert FEEDS["ashby"].url("acme").endswith("/job-board/acme")


# --------------------------------------------------------------- sweeping


def test_a_listing_in_the_feed_is_open_and_one_absent_is_closed(feed_payload) -> None:
    snapshot = snapshot_from_payload(
        GreenhouseFeed(), "acme", feed_payload("greenhouse_board.json"), fetched_at=NOW
    )
    present = sorted(snapshot.open_req_ids)[0]

    results = sweep_board([listing(present), listing("99999999")], snapshot, now=NOW)
    states = {item.stable_job_id: verdict.state for item, verdict in results}

    assert states[f"greenhouse:{present}"] is Liveness.OPEN
    assert states["greenhouse:99999999"] is Liveness.CLOSED
    assert all(verdict.kind is ProbeKind.ATS_FEED for _item, verdict in results)


def test_a_feed_verdict_is_the_only_one_that_claims_certainty(feed_payload) -> None:
    """Warranted: the feed is the employer's own list of what is open, not an
    inference from a page that might not have been updated."""
    snapshot = snapshot_from_payload(
        GreenhouseFeed(), "acme", feed_payload("greenhouse_board.json"), fetched_at=NOW
    )
    _item, verdict = sweep_board([listing("99999999")], snapshot, now=NOW)[0]
    assert verdict.confidence == 1.0


def test_one_request_settles_the_whole_board(feed_payload) -> None:
    """The force multiplier. Fifty listings, one fetch — including listings on
    aggregators we cannot probe and listings never seen before."""
    snapshot = snapshot_from_payload(
        GreenhouseFeed(), "acme", feed_payload("greenhouse_board.json"), fetched_at=NOW
    )
    listings = [listing(f"gone-{i}") for i in range(50)]

    results = sweep_board(listings, snapshot, now=NOW)

    assert len(results) == 50
    assert all(verdict.state is Liveness.CLOSED for _item, verdict in results)


def test_an_empty_board_closes_its_listings(feed_payload) -> None:
    """A company that closed every role is a real state, and the asymmetry
    flips in this tier: §4.2 reopens a closed listing when it reappears in a
    fresh feed, so a wrong closure here repairs itself on the next sweep. It
    is the only place in the system where that is true."""
    snapshot = BoardSnapshot(
        board="acme", source="greenhouse", open_req_ids=frozenset(), fetched_at=NOW
    )
    _item, verdict = sweep_board([listing("1")], snapshot, now=NOW)[0]
    assert verdict.state is Liveness.CLOSED


def test_an_unreachable_board_closes_nothing() -> None:
    """A 404 means the board token is wrong or the company left this ATS; a
    timeout means nothing at all. Neither is a statement about a requisition,
    and closing a whole company's postings on one is the biggest mistake
    available here."""
    results = unreachable_board([listing("1"), listing("2")], "HTTP 404", now=NOW)
    assert all(verdict.state is Liveness.UNCERTAIN for _item, verdict in results)
    assert all(verdict.kind is ProbeKind.NETWORK_ERROR for _item, verdict in results)


def test_the_failure_path_shares_no_code_with_the_success_path() -> None:
    """There is deliberately no argument combination that turns
    `unreachable_board` into a closure: it is a separate function so the
    failure path cannot inherit the success path's conclusions."""
    import inspect

    source = inspect.getsource(unreachable_board)
    assert "Liveness.CLOSED" not in source


def test_a_snapshot_settles_one_board_only() -> None:
    """Mixing boards would mean judging a listing against a list it was never
    on, which closes it."""
    snapshot = BoardSnapshot(
        board="acme", source="greenhouse", open_req_ids=frozenset({"1"}), fetched_at=NOW
    )
    with pytest.raises(ValueError, match="one board only"):
        sweep_board([listing("1", board="globex")], snapshot, now=NOW)


def test_a_listing_without_a_requisition_id_is_closed_not_crashed(feed_payload) -> None:
    """It cannot be matched against the feed, and on an authoritative source
    that is what "not listed" means. `Listing` already refuses to exist without
    a board, so this is the remaining gap and it is small."""
    snapshot = snapshot_from_payload(
        GreenhouseFeed(), "acme", feed_payload("greenhouse_board.json"), fetched_at=NOW
    )
    orphan = Listing(
        stable_job_id="greenhouse:x",
        job_key="job-x",
        source="greenhouse",
        source_class=SourceClass.AUTHORITATIVE,
        apply_url="https://boards.greenhouse.io/acme/jobs/x",
        ats_board="acme",
        ats_req_id=None,
    )
    _item, verdict = sweep_board([orphan], snapshot, now=NOW)[0]
    assert verdict.state is Liveness.CLOSED
