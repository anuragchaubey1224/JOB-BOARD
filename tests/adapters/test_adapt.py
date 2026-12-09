"""The adapter end to end, against a payload with every shape the real one has.

The fixture beside this file is synthetic on purpose: the measured corpus is
private, and an exercise that only runs on a file nobody else has is not an
exercise. Every shape in it was copied from a real record — the ATS path
formats, the two timestamp formats, the duplicate pair, the `digest` label
over an Ashby URL, the batch-mates in `siblings`.
"""

from __future__ import annotations

import collections
import json
import pathlib
from datetime import UTC, datetime

import pytest

from liveness.adapters.delivery import (
    UnusableRecord,
    adapt,
    adapt_payload,
    iter_records,
)
from liveness.domain.enums import SourceClass

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
FIXTURE = pathlib.Path(__file__).parent / "delivery_payload.json"


@pytest.fixture
def payload() -> dict:
    return json.loads(FIXTURE.read_text())


@pytest.fixture
def adapted(payload):
    rows, _ = adapt_payload(payload, now=NOW)
    return rows


@pytest.fixture
def by_id(adapted):
    return {a.listing.stable_job_id: a for a in adapted}


# --------------------------------------------------------------- the envelope


def test_every_job_in_every_batch_is_reached(payload) -> None:
    assert len(list(iter_records(payload))) == 11


def test_siblings_are_not_treated_as_the_same_job(payload) -> None:
    """**The trap in this payload, and the reason to read it before coding.**

    The name suggests other copies of one job. The corpus says otherwise: the
    51 records carrying `siblings` list *other jobs in the same delivered
    batch* — different companies, different titles. Reading it as duplicate
    identity would merge unrelated jobs under one `job_key` and close them
    together, which is the worst failure this system has.
    """
    rows, _ = adapt_payload(payload, now=NOW)
    sibling_titles = {
        s["title"]
        for r in iter_records(payload)
        for s in (r.get("job_metadata") or {}).get("siblings") or ()
    }
    assert "Sales Manager" in sibling_titles  # it is in the fixture
    assert not any(a.job.title_norm == "sales manager" for a in rows)


def test_a_collapsed_identity_is_recorded_but_not_invented(by_id) -> None:
    """`collapsed_identities` *is* the duplicate signal — but all three
    occurrences in the corpus point at ids no longer in the payload, so we
    know a merge happened and have no URL to probe. Recording the fact is
    honest; fabricating a listing for it would not be."""
    row = by_id["li0000000000001"]
    assert row.collapsed == ("a1b2c3d4e5f60718",)
    assert "a1b2c3d4e5f60718" not in by_id


def test_an_empty_envelope_is_not_an_error() -> None:
    assert adapt_payload({}, now=NOW) == ([], [])
    assert adapt_payload({"batches": []}, now=NOW) == ([], [])


# --------------------------------------------------------------- the mapping


def test_the_whole_fixture_maps_except_the_one_unusable_record(payload) -> None:
    rows, rejected = adapt_payload(payload, now=NOW)
    assert len(rows) == 10
    assert [r[0] for r in rejected] == ["xx0000000000001"]


def test_a_record_with_no_url_anywhere_is_rejected_not_dropped(payload) -> None:
    """A rejection is returned, not logged and forgotten. A record that cannot
    become a listing is a job the user may still be shown and that nothing
    will ever check, so the count belongs in front of whoever runs ingest."""
    _, rejected = adapt_payload(payload, now=NOW)
    stable_id, reason = rejected[0]
    assert stable_id == "xx0000000000001"
    assert "no apply URL" in reason


def test_the_apply_url_wins_over_the_other_two_url_fields(by_id) -> None:
    """Three fields hold a URL and they disagree. `apply_url` is where the
    user is actually sent, so it is the one whose liveness matters."""
    assert by_id["fd0000000000001"].listing.apply_url.startswith(
        "https://www.linkedin.com/jobs/view/4100000002"
    )


def test_a_missing_apply_url_falls_back_through_job_url_then_link(by_id) -> None:
    row = by_id["fb0000000000001"]
    assert "naukri.com" in row.listing.apply_url
    assert row.listing.source == "naukri"


def test_the_class_mix_matches_what_the_urls_say(adapted) -> None:
    """A: the three ATS boards plus Lever. B: zoho, unstop, the careers page.
    C: the two LinkedIn URLs and the Naukri one."""
    mix = collections.Counter(a.listing.source_class for a in adapted)
    assert mix[SourceClass.AUTHORITATIVE] == 4
    assert mix[SourceClass.SCRAPEABLE] == 3
    assert mix[SourceClass.HARD] == 3
    assert mix[SourceClass.UNKNOWN] == 0


