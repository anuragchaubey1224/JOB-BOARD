"""Tier B: one request, one listing, one verdict."""

from __future__ import annotations

from datetime import UTC, datetime

from liveness.domain.enums import Liveness, ProbeKind
from liveness.domain.models import Listing, Verdict
from liveness.probes.http import Fetcher, FetchFailed
from liveness.probes.signals import PageContext, decide


class HttpProbe:
    """Fetches a listing's apply URL and reads what came back.

    Holds no state and no clock of its own beyond the one passed in, so the
    same instance serves every source. What differs per source is the URL
    pattern, and that is data (`patterns.py`), not a subclass.
    """

    def __init__(self, fetcher: Fetcher) -> None:
        self._fetcher = fetcher

    async def check(self, listing: Listing, *, now: datetime | None = None) -> Verdict:
        moment = now or datetime.now(UTC)

        try:
            response = await self._fetcher.get(
                listing.apply_url, etag=listing.etag, last_modified=listing.last_modified
            )
        except FetchFailed as exc:
            # The probe learned nothing. `Verdict` would refuse a CLOSED here
            # anyway; returning UNCERTAIN explicitly is how the sweeper gets a
            # row to back off on rather than an exception to swallow.
            return Verdict(
                state=Liveness.UNCERTAIN,
                kind=ProbeKind.NETWORK_ERROR,
                confidence=0.0,
                observed_at=moment,
                detail={"error": str(exc)[:500], "requested_url": listing.apply_url},
            )

        reading = decide(
            response,
            PageContext(requested_url=listing.apply_url, source=listing.source, now=moment),
        )

        detail = dict(reading.detail)
        detail["latency_ms"] = response.elapsed_ms
        # Carried back so the store can keep them for the next conditional
        # request. A 304 is a fraction of a full fetch, and on a system whose
        # binding constraint is per-source quota that is most of the budget.
        if (etag := response.header("ETag")) is not None:
            detail["etag"] = etag
        if (modified := response.header("Last-Modified")) is not None:
            detail["last_modified"] = modified

        return Verdict(
            state=reading.state,
            kind=reading.kind,
            confidence=reading.confidence,
            observed_at=moment,
            detail=detail,
        )
