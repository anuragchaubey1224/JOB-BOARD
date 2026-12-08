"""The Tier-B probe end to end, against a fetcher that reads fixtures."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from liveness.domain.enums import Liveness, ProbeKind, SourceClass
from liveness.domain.models import Listing
from liveness.probes.http import FetchFailed, Response
from liveness.probes.probe import HttpProbe

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
JOB_URL = "https://www.linkedin.com/jobs/view/3912345678"


class RecordingFetcher:
    """Returns a prepared response and remembers what it was asked."""

    def __init__(self, response: Response | Exception) -> None:
        self._response = response
        self.calls: list[dict[str, object]] = []

    async def get(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> Response:
        self.calls.append({"url": url, "etag": etag, "last_modified": last_modified})
        if isinstance(self._response, Exception):
            raise self._response
        return self._response


def listing(**overrides) -> Listing:
    fields = {
        "stable_job_id": "linkedin:1",
        "job_key": "job1",
        "source": "linkedin",
        "source_class": SourceClass.HARD,
        "apply_url": JOB_URL,
    }
    return Listing(**{**fields, **overrides})


# --------------------------------------------------------------- verdicts


async def test_a_soft_404_becomes_a_closed_verdict(html) -> None:
    fetcher = RecordingFetcher(
        Response(
            status=200,
            final_url="https://www.linkedin.com/jobs/collections/recommended",
            text=html("linkedin_soft_404.html"),
            elapsed_ms=412,
        )
    )

    verdict = await HttpProbe(fetcher).check(listing(), now=NOW)

    assert verdict.state is Liveness.CLOSED
    assert verdict.kind is ProbeKind.SOFT_404
    assert verdict.detail["latency_ms"] == 412
    assert "collections" in verdict.detail["final_url"]


async def test_a_live_posting_becomes_an_open_verdict(html) -> None:
    fetcher = RecordingFetcher(
        Response(status=200, final_url=JOB_URL, text=html("linkedin_live.html"))
    )
    verdict = await HttpProbe(fetcher).check(listing(), now=NOW)
    assert verdict.state is Liveness.OPEN
    assert verdict.kind is ProbeKind.HTTP_OK


async def test_a_failed_request_produces_uncertainty_not_an_exception() -> None:
    """The sweeper needs a row to back off on, not an exception to swallow.
    `Verdict` would refuse a closure here anyway; returning UNCERTAIN
    explicitly is what makes the failure countable."""
    probe = HttpProbe(RecordingFetcher(FetchFailed("connection reset")))

    verdict = await probe.check(listing(), now=NOW)

    assert verdict.state is Liveness.UNCERTAIN
    assert verdict.kind is ProbeKind.NETWORK_ERROR
    assert verdict.is_failure
    assert "connection reset" in verdict.detail["error"]


async def test_a_probe_never_returns_closed_from_a_failure() -> None:
    """The invariant that matters most, checked at the layer that would break
    it: the sources most likely to fail carry 61% of apply URLs."""
    for failure in (FetchFailed("timeout"), FetchFailed("dns")):
        verdict = await HttpProbe(RecordingFetcher(failure)).check(listing(), now=NOW)
        assert verdict.state is not Liveness.CLOSED


# --------------------------------------------------------------- conditional requests


async def test_stored_validators_are_sent_so_an_unchanged_page_costs_a_304() -> None:
    """Not an optimisation detail. A 304 is a fraction of a full fetch, and on
    a system whose binding constraint is per-source quota rather than compute,
    that is the difference between checking a source once a day and four
    times."""
    fetcher = RecordingFetcher(Response(status=304, final_url=JOB_URL))

    verdict = await HttpProbe(fetcher).check(
        listing(etag='W/"abc123"', last_modified="Wed, 01 Oct 2026 10:00:00 GMT"), now=NOW
    )

    assert fetcher.calls[0]["etag"] == 'W/"abc123"'
    assert fetcher.calls[0]["last_modified"] == "Wed, 01 Oct 2026 10:00:00 GMT"
    assert verdict.state is Liveness.OPEN
    assert verdict.kind is ProbeKind.NOT_MODIFIED


async def test_new_validators_are_carried_back_for_the_next_check(html) -> None:
    fetcher = RecordingFetcher(
        Response(
            status=200,
            final_url=JOB_URL,
            text=html("linkedin_live.html"),
            headers={"ETag": 'W/"xyz"', "Last-Modified": "Thu, 04 Dec 2026 08:00:00 GMT"},
        )
    )

    verdict = await HttpProbe(fetcher).check(listing(), now=NOW)

    assert verdict.detail["etag"] == 'W/"xyz"'
    assert verdict.detail["last_modified"] == "Thu, 04 Dec 2026 08:00:00 GMT"


async def test_a_listing_with_no_validators_sends_none() -> None:
    fetcher = RecordingFetcher(Response(status=200, final_url=JOB_URL, text="ok"))
    await HttpProbe(fetcher).check(listing(), now=NOW)
    assert fetcher.calls[0]["etag"] is None
    assert fetcher.calls[0]["last_modified"] is None


# --------------------------------------------------------------- shape


async def test_the_probe_holds_no_state_between_listings(html) -> None:
    """One instance serves every source. What differs per source is a URL
    pattern, and that is data, not a subclass."""
    fetcher = RecordingFetcher(
        Response(status=200, final_url=JOB_URL, text=html("linkedin_live.html"))
    )
    probe = HttpProbe(fetcher)
    before = dict(vars(probe))

    for i in range(3):
        await probe.check(listing(stable_job_id=f"linkedin:{i}"), now=NOW)

    assert dict(vars(probe)) == before


async def test_a_probe_asks_for_the_apply_url_and_nothing_else() -> None:
    fetcher = RecordingFetcher(Response(status=200, final_url=JOB_URL, text="ok"))
    await HttpProbe(fetcher).check(listing(), now=NOW)
    assert [call["url"] for call in fetcher.calls] == [JOB_URL]


@pytest.mark.parametrize("status", [200, 304, 404, 429, 500])
async def test_every_verdict_is_timestamped_by_the_caller(status: int) -> None:
    """The probe takes its clock as an argument so a replay harness can run
    history without the verdicts drifting to today."""
    fetcher = RecordingFetcher(Response(status=status, final_url=JOB_URL, text="x"))
    verdict = await HttpProbe(fetcher).check(listing(), now=NOW)
    assert verdict.observed_at == NOW


# --------------------------------------------------------------- isolation


def test_the_network_lives_in_exactly_one_module() -> None:
    """`httpx` appears in `probes/http.py` and nowhere else, which is what lets
    every other probe module be tested without a socket. The signal functions
    are pure, the ATS sweep takes a payload, and `HttpProbe` takes a `Fetcher`.
    The one module that cannot be tested offline is the one with nothing in it
    but the call."""
    import pathlib

    import liveness.probes as probes_pkg

    root = pathlib.Path(probes_pkg.__file__).parent
    importers = sorted(path.name for path in root.glob("*.py") if "httpx" in path.read_text())
    assert importers == ["http.py"]
