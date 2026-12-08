"""The invariants that make the expensive mistakes unrepresentable.

Both of the errors guarded here are silent: the symptom is a job quietly
missing from decks, with nothing logged and nothing failing. They are enforced
at construction so that no probe adapter, no sweeper branch and no future
contributor has to remember them — there is no code path that expresses them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import Liveness, ProbeKind, RollupRule, SourceClass
from liveness.domain.models import (
    Job,
    JobVerdict,
    Listing,
    ListingObservation,
    Verdict,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
NAIVE = datetime(2026, 12, 8, 12, 0)


# --------------------------------------------------------------- verdict


@pytest.mark.parametrize(
    "kind",
    [ProbeKind.SURVIVAL_PRIOR, ProbeKind.NETWORK_ERROR, ProbeKind.RATE_LIMITED, ProbeKind.HTTP_OK],
)
def test_a_guess_or_a_failure_cannot_close_a_job(kind: ProbeKind) -> None:
    """A model's estimate and a request that did not arrive are not
    observations of closure.

    The first makes the removal untraceable to anything (P7). The second turns
    being blocked by a source into every job on that source closing at once —
    and the sources most likely to block are the ones carrying 61% of apply
    URLs, so the blast radius is the majority of the corpus.
    """
    with pytest.raises(ValueError, match="cannot return CLOSED"):
        Verdict(state=Liveness.CLOSED, kind=kind, confidence=1.0, observed_at=NOW)


@pytest.mark.parametrize(
    "kind",
    [
        ProbeKind.ATS_FEED,
        ProbeKind.HTTP_GONE,
        ProbeKind.SOFT_404,
        ProbeKind.STRUCTURED_DATA,
        ProbeKind.CLOSED_PHRASE,
        ProbeKind.USER_REPORT,
    ],
)
def test_an_observation_can_close_a_job(kind: ProbeKind) -> None:
    verdict = Verdict(state=Liveness.CLOSED, kind=kind, confidence=0.9, observed_at=NOW)
    assert verdict.state is Liveness.CLOSED


def test_a_failed_probe_may_still_report_uncertainty() -> None:
    """The restriction is on the verdict, not on the probe. A timeout has
    something to say — just not that the job closed."""
    verdict = Verdict(
        state=Liveness.UNCERTAIN, kind=ProbeKind.NETWORK_ERROR, confidence=0.0, observed_at=NOW
    )
    assert verdict.is_failure


@pytest.mark.parametrize("confidence", [-0.1, 1.1, float("nan")])
def test_confidence_outside_zero_one_is_rejected(confidence: float) -> None:
    with pytest.raises(ValueError, match="confidence"):
        Verdict(state=Liveness.OPEN, kind=ProbeKind.HTTP_OK, confidence=confidence, observed_at=NOW)


def test_a_naive_timestamp_is_rejected() -> None:
    """Freshness is the whole question this system answers, and a naive
    timestamp compared against another naive one silently uses whatever the
    server's locale happened to be. A timezone error here surfaces as a stale
    job, which is the one symptom nobody can trace back to a clock."""
    with pytest.raises(ValueError, match="timezone-aware"):
        Verdict(state=Liveness.OPEN, kind=ProbeKind.HTTP_OK, confidence=1.0, observed_at=NAIVE)


def test_detail_cannot_be_changed_after_construction() -> None:
    """Without the copy, `frozen=True` is a claim about the reference and not
    about the value — and `detail` is what ends up in `probe_log` as the
    evidence for a removal."""
    source = {"status": 200}
    verdict = Verdict(
        state=Liveness.OPEN,
        kind=ProbeKind.HTTP_OK,
        confidence=1.0,
        observed_at=NOW,
        detail=source,
    )
    source["status"] = 404  # the caller still holds their dict

    assert verdict.detail["status"] == 200
    with pytest.raises(TypeError):
        verdict.detail["status"] = 404  # type: ignore[index]


# --------------------------------------------------------------- listing


def test_an_authoritative_listing_must_say_which_feed_to_read() -> None:
    """Absence from a feed only proves closure if the feed is identified, and
    batching Tier-A probes by board is what makes them cost one request for a
    whole company (§6)."""
    with pytest.raises(ValueError, match="ats_board"):
        Listing(
            stable_job_id="greenhouse:1",
            job_key="abc",
            source="greenhouse",
            source_class=SourceClass.AUTHORITATIVE,
            apply_url="https://boards.greenhouse.io/acme/jobs/1",
        )


def test_a_scrapeable_listing_needs_no_board() -> None:
    listing = Listing(
        stable_job_id="linkedin:1",
        job_key="abc",
        source="linkedin",
        source_class=SourceClass.HARD,
        apply_url="https://www.linkedin.com/jobs/view/1",
    )
    assert listing.ats_board is None


def test_a_listing_carries_no_scheduling_state() -> None:
    """Deliberate: a probe adapter that could see `next_check_at` or
    `impressions` would eventually depend on them, and the probe layer would
    stop being testable on its own."""
    fields = set(Listing.__dataclass_fields__)
    assert not fields & {"next_check_at", "priority", "impressions", "check_count"}


# --------------------------------------------------------------- freshness


@pytest.mark.parametrize(
    ("checked_ago_s", "fresh"),
    [(0, True), (3599, True), (3600, True), (3601, False), (None, False)],
)
def test_freshness_is_measured_against_the_listings_own_ttl(
    checked_ago_s: int | None, fresh: bool
) -> None:
    observation = ListingObservation(
        stable_job_id="li:1",
        source_class=SourceClass.HARD,
        state=Liveness.OPEN,
        kind=ProbeKind.HTTP_OK,
        ttl_s=3600,
        last_checked_at=None if checked_ago_s is None else NOW - timedelta(seconds=checked_ago_s),
    )
    assert observation.is_fresh_at(NOW) is fresh


def test_a_never_checked_listing_is_never_fresh() -> None:
    """It is the difference between "we looked and it was open" and "it was
    open when the source handed it to us", and only the first is evidence."""
    observation = ListingObservation(
        stable_job_id="li:1",
        source_class=SourceClass.HARD,
        state=Liveness.OPEN,
        kind=ProbeKind.UNCHECKED,
        ttl_s=3600,
        last_checked_at=None,
    )
    assert not observation.is_fresh_at(NOW)


def test_a_non_positive_ttl_is_rejected() -> None:
    """Zero would make every observation stale the instant it was written, and
    the scheduler would spend its entire budget re-probing one listing."""
    with pytest.raises(ValueError, match="ttl_s"):
        ListingObservation(
            stable_job_id="li:1",
            source_class=SourceClass.HARD,
            state=Liveness.OPEN,
            kind=ProbeKind.HTTP_OK,
            ttl_s=0,
        )


# --------------------------------------------------------------- job verdict


def test_a_closed_verdict_must_say_when() -> None:
    with pytest.raises(ValueError, match="closed_at"):
        JobVerdict(state=Liveness.CLOSED, rule=RollupRule.ATS_AUTHORITY)


def test_a_closed_at_on_an_open_verdict_is_rejected() -> None:
    """Leftover state from a previous verdict is how a reopened job keeps a
    closure date that nothing will ever clear."""
    with pytest.raises(ValueError, match="meaningless"):
        JobVerdict(state=Liveness.OPEN, rule=RollupRule.FRESH_OPEN_LISTING, closed_at=NOW)


def test_job_requires_an_aware_first_seen_at() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        Job(
            job_key="abc",
            title_norm="backend engineer",
            company_key="acme",
            location_norm="pune",
            first_seen_at=NAIVE,
        )
