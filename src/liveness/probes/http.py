"""The narrow view of HTTP this layer needs.

`Fetcher` exists so that no test touches the network and none of them import
httpx.  A probe suite that makes real requests is a rate-limit incident waiting
for a CI schedule, and the sources that matter here are the ones that block.

`Response` carries `final_url` as a first-class field rather than something to
dig out of a redirect chain, because soft-404 detection is a comparison between
the URL asked for and the URL arrived at — the single most important signal in
this layer, on the source that carries 56% of apply URLs.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

#: Sent on every probe. Generic on purpose: it identifies the client as
#: automated without carrying anything about the user whose click triggered it.
USER_AGENT = "liveness-checker/0.1 (+job posting liveness verification)"


@dataclass(frozen=True, slots=True)
class Response:
    status: int
    final_url: str
    text: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)
    elapsed_ms: int = 0

    def header(self, name: str) -> str | None:
        lowered = name.lower()
        for key, value in self.headers.items():
            if key.lower() == lowered:
                return value
        return None

    @property
    def redirected(self) -> bool:
        return False  # set by the caller comparing against the requested URL


class FetchFailed(Exception):
    """The request did not produce a response at all.

    A separate type because it is a fact about us, not about the job: a DNS
    failure, a reset connection and a timeout all mean the probe learned
    nothing, and nothing that learned nothing may close a job.
    """


class Fetcher(Protocol):
    async def get(
        self,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> Response:
        """Fetch a page, following redirects, with conditional headers.

        Conditional requests are not an optimisation detail here. A `304 Not
        Modified` costs a fraction of a full fetch, and on a system whose
        binding constraint is per-source quota rather than compute, that is
        the difference between checking a source once a day and four times.
        """
        ...


class HttpxFetcher:
    """The real one. Constructed by the composition root with its own client."""

    def __init__(self, client: object, *, max_redirects: int = 5) -> None:
        self._client = client
        self._max_redirects = max_redirects

    async def get(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> Response:
        import time

        import httpx

        headers = {"User-Agent": USER_AGENT}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        started = time.perf_counter()
        try:
            raw = await self._client.get(  # type: ignore[attr-defined]
                url, headers=headers, follow_redirects=True
            )
        except httpx.HTTPError as exc:
            raise FetchFailed(str(exc)) from exc

        return Response(
            status=raw.status_code,
            final_url=str(raw.url),
            text=raw.text if raw.status_code != 304 else "",
            headers=dict(raw.headers),
            elapsed_ms=int((time.perf_counter() - started) * 1000),
        )