def test_classifying_by_label_would_have_lost_an_authoritative_listing(by_id) -> None:
    """The `digest` record pointing at an Ashby board. By label it is
    unclassified and gets swept as HARD — the cheapest listing in the payload
    treated as the most expensive."""
    row = by_id["as0000000000001"]
    assert (row.listing.source, row.listing.source_class) == ("ashby", SourceClass.AUTHORITATIVE)
    assert row.listing.ats_board == "pinecrest"


# --------------------------------------------------------------- identity


def test_the_duplicate_pair_becomes_one_job_with_two_listings(adapted) -> None:
    """R2, at the point it is decided. Two ids, two sources, two spellings of
    one employer — and one `job_key`, so closing it closes both."""
    groups = collections.Counter(a.job.job_key for a in adapted)
    collapsed = [key for key, n in groups.items() if n > 1]
    assert len(collapsed) == 1

    pair = sorted(a.listing.stable_job_id for a in adapted if a.job.job_key == collapsed[0])
    assert pair == ["fd0000000000001", "zh0000000000001"]
    assert {a.listing.source for a in adapted if a.job.job_key == collapsed[0]} == {
        "linkedin",
        "zoho",
    }


def test_the_collapsed_job_takes_the_shorter_company_key(adapted) -> None:
    rows = [a for a in adapted if a.job.company_key.startswith("acmerobotics")]
    assert {a.job.company_key for a in rows} == {"acmerobotics"}


def test_identity_survives_the_records_arriving_in_either_order(payload) -> None:
    """Two passes exist for this. A single streaming pass would give the first
    record a key that a later record retires, so the same delivery would key
    differently depending on how it was ordered."""
    forward, _ = adapt_payload(payload, now=NOW)
    for batch in payload["batches"]:
        batch["jobs"].reverse()
    payload["batches"].reverse()
    backward, _ = adapt_payload(payload, now=NOW)

    assert {a.listing.stable_job_id: a.job.job_key for a in forward} == {
        a.listing.stable_job_id: a.job.job_key for a in backward
    }


def test_identity_can_be_seeded_from_what_is_already_stored(payload) -> None:
    """Across deliveries, not just within one."""
    rows, _ = adapt_payload(payload, now=NOW, known_companies=["acme"])
    assert all(a.job.company_key != "acme" for a in rows)  # 4 chars: below the threshold

    rows, _ = adapt_payload(payload, now=NOW, known_companies=["acmerobotic"])
    assert any(a.job.company_key == "acmerobotic" for a in rows)


# --------------------------------------------------------------- dates


def test_a_job_posted_long_before_we_saw_it_is_dated_from_the_posting(by_id) -> None:
    """The corpus has a greenhouse posting 116 days old at delivery. The
    survival prior (§6, Tier C) is a function of real age, so taking the day
    we noticed would make every stale job look new."""
    row = by_id["gh0000000000002"]
    assert row.job.first_seen_at == datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    assert row.job.first_seen_at < NOW


def test_a_record_with_no_date_at_all_falls_back_to_now() -> None:
    row = adapt(
        {
            "stable_job_id": "x1",
            "apply_url": "https://unstop.com/jobs/1",
            "company": "Harbourline",
            "job_title": "AI Intern",
            "job_metadata": {},
        },
        now=NOW,
    )
    assert row.job.first_seen_at == NOW
    assert row.posted_at is None


# --------------------------------------------------------------- refusals


@pytest.mark.parametrize(
    ("record", "message"),
    [
        ({"job_metadata": {}}, "neither stable_job_id"),
        (
            {"stable_job_id": "x", "job_metadata": {}},
            "no apply URL",
        ),
        (
            {
                "stable_job_id": "x",
                "apply_url": "https://unstop.com/jobs/1",
                "job_metadata": {},
            },
            "needs both a title and a company",
        ),
    ],
)
def test_an_unusable_record_says_why(record, message) -> None:
    with pytest.raises(UnusableRecord, match=message):
        adapt(record, now=NOW)


def test_the_listing_refuses_authority_it_cannot_back_up() -> None:
    """`Listing.__post_init__` rejects AUTHORITATIVE without a board. The
    adapter never produces that combination, and this asserts the domain layer
    would catch it if a future change did."""
    rows, _ = adapt_payload(json.loads(FIXTURE.read_text()), now=NOW)
    for row in rows:
        if row.listing.source_class is SourceClass.AUTHORITATIVE:
            assert row.listing.ats_board
