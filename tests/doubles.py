"""Test doubles shared by the parts that drive the store and the network.

Parts 6 and 7 both claim listings, probe them, and write verdicts back — the
sweeper on a budget it allocated, preflight on a click it was handed. They
need the same three doubles, so the doubles live here rather than in either
part's conftest.

The store double lives here rather than in `src/` on purpose. `store/memory.py`
explains why there is no in-memory `LivenessStore` shipped: the real one's
guarantees are transactional, and an in-memory copy of a transaction is a
convincing lie. What these parts need tested is ordering and restraint — what
they claim, what they spend, what they write — and for that a recorder is the
right tool. The transactional claims are tested against Postgres in
the `*_integration.py` suites.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from liveness.domain.enums import Liveness, SourceClass
from liveness.domain.models import (
    DeckItem,
    JobVerdict,
    Listing,
    SourcePolicy,
    Verdict,
)
from liveness.domain.rollup import RollupRule
from liveness.probes.http import Response
from liveness.store.ports import Claim, StoreMetrics, VerdictApplied

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


# --------------------------------------------------------------- policies


def policy(source: str = "linkedin", **overrides) -> SourcePolicy:
    fields = {
        "source": source,
        "source_class": SourceClass.HARD,
        "rps_limit": 2.0,
        "daily_limit": 5_000,
        "lambda_per_day": 0.02,
        "min_ttl_s": 900,
        "max_ttl_s": 1_209_600,
    }
    return SourcePolicy(**{**fields, **overrides})


GREENHOUSE = policy(
    "greenhouse",
    source_class=SourceClass.AUTHORITATIVE,
    rps_limit=2.0,
    lambda_per_day=0.004,
    max_ttl_s=86_400,
)


def claim(
    n: int = 1,
    *,
    source: str = "linkedin",
    board: str | None = None,
    source_class: SourceClass = SourceClass.HARD,
    impressions: int = 100,
    consecutive_fail: int = 0,
) -> Claim:
    return Claim(
        listing=Listing(
            stable_job_id=f"{source}:{n}",
            job_key=f"jobkey{n:010d}",
            source=source,
            source_class=source_class,
            apply_url=f"https://{source}.example/jobs/{n}",
            ats_board=board,
            ats_req_id=str(n) if board else None,
        ),
        impressions=impressions,
        consecutive_fail=consecutive_fail,
    )


# --------------------------------------------------------------- store double


class RecordingStore:
    """Enough `LivenessStore` for the sweeper, and a record of what it asked."""

    def __init__(
        self,
        claims: Sequence[Claim] = (),
        *,
        policies: Sequence[SourcePolicy] = (),
        impressions: Mapping[str, list[float]] | None = None,
    ) -> None:
        self._queue = list(claims)
        # Kept whole as well as queued: `claim_due` consumes, `claim` does not.
        self._all = list(claims)
        self.decks: dict[str, list[DeckItem]] = {}
        self.reports: dict[str, set[str]] = {}
        self.known_jobs: set[str] = {c.listing.job_key for c in claims}
        self._policies = list(policies)
        self._impressions = dict(impressions or {})
        self.state: dict[str, Liveness] = {}
        self.applied: list[tuple[str, Verdict, datetime]] = []
        self.claim_calls: list[dict[str, object]] = []
        self.impressions_calls: list[str] = []

    async def source_policies(self) -> list[SourcePolicy]:
        # Sorted, as the real query is: a cycle visits sources in a stable
        # order so a crash loop cannot starve the ones at the back.
        return sorted(self._policies, key=lambda p: p.source)

    async def impressions_for(self, source: str, *, limit: int = 100_000) -> list[float]:
        self.impressions_calls.append(source)
        return self._impressions.get(source, [])

    async def claim_due(
        self, source: str, *, limit: int, lease_s: int, now: datetime | None = None
    ) -> list[Claim]:
        self.claim_calls.append({"source": source, "limit": limit, "lease_s": lease_s})
        taken = [c for c in self._queue if c.listing.source == source][:limit]
        self._queue = [c for c in self._queue if c not in taken]
        return taken

    async def claim(self, stable_job_id: str) -> Claim | None:
        self.claim_calls.append({"stable_job_id": stable_job_id})
        return next((c for c in self._all if c.listing.stable_job_id == stable_job_id), None)

    async def deck(self, deck_id: str) -> list[DeckItem]:
        return list(self.decks.get(deck_id, []))

    async def job_verdict(self, job_key: str) -> JobVerdict | None:
        state = self.state.get(job_key)
        if state is None:
            return None
        return JobVerdict(
            state=state,
            rule=RollupRule.ATS_AUTHORITY,
            closed_at=NOW if state is Liveness.CLOSED else None,
        )

    async def closed_among(self, job_keys: Sequence[str]) -> set[str]:
        return {k for k in job_keys if self.state.get(k) is Liveness.CLOSED}

    async def record_user_report(self, job_key: str, user_id: str) -> int:
        # Postgres refuses this through the foreign key; the double has to
        # refuse it too, or an API test would pass against a store that
        # accepts reports for jobs that do not exist.
        if job_key not in self.known_jobs:
            raise KeyError(job_key)
        self.reports.setdefault(job_key, set()).add(user_id)
        return len(self.reports[job_key])

    async def reroll(self, job_key: str, *, now: datetime | None = None) -> VerdictApplied:
        if job_key not in self.known_jobs:
            raise KeyError(job_key)
        before = self.state.get(job_key, Liveness.UNCERTAIN)
        closed = len(self.reports.get(job_key, ())) >= 2
        after = Liveness.CLOSED if closed else before
        self.state[job_key] = after
        return VerdictApplied(
            job_key=job_key,
            before=before,
            after=JobVerdict(
                state=after,
                rule=RollupRule.USER_REPORTS,
                closed_at=NOW if after is Liveness.CLOSED else None,
            ),
            changed=before is not after,
        )

    async def hazard_exposure(self) -> dict[str, tuple[int, float]]:
        return {}

    async def company_keys(self) -> list[str]:
        return sorted({c.listing.job_key for c in self._all})

    async def metrics(self, *, now: datetime | None = None) -> StoreMetrics:
        return StoreMetrics(
            jobs_total=len(self.known_jobs),
            jobs_by_state={"open": 0, "closed": 0, "uncertain": len(self.known_jobs)},
            listings_total=len(self._all),
            verdict_coverage=0.0,
            overdue_listings=0,
            sweeper_lag_s_p95=0.0,
            probes_24h_by_source={},
            expected_stale_impression_rate=0.00095,
            quota_utilisation={},
            verdicts_by_rule={},
            closure_detection_lag_s_p50=0.0,
            closure_detection_lag_s_p95=0.0,
        )

    async def apply_verdict(
        self,
        stable_job_id: str,
        verdict: Verdict,
        *,
        next_check_at: datetime,
        now: datetime | None = None,
    ) -> VerdictApplied:
        self.applied.append((stable_job_id, verdict, next_check_at))
        job_key = f"jobkey{stable_job_id.split(':')[1]:0>10}"
        before = self.state.get(job_key, Liveness.UNCERTAIN)
        self.state[job_key] = verdict.state
        rolled = JobVerdict(
            state=verdict.state,
            rule=RollupRule.ATS_AUTHORITY,
            decided_by=stable_job_id,
            closed_at=verdict.observed_at if verdict.state is Liveness.CLOSED else None,
        )
        return VerdictApplied(
            job_key=job_key, before=before, after=rolled, changed=before is not verdict.state
        )

    # -- what the sweeper wrote, in the shape assertions want ------------- #

    @property
    def verdicts(self) -> dict[str, Verdict]:
        return {job_id: verdict for job_id, verdict, _ in self.applied}

    def next_check_for(self, stable_job_id: str) -> datetime:
        return next(at for jid, _, at in self.applied if jid == stable_job_id)

    def ttl_for(self, stable_job_id: str) -> float:
        return (self.next_check_for(stable_job_id) - NOW).total_seconds()


# --------------------------------------------------------------- fetcher double


class ScriptedFetcher:
    """Answers by URL. Anything unscripted is a programming error, not a 404."""

    def __init__(self, responses: Mapping[str, Response | Exception] | None = None) -> None:
        self._responses = dict(responses or {})
        self.urls: list[str] = []

    def script(self, url: str, answer: Response | Exception) -> None:
        self._responses[url] = answer

    async def get(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> Response:
        self.urls.append(url)
        try:
            answer = self._responses[url]
        except KeyError:  # pragma: no cover - a test bug, surfaced loudly
            raise AssertionError(f"no scripted response for {url}") from None
        if isinstance(answer, Exception):
            raise answer
        return answer


def ok(url: str, body: str = "<html>still hiring</html>") -> Response:
    return Response(status=200, final_url=url, text=body)


# --------------------------------------------------------------- clocks


class Ticking:
    """A monotonic clock that advances a second per read.

    A second is more than any source's bucket needs to refill one token, so a
    test using this is explicitly saying "quota is not what I am testing".
    `Frozen` is the opposite statement.
    """

    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t


class Frozen:
    """No time passes, so the bucket only ever holds its initial burst."""

    def __call__(self) -> float:
        return 0.0
