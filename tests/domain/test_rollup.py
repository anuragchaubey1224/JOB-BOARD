"""The rollup truth table.

This is the logic that decides whether a job vanishes from every deck, so it is
tested as a table rather than as a handful of cases: each row of
architecture.md §4.3 gets an entry, plus the places where two rules could both
apply and the order has to settle it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import Liveness, ProbeKind, RollupRule, SourceClass
from liveness.domain.models import ListingObservation
from liveness.domain.rollup import roll_up

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
TTL = 3600


def obs(
    stable_job_id: str,
    source_class: SourceClass,
    state: Liveness,
    *,
    checked_ago_s: int | None = 60,
    closed_ago_s: int | None = None,
    kind: ProbeKind | None = None,
    ttl_s: int = TTL,
) -> ListingObservation:
    if kind is None:
        kind = {
            Liveness.OPEN: ProbeKind.HTTP_OK,
            Liveness.CLOSED: ProbeKind.HTTP_GONE,
            Liveness.UNCERTAIN: ProbeKind.NETWORK_ERROR,
        }[state]
    return ListingObservation(
        stable_job_id=stable_job_id,
        source_class=source_class,
        state=state,
        kind=kind,
        ttl_s=ttl_s,
        last_checked_at=None if checked_ago_s is None else NOW - timedelta(seconds=checked_ago_s),
        closed_at=None if closed_ago_s is None else NOW - timedelta(seconds=closed_ago_s),
    )


ATS = SourceClass.AUTHORITATIVE
HARD = SourceClass.HARD


# --------------------------------------------------------------- the table


@pytest.mark.parametrize(
    ("name", "observations", "reports", "expected_state", "expected_rule"),
    [
        (
            "rule 1 — one feed closure outranks three aggregators still listing it",
            [
                obs("gh:1", ATS, Liveness.CLOSED, closed_ago_s=300, kind=ProbeKind.ATS_FEED),
                obs("li:2", HARD, Liveness.OPEN),
                obs("in:3", HARD, Liveness.OPEN),
                obs("fo:4", HARD, Liveness.OPEN),
            ],
            0,
            Liveness.CLOSED,
            RollupRule.ATS_AUTHORITY,
        ),
        (
            "rule 1 — and it outranks a fresh open listing on the same ATS",
            [
                obs("gh:1", ATS, Liveness.CLOSED, closed_ago_s=300, kind=ProbeKind.ATS_FEED),
                obs("lv:2", ATS, Liveness.OPEN, kind=ProbeKind.ATS_FEED),
            ],
            0,
            Liveness.CLOSED,
            RollupRule.ATS_AUTHORITY,
        ),
        (
            "rule 2 — user reports close a job no probe has contradicted",
            [obs("li:1", HARD, Liveness.UNCERTAIN)],
            2,
            Liveness.CLOSED,
            RollupRule.USER_REPORTS,
        ),
        (
            "rule 2 — but one report is not enough",
            [obs("li:1", HARD, Liveness.UNCERTAIN)],
            1,
            Liveness.UNCERTAIN,
            RollupRule.NO_EVIDENCE,
        ),
        (
            "rule 3 — every copy closed",
            [
                obs("li:1", HARD, Liveness.CLOSED, closed_ago_s=900),
                obs("in:2", HARD, Liveness.CLOSED, closed_ago_s=300),
            ],
            0,
            Liveness.CLOSED,
            RollupRule.ALL_LISTINGS_CLOSED,
        ),
        (
            "rule 4 — one fresh open listing is enough to keep the job",
            [
                obs("li:1", HARD, Liveness.CLOSED, closed_ago_s=900),
                obs("in:2", HARD, Liveness.OPEN, checked_ago_s=60),
            ],
            0,
            Liveness.OPEN,
            RollupRule.FRESH_OPEN_LISTING,
        ),
        (
            "rule 5 — open, but last looked at a fortnight ago",
            [obs("li:1", HARD, Liveness.OPEN, checked_ago_s=14 * 86_400)],
            0,
            Liveness.UNCERTAIN,
            RollupRule.NO_EVIDENCE,
        ),
        (
            "rule 5 — ingested and never probed",
            [obs("li:1", HARD, Liveness.UNCERTAIN, checked_ago_s=None, kind=ProbeKind.UNCHECKED)],
            0,
            Liveness.UNCERTAIN,
            RollupRule.NO_EVIDENCE,
        ),
        (
            "rule 5 — a job with no listings at all",
            [],
            0,
            Liveness.UNCERTAIN,
            RollupRule.NO_EVIDENCE,
        ),
    ],
)
def test_precedence(
    name: str,
    observations: list[ListingObservation],
    reports: int,
    expected_state: Liveness,
    expected_rule: RollupRule,
) -> None:
    verdict = roll_up(observations, now=NOW, user_reports=reports)
    assert verdict.state is expected_state, name
    assert verdict.rule is expected_rule, name


# --------------------------------------------------------------- the claim


def test_authority_is_not_a_majority() -> None:
    """The headline claim of §4.3, stated on its own because it is the one that
    looks wrong at first glance.

    Nine sources still listing a job do not outvote the employer's own system
    saying the requisition is gone.  They are not nine independent observations
    of an open role; they are nine copies that have not caught up yet.
    """
    nine_aggregators = [obs(f"agg:{i}", HARD, Liveness.OPEN) for i in range(9)]
    one_feed = obs("gh:1", ATS, Liveness.CLOSED, closed_ago_s=60, kind=ProbeKind.ATS_FEED)

    verdict = roll_up([*nine_aggregators, one_feed], now=NOW)

    assert verdict.state is Liveness.CLOSED
    assert verdict.rule is RollupRule.ATS_AUTHORITY
    assert verdict.decided_by == "gh:1"


def test_a_closure_always_says_which_listing_caused_it() -> None:
    """Principle P7. When a removal turns out to be wrong, the question is
    always "which source told us that", and it has to be answerable from the
    stored row without re-running anything."""
    verdict = roll_up(
        [
            obs("li:1", HARD, Liveness.CLOSED, closed_ago_s=900),
            obs("in:2", HARD, Liveness.CLOSED, closed_ago_s=300),
        ],
        now=NOW,
    )
    assert verdict.decided_by is not None
    assert verdict.closed_at is not None


def test_a_job_closes_when_its_last_copy_does_not_its_first() -> None:
    """Until the final copy closed there was still somewhere to apply, so that
    is the moment the role stopped being reachable."""
    verdict = roll_up(
        [
            obs("li:1", HARD, Liveness.CLOSED, closed_ago_s=86_400),
            obs("in:2", HARD, Liveness.CLOSED, closed_ago_s=300),
        ],
        now=NOW,
    )
    assert verdict.closed_at == NOW - timedelta(seconds=300)
    assert verdict.decided_by == "in:2"


def test_an_authoritative_closure_is_dated_from_the_earliest_feed_that_saw_it() -> None:
    """The opposite convention from rule 3, and deliberately so: a feed
    enumerates every open requisition, so the first feed to stop listing it is
    the first moment we could have known."""
    verdict = roll_up(
        [
            obs("gh:1", ATS, Liveness.CLOSED, closed_ago_s=7200, kind=ProbeKind.ATS_FEED),
            obs("lv:2", ATS, Liveness.CLOSED, closed_ago_s=300, kind=ProbeKind.ATS_FEED),
        ],
        now=NOW,
    )
    assert verdict.closed_at == NOW - timedelta(seconds=7200)


# --------------------------------------------------------------- freshness


@pytest.mark.parametrize(
    ("checked_ago_s", "expected"),
    [
        (0, Liveness.OPEN),
        (TTL - 1, Liveness.OPEN),
        (TTL, Liveness.OPEN),
        (TTL + 1, Liveness.UNCERTAIN),
    ],
)
def test_an_open_listing_expires_at_its_own_ttl(checked_ago_s: int, expected: Liveness) -> None:
    verdict = roll_up([obs("li:1", HARD, Liveness.OPEN, checked_ago_s=checked_ago_s)], now=NOW)
    assert verdict.state is expected


def test_ttl_is_per_listing_because_sources_differ_by_two_orders_of_magnitude() -> None:
    """A Greenhouse board checked six hours ago is still good evidence; an
    Unstop listing checked six hours ago is not. One global TTL would have to
    pick which of those to be wrong about (architecture.md §4.4)."""
    verdict = roll_up(
        [
            obs("un:1", HARD, Liveness.OPEN, checked_ago_s=21_600, ttl_s=3_600),
            obs("gh:2", HARD, Liveness.OPEN, checked_ago_s=21_600, ttl_s=86_400),
        ],
        now=NOW,
    )
    assert verdict.state is Liveness.OPEN
    assert verdict.decided_by == "gh:2"


# --------------------------------------------------------------- purity


def test_roll_up_does_not_mutate_its_input() -> None:
    observations = [
        obs("li:1", HARD, Liveness.OPEN),
        obs("in:2", HARD, Liveness.CLOSED, closed_ago_s=60),
    ]
    before = list(observations)
    roll_up(observations, now=NOW)
    assert observations == before


def test_roll_up_is_order_independent() -> None:
    """Listings arrive in whatever order the database returns them. A verdict
    that depended on that order would be a bug that only appears under load."""
    observations = [
        obs("gh:1", ATS, Liveness.CLOSED, closed_ago_s=300, kind=ProbeKind.ATS_FEED),
        obs("li:2", HARD, Liveness.OPEN),
        obs("in:3", HARD, Liveness.CLOSED, closed_ago_s=100),
    ]
    first = roll_up(observations, now=NOW)
    second = roll_up(list(reversed(observations)), now=NOW)
    assert first == second
