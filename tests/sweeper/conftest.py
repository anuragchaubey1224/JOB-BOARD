"""Doubles for the sweeper's three collaborators.

The store double lives here rather than in `src/` on purpose. `store/memory.py`
explains why there is no in-memory `LivenessStore` shipped: the real one's
guarantees are transactional, and an in-memory copy of a transaction is a
convincing lie. What the sweeper needs tested is ordering and restraint — what
it claims, what it spends, what it writes — and for that a recorder in the test
tree is the right tool. The transactional claims are tested against Postgres in
`test_sweep_integration.py`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta

import pytest

from liveness.domain.enums import Liveness, ProbeKind, SourceClass
from liveness.domain.models import JobVerdict, Listing, SourcePolicy, Verdict
from liveness.domain.rollup import RollupRule
from liveness.probes.http import FetchFailed, Response
from liveness.store.memory import InMemoryLivenessCache
from liveness.store.ports import Claim, VerdictApplied
from liveness.store.writer import LivenessWriter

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


# --------------------------------------------------------------- fixtures


@pytest.fixture
def cache() -> InMemoryLivenessCache:
    return InMemoryLivenessCache()


@pytest.fixture
def writer_for(cache):
    def build(store) -> LivenessWriter:
        return LivenessWriter(store, cache)

    return build


__all__ = [
    "GREENHOUSE",
    "NOW",
    "FetchFailed",
    "Frozen",
    "ProbeKind",
    "RecordingStore",
    "Response",
    "ScriptedFetcher",
    "Ticking",
    "claim",
    "ok",
    "policy",
    "timedelta",
]
