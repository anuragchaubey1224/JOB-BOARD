"""Classification — the part of Part 9 that changes what the system does.

The `source` field says where a record was found. The apply URL says what we
have to talk to. Only the second decides what a probe costs and what its
answer is worth, and these tests pin that distinction down because getting it
wrong in one direction is a budget problem and in the other is a false close.
"""

from __future__ import annotations

import pytest

from liveness.adapters.delivery import Classification, classify, host_of
from liveness.domain.enums import SourceClass

A, B, C, D = (
    SourceClass.AUTHORITATIVE,
    SourceClass.SCRAPEABLE,
    SourceClass.HARD,
    SourceClass.UNKNOWN,
)


@pytest.mark.parametrize(
    ("url", "source", "klass", "board", "req"),
    [
        (
            "https://job-boards.greenhouse.io/northwind/jobs/7723230003",
            "greenhouse",
            A,
            "northwind",
            "7723230003",
        ),
        (
            "https://boards.greenhouse.io/northwind/jobs/7723230003",
            "greenhouse",
            A,
            "northwind",
            "7723230003",
        ),
        (
            "https://jobs.lever.co/brightwave/993a3ed3-3014-432f-b0f4-28d300d58d9a/apply",
            "lever",
            A,
            "brightwave",
            "993a3ed3-3014-432f-b0f4-28d300d58d9a",
        ),
        (
            "https://jobs.ashbyhq.com/pinecrest/9bb335d1-9f05-4034-aee9-e62a9b3dcf97/application",
            "ashby",
            A,
            "pinecrest",
            "9bb335d1-9f05-4034-aee9-e62a9b3dcf97",
        ),
    ],
)
def test_an_ats_url_yields_a_board_and_a_req_id(url, source, klass, board, req) -> None:
    """The board is the batching key. §6 makes Tier-A probing cheap by reading
    one feed per board instead of one request per listing, and that is only
    possible if the board can be read off the URL."""
    assert classify(url) == Classification(source, klass, board, req)


def test_two_listings_on_one_board_share_a_batching_key() -> None:
    """The measured win, in miniature: two separate requisitions, one feed
    read. Both appear in the corpus on the same board."""
    one = classify("https://job-boards.greenhouse.io/northwind/jobs/7723230003")
    two = classify("https://job-boards.greenhouse.io/northwind/jobs/7847134003")
    assert one.ats_board == two.ats_board
    assert one.ats_req_id != two.ats_req_id


# --------------------------------------------------------------- the label lies


def test_a_digest_label_does_not_hide_an_authoritative_ats() -> None:
    """`source: "digest"` is a delivery channel, not a source — 8 of 59
    records carry it, and one of those 8 points at an Ashby board.

    Classifying by label leaves it UNKNOWN, which §4.4 treats as HARD: the
    single cheapest listing in the corpus to verify, swept as if it were the
    most expensive.
    """
    result = classify(
        "https://jobs.ashbyhq.com/pinecrest/9bb335d1-9f05-4034-aee9-e62a9b3dcf97/application",
        label="digest",
    )
    assert result.source_class is A
    assert result.source == "ashby"


def test_a_label_naming_one_aggregator_does_not_override_another_host() -> None:
    """A `source: "foundit"` record in the corpus carries a linkedin.com apply
    URL. The rate limit that matters is LinkedIn's."""
    assert classify("https://www.linkedin.com/jobs/view/4496124177/", label="foundit") == (
        Classification("linkedin", C)
    )


def test_an_ats_page_without_an_enumerable_feed_is_not_authoritative() -> None:
    """**The false-close guard.**

    Absence proves closure only when the feed enumerates *every* open req
    (§4.4). A Zoho Recruit tenant career page serves one listing at a time, so
    a sweep could otherwise conclude "not in the feed, therefore closed" from
    a feed that never claimed to be complete — P3's most expensive error, from
    a one-word misclassification.
    """
    result = classify("https://acmerobotics.zohorecruit.in/jobs/Careers/189745000001430002")
    assert result.source_class is B
    assert result.source_class.proves_closure_by_absence is False


def test_an_ats_host_with_an_unrecognised_path_is_downgraded_not_guessed() -> None:
    """Tier A without a board cannot be batched, and `Listing` refuses the
    combination outright. Downgrading keeps the listing checkable; guessing a
    board would point the sweep at a feed that does not exist."""
    result = classify("https://job-boards.greenhouse.io/some/unexpected/shape")
    assert result.source_class is B
    assert result.ats_board is None


# --------------------------------------------------------------- the long tail


def test_an_unknown_host_becomes_its_own_scrapeable_source() -> None:
    """Three such hosts in the corpus, all ordinary careers pages that answer
    a GET. Per-company naming matters: one slow careers page must not throttle
    every other company's."""
    result = classify("https://careers.fernhollow.ai/openings/42")
    assert result.source_class is B
    assert result.source == "careers:careers.fernhollow.ai"
    assert classify("https://jobs.othercorp.com/1").source != result.source


def test_a_record_with_no_usable_url_is_unknown_not_assumed() -> None:
    """0 of 59 in the corpus, but a payload is not a contract. UNKNOWN is
    treated as HARD — the expensive, safe direction. Over-probing costs money;
    trusting a feed we do not have costs a user their application."""
    assert classify(None).source_class is D
    assert classify("not a url at all").source_class is D


def test_classification_never_claims_authority_without_a_board() -> None:
    """The invariant behind all of the above, stated once.

    Every path through `classify` that returns AUTHORITATIVE must also return
    a board, because absence-proves-closure is meaningless without knowing
    which feed was read.
    """
    urls = [
        "https://job-boards.greenhouse.io/northwind/jobs/7723230003",
        "https://job-boards.greenhouse.io/broken",
        "https://acmerobotics.zohorecruit.in/jobs/Careers/1",
        "https://www.linkedin.com/jobs/view/1/",
        "https://careers.fernhollow.ai/openings/42",
        "https://acme.wd3.myworkdayjobs.com/en-US/careers/job/Pune/SRE_R-1234",
        None,
        "",
    ]
    for url in urls:
        result = classify(url)
        if result.source_class is A:
            assert result.ats_board, url


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://www.LinkedIn.com/jobs/1", "linkedin.com"),
        ("https://jobs.lever.co:443/x", "jobs.lever.co"),
        ("https://user:pw@unstop.com/jobs/1", "unstop.com"),
        ("", ""),
        (None, ""),
        ("::::", ""),
    ],
)
def test_host_extraction_is_total(raw, expected) -> None:
    """Returns a string for anything, so callers branch on one condition
    rather than on a parse failure and a missing value separately."""
    assert host_of(raw) == expected
