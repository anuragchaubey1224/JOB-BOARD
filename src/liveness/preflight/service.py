"""Preflight — the highest-value probe in the system (§5.4).

One synchronous probe when the user presses Apply, and again **before a
tailoring session starts**.  That second placement is the whole argument: on a
platform whose core workflow is per-job resume tailoring, the cost of a
false-open is not a wasted click, it is a wasted tailoring session.  The probe
belongs at the start of the expensive thing, not only at the end.

Volume is small because it is gated by real intent — 50,000 probes/day at a 5%
apply rate, about 5% of a full sweep — and §5.6's freshness budget cuts that
by a further 1.8x.

**Preflight is a producer, not only a consumer.**  Every verdict it reaches is
written back and pushes `next_check_at` forward on the same rule the sweeper
uses.  So user clicks keep hot jobs fresh for free, and the sweeper's budget
is freed for the cold tail — which is precisely where the sqrt-rule spends
least and staleness accumulates most.
"""

from __future__ import annotations

import logging
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from liveness.domain.enums import Liveness
from liveness.domain.models import SourcePolicy
from liveness.preflight.freshness import Budget, Reason, Ruling, should_probe
from liveness.preflight.singleflight import SingleFlight
from liveness.probes.http import Fetcher
from liveness.probes.probe import HttpProbe
from liveness.scheduler.policy import interval_after_probe
from liveness.store.ports import Claim, LivenessStore
from liveness.store.writer import LivenessWriter

logger = logging.getLogger(__name__)


class UnknownListing(KeyError):
    """Preflight was asked about a listing that is not in the store."""


@dataclass(frozen=True, slots=True)
class PreflightResult:
    """What the caller needs to decide whether to open the Apply link.

    `state` is the **listing's**, not the job's rollup, and deliberately so:
    preflight answers "can this person apply through this link", which is a
    question about one source's copy. A job open elsewhere is no help to
    someone staring at a dead URL.

    `job_closed` carries the other half — whether this write closed the job
    for everyone — because the caller that just made a user wait is also the
    one best placed to say "and we have removed it from your board".
    """

    stable_job_id: str
    job_key: str
    state: Liveness
    probed: bool
    reason: Reason
    joined: bool = False
    checked_at: datetime | None = None
    job_closed: bool = False

    @property
    def applyable(self) -> bool:
        """Deliberately true for UNCERTAIN.

        P3 again: three states, never two. Blocking an application because the
        system could not reach a page would be the system's failure charged to
        the user. The caller should warn, not refuse — and `state` is right
        there to warn with.
        """
        return self.state is not Liveness.CLOSED


@dataclass(slots=True)
class PreflightCounters:
    """§10's metric lines. Kept on the service because the rate of each is the
    thing that says whether `F` is set right."""

    requests: int = 0
    probed: int = 0
    joined: int = 0
    failures: int = 0
    closures: int = 0
    by_reason: dict[Reason, int] = field(default_factory=dict)

    def record(self, result: PreflightResult, *, failed: bool) -> None:
        self.requests += 1
        self.by_reason[result.reason] = self.by_reason.get(result.reason, 0) + 1
        if result.probed:
            self.probed += 1
        if result.joined:
            self.joined += 1
        if failed:
            self.failures += 1
        if result.job_closed:
            self.closures += 1

    @property
    def probe_rate(self) -> float:
        """The number §5.6 is about: 1.0 means `F` is buying nothing."""
        return self.probed / self.requests if self.requests else 0.0


class PreflightService:
    def __init__(
        self,
        store: LivenessStore,
        writer: LivenessWriter,
        fetcher: Fetcher,
        *,
        k_for: Callable[[str], float],
        policies: Callable[[str], SourcePolicy],
        budget: Budget | None = None,
        singleflight: SingleFlight | None = None,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._store = store
        self._writer = writer
        self._probe = HttpProbe(fetcher)
        # `k` and the policy are looked up rather than held, because both are
        # refreshed on the sweeper's cycle and preflight runs in a different
        # process. Holding a copy would mean a policy change took effect in
        # one of them and not the other.
        self._k_for = k_for
        self._policies = policies
        self._budget = budget
        self._flight = singleflight or SingleFlight()
        self._jitter = jitter
        self.counters = PreflightCounters()

    async def check(self, stable_job_id: str, *, now: datetime | None = None) -> PreflightResult:
        """Answer for one listing, probing only if §5.6 says it is worth it."""
        moment = now or datetime.now(UTC)

        claim = await self._store.claim(stable_job_id)
        if claim is None:
            raise UnknownListing(stable_job_id)

        ruling = should_probe(
            state=claim.state,
            source_class=claim.listing.source_class,
            last_checked_at=claim.last_checked_at,
            now=moment,
            budget=self._budget,
        )
        if not ruling.probe:
            result = _trusted(claim, ruling)
            self.counters.record(result, failed=False)
            return result

        probed, joined = await self._flight.do(
            stable_job_id, lambda: self._probe_and_write(claim, moment)
        )
        result = PreflightResult(
            stable_job_id=stable_job_id,
            job_key=claim.listing.job_key,
            state=probed.state,
            probed=True,
            reason=ruling.reason,
            joined=joined,
            checked_at=probed.checked_at,
            job_closed=probed.job_closed,
        )
        self.counters.record(result, failed=probed.failed)
        return result

    # ------------------------------------------------------------------ #

    async def _probe_and_write(self, claim: Claim, now: datetime) -> _Probed:
        """The work one caller does and the rest wait for.

        Note what is *not* here: a try/except that falls back to the stored
        state. `HttpProbe` already turns a failure into UNCERTAIN, and
        swallowing it here would hand the user a confident OPEN built out of a
        timeout — which is the single error this whole system is designed to
        make impossible.
        """
        verdict = await self._probe.check(claim.listing, now=now)
        policy = self._policies(claim.listing.source)
        interval = interval_after_probe(
            is_failure=verdict.is_failure,
            impressions=claim.impressions,
            consecutive_fail=claim.consecutive_fail,
            k=self._k_for(claim.listing.source),
            min_ttl_s=policy.min_ttl_s,
            max_ttl_s=policy.max_ttl_s,
            jitter=self._jitter(),
        )
        applied = await self._writer.apply(
            claim.stable_job_id,
            verdict,
            next_check_at=now + timedelta(seconds=interval),
            now=now,
        )
        if applied.changed and applied.after.state is Liveness.CLOSED:
            logger.info("preflight closed %s via %s", applied.job_key, claim.stable_job_id)
        return _Probed(
            state=verdict.state,
            checked_at=verdict.observed_at,
            failed=verdict.is_failure,
            job_closed=applied.changed and applied.after.state is Liveness.CLOSED,
        )


@dataclass(frozen=True, slots=True)
class _Probed:
    state: Liveness
    checked_at: datetime
    failed: bool
    job_closed: bool


def _trusted(claim: Claim, ruling: Ruling) -> PreflightResult:
    return PreflightResult(
        stable_job_id=claim.stable_job_id,
        job_key=claim.listing.job_key,
        state=claim.state,
        probed=False,
        reason=ruling.reason,
        checked_at=claim.last_checked_at,
    )
