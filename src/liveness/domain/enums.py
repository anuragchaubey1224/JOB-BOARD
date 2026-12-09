"""The vocabulary of the system.

Every enum here is an `IntEnum` because every one of them is stored as a
Postgres `SMALLINT` (architecture.md §4.2).  The enum is not a convenience over
the storage format — it *is* the storage format, so a member's value is part of
the schema and may never be reassigned.  Adding members is safe; renumbering is
a migration.
"""

from __future__ import annotations

from enum import IntEnum


class Liveness(IntEnum):
    """Three states, never two (architecture.md §2, principle P3).

    The two-state version — open or closed — forces every failure to be
    reported as one of them, and "the probe timed out" would have to become
    either a closed job that is open or an open job that is closed.  Both are
    wrong, but they are not *equally* wrong: showing a dead job wastes a user's
    application, while hiding a live one costs them an opportunity they never
    knew existed.

    `UNCERTAIN` is what keeps that choice from being forced.
    """

    OPEN = 0
    CLOSED = 1
    UNCERTAIN = 2

    @property
    def is_terminal(self) -> bool:
        """`CLOSED` is terminal for scheduling: it is why `listing_due_idx` is a
        partial index on `state <> 1` (architecture.md §4.2)."""
        return self is Liveness.CLOSED


class SourceClass(IntEnum):
    """How verifiable a source is, which decides what a probe can cost and how
    far its answer can be trusted (architecture.md §4.4, §6).

    Measured distribution over the corpus, **classified by apply URL**:
    A 6.8%, B 28.8%, C 64.4%, D 0%.  The majority is C, which is why the
    budget work in §7 exists at all.

    Classifying by the delivered `source` field instead gives A 8.5%, B 16.9%,
    C 61.0%, D 13.6% — and every one of those four numbers is wrong in a way
    that matters (Part 9).  The D bucket was entirely one label, `digest`,
    which names how a record was *delivered* rather than where it lives; and
    one of the records counted into A was an ATS page with no enumerable
    feed, which is a false close waiting to happen.
    """

    AUTHORITATIVE = 0  # ATS feed: one request lists every open req; absence proves closure
    SCRAPEABLE = 1  # direct page, no serious rate limit
    HARD = 2  # rate-limited or bot-protected — the majority
    UNKNOWN = 3  # not yet classified; treated as HARD until it is

    @property
    def proves_closure_by_absence(self) -> bool:
        """Only a feed that enumerates *all* open requisitions can treat absence
        as evidence.  Everything else can only observe one listing at a time,
        and a page that fails to load is not a closed job."""
        return self is SourceClass.AUTHORITATIVE


class ProbeKind(IntEnum):
    """What produced a verdict.  Stored in `listing_liveness.evidence`.

    Principle P7: every verdict carries its provenance.  When a job is removed
    from 100,000 decks, "why" has to be answerable from one row, without
    re-running anything.
    """

    UNCHECKED = 0  # never probed; the state a listing is ingested in

    ATS_FEED = 1  # absent from the board's open-req feed
    HTTP_GONE = 2  # 404 or 410 on the canonical URL
    SOFT_404 = 3  # HTTP 200, but redirected away from the job URL pattern
    STRUCTURED_DATA = 4  # schema.org JobPosting validThrough has passed
    CLOSED_PHRASE = 5  # the page itself says the role is no longer accepting
    HTTP_OK = 6  # the canonical URL still serves the posting
    NOT_MODIFIED = 7  # conditional request answered 304 — unchanged since last check

    USER_REPORT = 8  # a user told us they could not apply
    SURVIVAL_PRIOR = 9  # model estimate from age and source — orders, never decides

    NETWORK_ERROR = 10  # timeout, DNS, connection reset
    RATE_LIMITED = 11  # 429 or 403 — being blocked is not evidence of closure

    @property
    def can_prove_closure(self) -> bool:
        """Whether a verdict of this kind is allowed to be `CLOSED`.

        Enforced in `Verdict.__post_init__`, so the rule is not something each
        probe adapter has to remember.  The two exclusions are the ones that
        cost money when they are wrong:

        * `SURVIVAL_PRIOR` is a prediction.  Letting a model close a job makes
          the closure untraceable to any observation (P7) and means a job can
          be removed because of its age rather than its state.
        * `NETWORK_ERROR` and `RATE_LIMITED` are facts about *us*, not about the
          job.  A source that blocks us would otherwise look like a source whose
          jobs all closed at once.
        """
        return self not in _CANNOT_CLOSE

    @property
    def is_failure(self) -> bool:
        """Failures drive `consecutive_fail` and backoff (architecture.md §8)."""
        return self in {ProbeKind.NETWORK_ERROR, ProbeKind.RATE_LIMITED}


_CANNOT_CLOSE = frozenset(
    {
        ProbeKind.UNCHECKED,
        ProbeKind.HTTP_OK,
        ProbeKind.NOT_MODIFIED,
        ProbeKind.SURVIVAL_PRIOR,
        ProbeKind.NETWORK_ERROR,
        ProbeKind.RATE_LIMITED,
    }
)


class RollupRule(IntEnum):
    """Which rule of the §4.3 precedence decided a job's verdict.

    Stored in `job_liveness.decided_by`.  The schema comment calls this "which
    listing/probe drove the verdict"; the rule number is the more useful of the
    two, because the probe kind is already on the listing row and the rule is
    not recoverable from anything else.  `JobVerdict` carries the deciding
    listing id alongside it, so nothing is lost.

    Numbered to match the order of the table in §4.3, so the stored value reads
    the same way the document does.
    """

    ATS_AUTHORITY = 1  # a Tier-A feed dropped the requisition
    USER_REPORTS = 2  # enough users reported they could not apply
    ALL_LISTINGS_CLOSED = 3  # every copy we know of is closed
    FRESH_OPEN_LISTING = 4  # at least one copy was open within its TTL
    NO_EVIDENCE = 5  # nothing recent enough to stand on
