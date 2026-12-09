"""The values that move through the system.

All frozen, all validated at construction.  The reason is narrow and worth
stating: the two mistakes this system cannot afford are closing a job because a
*model* guessed, and closing a job because *we* failed to reach the source.
Both are cheap to make and expensive to find, because the symptom is a job
quietly missing from decks rather than an error anywhere.

So they are made unrepresentable.  `Verdict` refuses to exist in those shapes,
which means no probe adapter, no sweeper branch and no future contributor has
to remember the rule — there is no code path that can express it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any

from liveness.domain.enums import Liveness, ProbeKind, RollupRule, SourceClass


def _require_aware(moment: datetime, label: str) -> None:
    """Naive datetimes are rejected everywhere.

    A naive timestamp compared against an aware one raises; compared against
    another naive one it silently uses whatever the server's locale happened to
    be.  In a system whose entire job is "was this checked recently enough",
    a silent timezone error is a freshness error, and freshness errors show up
    as stale jobs.
    """
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware, got {moment!r}")


# --------------------------------------------------------------------------- #
#  identity
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Job:
    """A role, as distinct from any particular posting of it.

    `job_key` is what gets closed.  The same role reaches us from several boards
    with a different id each time — observed directly: one internship arrived
    twice, two days apart, as `a71a97a254` (zoho) and `5d97d50fdd` (a second
    feed).  Keying liveness on the source id would close one copy and leave the
    other live, which is R2 violated in precisely the case that matters most.
    """

    job_key: str
    title_norm: str
    company_key: str
    location_norm: str | None
    first_seen_at: datetime

    def __post_init__(self) -> None:
        if not self.job_key:
            raise ValueError("job_key must not be empty")
        if not self.company_key:
            raise ValueError("company_key must not be empty")
        _require_aware(self.first_seen_at, "first_seen_at")


@dataclass(frozen=True, slots=True)
class Listing:
    """One source's copy of a job — what a probe is handed.

    Carries only what probing needs.  It does not carry scheduling state, so a
    probe adapter cannot accidentally depend on `next_check_at` or on how
    popular the job is; that separation is what keeps the probe layer pure.
    """

    stable_job_id: str
    job_key: str
    source: str
    source_class: SourceClass
    apply_url: str
    ats_board: str | None = None
    ats_req_id: str | None = None
    etag: str | None = None
    last_modified: str | None = None

    def __post_init__(self) -> None:
        if not self.stable_job_id:
            raise ValueError("stable_job_id must not be empty")
        if not self.apply_url:
            raise ValueError("apply_url must not be empty")
        if self.source_class.proves_closure_by_absence and not self.ats_board:
            raise ValueError(
                f"{self.stable_job_id}: an AUTHORITATIVE listing needs an ats_board. "
                "Absence from a feed only proves closure if we know which feed to read, "
                "and batching Tier-A probes by board is what makes them cheap (§6)."
            )


@dataclass(frozen=True, slots=True)
class SourcePolicy:
    """How one source is allowed to be treated (architecture.md §4.4).

    A row, not a branch.  A source moving from scraped to authoritative —
    because somebody found its ATS board — is an UPDATE, not a deploy, and the
    two numbers that differ most between sources (`rps_limit`, which gets us
    blocked, and `lambda_per_day`, which was measured at 0.4 days on one
    source against 116 on another) are exactly the two that a constant in the
    code would get wrong for every source but one.
    """

    source: str
    source_class: SourceClass
    rps_limit: float
    daily_limit: int
    lambda_per_day: float
    min_ttl_s: int
    max_ttl_s: int
    enabled: bool = True

    def __post_init__(self) -> None:
        if not self.source:
            raise ValueError("source must not be empty")
        if self.rps_limit <= 0:
            raise ValueError(f"{self.source}: rps_limit must be positive")
        if not 0 < self.lambda_per_day < 1:
            raise ValueError(f"{self.source}: lambda_per_day must be in (0, 1)")
        if not 0 < self.min_ttl_s < self.max_ttl_s:
            raise ValueError(f"{self.source}: need 0 < min_ttl_s < max_ttl_s")


@dataclass(frozen=True, slots=True)
class DeckItem:
    """One row of a precomputed deck.

    Decks are assembled in batches and persisted; a deck read today may have
    been built weeks ago, which is exactly why the read path has to filter
    rather than trust what it stored.
    """

    job_key: str
    rank: int
    is_reserve: bool = False


# --------------------------------------------------------------------------- #
#  observations
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Verdict:
    """What one probe concluded about one listing.

    Two invariants are enforced here rather than in the adapters, because an
    invariant that each caller must remember is one a future caller will not.
    """

    state: Liveness
    kind: ProbeKind
    confidence: float
    observed_at: datetime
    detail: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError(f"confidence must be in [0, 1], got {self.confidence}")
        _require_aware(self.observed_at, "observed_at")

        if self.state is Liveness.CLOSED and not self.kind.can_prove_closure:
            raise ValueError(
                f"{self.kind.name} cannot return CLOSED. "
                "A prediction and a failed request are not observations of closure: "
                "one makes the removal untraceable, the other turns being blocked by a "
                "source into every job on it closing at once (architecture.md §2 P3, §8)."
            )

        # Defensive copy, then a read-only view: without it `frozen=True` is a
        # claim about the reference and not about the value.
        object.__setattr__(self, "detail", MappingProxyType(dict(self.detail)))

    @property
    def is_failure(self) -> bool:
        return self.kind.is_failure


@dataclass(frozen=True, slots=True)
class ListingObservation:
    """A listing's stored liveness, reduced to what the rollup needs.

    Deliberately not the whole `listing_liveness` row.  The rollup is the piece
    of logic most likely to be reasoned about in an interview or a postmortem,
    and it is easier to defend when its input is five fields than when it is a
    row with twenty.
    """

    stable_job_id: str
    source_class: SourceClass
    state: Liveness
    kind: ProbeKind
    ttl_s: int
    last_checked_at: datetime | None = None
    closed_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.ttl_s <= 0:
            raise ValueError(f"ttl_s must be positive, got {self.ttl_s}")
        for moment, label in (
            (self.last_checked_at, "last_checked_at"),
            (self.closed_at, "closed_at"),
        ):
            if moment is not None:
                _require_aware(moment, label)

    def is_fresh_at(self, now: datetime) -> bool:
        """Whether this observation is still inside its own TTL.

        Rule 4 of the rollup turns on this: a listing that was open when we last
        looked, a fortnight ago, is not evidence that it is open now.
        """
        if self.last_checked_at is None:
            return False
        return (now - self.last_checked_at).total_seconds() <= self.ttl_s


# --------------------------------------------------------------------------- #
#  the rolled-up answer
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class JobVerdict:
    """The projection the gate consumes — one row per job, no joins at render.

    `rule` and `decided_by` together answer "why is this job not being shown",
    which is the question that gets asked when a removal turns out to be wrong.
    """

    state: Liveness
    rule: RollupRule
    decided_by: str | None = None  # stable_job_id of the listing that settled it
    closed_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.state is Liveness.CLOSED and self.closed_at is None:
            raise ValueError("a CLOSED verdict must carry closed_at")
        if self.state is not Liveness.CLOSED and self.closed_at is not None:
            raise ValueError(f"closed_at is meaningless on a {self.state.name} verdict")
        if self.closed_at is not None:
            _require_aware(self.closed_at, "closed_at")
