"""The single writer, against a real Postgres.

What is being defended here is one sentence from architecture.md §5.2: a job
closing is one listing update, one rollup, one `job_liveness` row and one set
member — and the cost of that does not depend on how many users are holding
the job in a deck.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import Liveness, ProbeKind, RollupRule
from liveness.domain.models import Verdict

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)


def verdict(state: Liveness, kind: ProbeKind, *, at: datetime = NOW, **detail: object) -> Verdict:
    return Verdict(
        state=state,
        kind=kind,
        confidence=1.0 if state is not Liveness.UNCERTAIN else 0.0,
        observed_at=at,
        detail=detail,
    )


# --------------------------------------------------------------- the rollup, wired


async def test_one_feed_closure_closes_the_job_despite_two_open_aggregators(store, seeded) -> None:
    """The headline claim of §4.3, now through the database rather than in
    isolation: the precedence that the unit tests prove is the precedence the
    stored verdict actually gets."""
    await store.apply_verdict(
        "linkedin:2", verdict(Liveness.OPEN, ProbeKind.HTTP_OK), next_check_at=LATER, now=NOW
    )
    await store.apply_verdict(
        "unstop:3", verdict(Liveness.OPEN, ProbeKind.HTTP_OK), next_check_at=LATER, now=NOW
    )
    assert (await store.job_verdict("jobkey0000000001")).state is Liveness.OPEN

    applied = await store.apply_verdict(
        "greenhouse:1", verdict(Liveness.CLOSED, ProbeKind.ATS_FEED), next_check_at=LATER, now=NOW
    )

    assert applied.changed
    assert applied.before is Liveness.OPEN
    assert applied.after.state is Liveness.CLOSED
    assert applied.after.rule is RollupRule.ATS_AUTHORITY
    assert applied.after.decided_by == "greenhouse:1"


async def test_a_confirming_probe_reports_no_change(store, seeded) -> None:
    """Most probes confirm what was already known. Publishing those would turn
    a read-mostly cache into a write-heavy one for no change in what anyone
    sees, so `changed` has to be precise."""
    first = await store.apply_verdict(
        "linkedin:2", verdict(Liveness.OPEN, ProbeKind.HTTP_OK), next_check_at=LATER, now=NOW
    )
    second = await store.apply_verdict(
        "linkedin:2", verdict(Liveness.OPEN, ProbeKind.HTTP_OK), next_check_at=LATER, now=NOW
    )
    assert first.changed
    assert not second.changed


async def test_two_user_reports_close_a_job_no_probe_could_reach(store, seeded) -> None:
    await store.apply_verdict(
        "linkedin:2",
        verdict(Liveness.UNCERTAIN, ProbeKind.RATE_LIMITED, error="429"),
        next_check_at=LATER,
        now=NOW,
    )
    assert await store.record_user_report("jobkey0000000001", "user-a") == 1
    assert await store.record_user_report("jobkey0000000001", "user-a") == 1  # same person
    assert await store.record_user_report("jobkey0000000001", "user-b") == 2

    applied = await store.apply_verdict(
        "linkedin:2",
        verdict(Liveness.UNCERTAIN, ProbeKind.RATE_LIMITED, error="429"),
        next_check_at=LATER,
        now=NOW,
    )
    assert applied.after.state is Liveness.CLOSED
    assert applied.after.rule is RollupRule.USER_REPORTS


async def test_being_blocked_never_closes_a_job(store, seeded) -> None:
    """The sources most likely to block carry 61% of apply URLs, so treating a
    block as a closure would remove most of the corpus at once."""
    applied = await store.apply_verdict(
        "linkedin:2",
        verdict(Liveness.UNCERTAIN, ProbeKind.RATE_LIMITED, http_status=429),
        next_check_at=LATER,
        now=NOW,
    )
    assert applied.after.state is not Liveness.CLOSED


async def test_repeated_failure_is_counted_but_still_not_a_closure(store, pool, seeded) -> None:
    for _ in range(3):
        await store.apply_verdict(
            "linkedin:2",
            verdict(Liveness.UNCERTAIN, ProbeKind.NETWORK_ERROR, error="timeout"),
            next_check_at=LATER,
            now=NOW,
        )
    row = await pool.fetchrow(
        "SELECT consecutive_fail, state FROM listing_liveness WHERE stable_job_id = 'linkedin:2'"
    )
    assert row["consecutive_fail"] == 3
    assert Liveness(row["state"]) is Liveness.UNCERTAIN


async def test_a_successful_probe_resets_the_failure_counter(store, pool, seeded) -> None:
    await store.apply_verdict(
        "linkedin:2",
        verdict(Liveness.UNCERTAIN, ProbeKind.NETWORK_ERROR, error="timeout"),
        next_check_at=LATER,
        now=NOW,
    )
    await store.apply_verdict(
        "linkedin:2", verdict(Liveness.OPEN, ProbeKind.HTTP_OK), next_check_at=LATER, now=NOW
    )
    assert (
        await pool.fetchval(
            "SELECT consecutive_fail FROM listing_liveness WHERE stable_job_id = 'linkedin:2'"
        )
        == 0
    )


# --------------------------------------------------------------- R2


async def test_closing_a_job_is_one_write_regardless_of_how_many_decks_hold_it(
    store, pool, seeded
) -> None:
    """R2, stated as a cost rather than a behaviour.

    The job is placed in two thousand decks. Closing it writes one
    `job_liveness` row and touches no deck at all — there is no per-user
    liveness state to fan out to, which is why the cost of removal is flat in
    the number of users.
    """
    await pool.executemany(
        "INSERT INTO deck_item (deck_id, job_key, rank) VALUES ($1, $2, $3)",
        [(f"deck-{i}", "jobkey0000000001", 1) for i in range(2_000)],
    )
    decks_before = await pool.fetchval("SELECT count(*) FROM deck_item")

    await store.apply_verdict(
        "greenhouse:1", verdict(Liveness.CLOSED, ProbeKind.ATS_FEED), next_check_at=LATER, now=NOW
    )

    assert await pool.fetchval("SELECT count(*) FROM deck_item") == decks_before
    assert await pool.fetchval("SELECT count(*) FROM job_liveness") == 1
    assert await store.closed_among(["jobkey0000000001"]) == {"jobkey0000000001"}


async def test_a_reopened_job_leaves_the_closed_set(store, seeded) -> None:
    """Reopening is lazy and happens only through a feed (§4.2), but when it
    happens the verdict has to move back or the job is invisible forever."""
    await store.apply_verdict(
        "greenhouse:1", verdict(Liveness.CLOSED, ProbeKind.ATS_FEED), next_check_at=LATER, now=NOW
    )
    applied = await store.apply_verdict(
        "greenhouse:1", verdict(Liveness.OPEN, ProbeKind.ATS_FEED), next_check_at=LATER, now=NOW
    )
    assert applied.changed
    assert applied.after.state is Liveness.OPEN
    assert await store.closed_among(["jobkey0000000001"]) == set()


# --------------------------------------------------------------- one transaction


async def test_nothing_is_written_when_any_step_fails(store, pool, seeded, monkeypatch) -> None:
    """The claim is "one transaction", so a failure after the listing update
    must leave the listing update undone too. Forced here by breaking the last
    step, because the interesting failure is the one that happens late."""
    before = await pool.fetchrow(
        "SELECT state, check_count FROM listing_liveness WHERE stable_job_id = 'greenhouse:1'"
    )

    async def explode(*args: object, **kwargs: object) -> None:
        raise RuntimeError("probe_log unavailable")

    monkeypatch.setattr(type(store), "_write_probe_log", staticmethod(explode))

    with pytest.raises(RuntimeError, match="probe_log unavailable"):
        await store.apply_verdict(
            "greenhouse:1",
            verdict(Liveness.CLOSED, ProbeKind.ATS_FEED),
            next_check_at=LATER,
            now=NOW,
        )

    after = await pool.fetchrow(
        "SELECT state, check_count FROM listing_liveness WHERE stable_job_id = 'greenhouse:1'"
    )
    assert dict(after) == dict(before)
    assert await pool.fetchval("SELECT count(*) FROM job_liveness") == 0


async def test_an_unknown_listing_is_rejected_rather_than_created(store, seeded) -> None:
    with pytest.raises(KeyError):
        await store.apply_verdict(
            "nowhere:9", verdict(Liveness.OPEN, ProbeKind.HTTP_OK), next_check_at=LATER, now=NOW
        )


# --------------------------------------------------------------- provenance


async def test_every_probe_leaves_an_auditable_row(store, pool, seeded) -> None:
    """P7. `final_url` in particular: soft-404 detection is a comparison
    between the URL asked for and the URL arrived at, and when a removal is
    disputed that comparison is the whole argument."""
    await store.apply_verdict(
        "linkedin:2",
        verdict(
            Liveness.CLOSED,
            ProbeKind.SOFT_404,
            http_status=200,
            final_url="https://www.linkedin.com/jobs/collections/recommended",
            latency_ms=412,
        ),
        next_check_at=LATER,
        now=NOW,
    )
    row = await pool.fetchrow("SELECT * FROM probe_log WHERE stable_job_id = 'linkedin:2'")
    assert ProbeKind(row["probe_kind"]) is ProbeKind.SOFT_404
    assert row["http_status"] == 200
    assert "collections" in row["final_url"]
    assert row["latency_ms"] == 412


async def test_the_stored_verdict_says_which_rule_and_which_listing(store, seeded) -> None:
    await store.apply_verdict(
        "greenhouse:1", verdict(Liveness.CLOSED, ProbeKind.ATS_FEED), next_check_at=LATER, now=NOW
    )
    stored = await store.job_verdict("jobkey0000000001")
    assert stored.rule is RollupRule.ATS_AUTHORITY
    assert stored.decided_by == "greenhouse:1"
    assert stored.closed_at is not None


# --------------------------------------------------------------- freshness horizon


async def test_an_observation_expires_at_the_interval_the_scheduler_chose(store, seeded) -> None:
    """`ttl_s` is `next_check_at - last_checked_at`, not a constant: if the
    scheduler decided this listing should be looked at again in an hour, then
    an observation older than an hour is by its own judgement no longer
    something to stand behind."""
    await store.apply_verdict(
        "linkedin:2",
        verdict(Liveness.OPEN, ProbeKind.HTTP_OK, at=NOW),
        next_check_at=NOW + timedelta(hours=1),
        now=NOW,
    )
    assert (await store.job_verdict("jobkey0000000001")).state is Liveness.OPEN

    # Re-decide two hours later, with nothing new observed.
    await store.apply_verdict(
        "unstop:3",
        verdict(Liveness.UNCERTAIN, ProbeKind.NETWORK_ERROR, at=NOW + timedelta(hours=2)),
        next_check_at=NOW + timedelta(hours=3),
        now=NOW + timedelta(hours=2),
    )
    assert (await store.job_verdict("jobkey0000000001")).state is Liveness.UNCERTAIN


# --------------------------------------------------------------- impressions


async def test_impressions_are_added_in_bulk_at_assembly_time(store, pool, seeded) -> None:
    """§7.3: the number of decks containing a job is known when the decks are
    built. A counter on the render path would be a million writes a cycle for
    a number already in hand."""
    await store.bump_impressions({"jobkey0000000001": 2_410})
    rows = await pool.fetch(
        "SELECT impressions FROM listing_liveness WHERE job_key = 'jobkey0000000001'"
    )
    assert [row["impressions"] for row in rows] == [2_410, 2_410, 2_410]


async def test_bumping_nothing_touches_nothing(store) -> None:
    await store.bump_impressions({})
