"""One signal, one function.

Each of these answers a single question about a response and returns either a
reading or nothing. They are separate functions rather than branches of one
`check()` because each has its own failure mode and therefore needs its own
fixture: a status code test proves nothing about soft-404 detection, and a
soft-404 test proves nothing about reading `validThrough` out of JSON-LD.

`decide` runs them in a fixed order and takes the first that speaks. **The
order is the specification**, so it is a readable tuple rather than a chain of
`elif`.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from liveness.domain.enums import Liveness, ProbeKind
from liveness.probes.http import Response
from liveness.probes.patterns import (
    CLOSED_PHRASES,
    EXPIRY_DESTINATIONS,
    JOB_URL_PATTERNS,
    JSON_LD_BLOCK,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Reading:
    state: Liveness
    kind: ProbeKind
    confidence: float
    detail: Mapping[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PageContext:
    """What a signal needs to know beyond the response itself."""

    requested_url: str
    source: str
    now: datetime

    @property
    def job_url_pattern(self) -> re.Pattern[str] | None:
        return JOB_URL_PATTERNS.get(self.source)


Signal = Callable[[Response, PageContext], Reading | None]


# --------------------------------------------------------------------------- #
#  signals, in the order `decide` tries them
# --------------------------------------------------------------------------- #


def rate_limited(response: Response, _context: PageContext) -> Reading | None:
    """Being blocked is not evidence about the job.

    First in the order, before the status-code check, because `403` is both
    "forbidden" and the most common shape of "we noticed you are a bot". A
    source that starts blocking us would otherwise look like a source whose
    every job closed at once — and these are the sources carrying most of the
    corpus.
    """
    if response.status in (401, 403, 429):
        return Reading(
            state=Liveness.UNCERTAIN,
            kind=ProbeKind.RATE_LIMITED,
            confidence=0.0,
            detail={"http_status": response.status, "final_url": response.final_url},
        )
    return None


def gone(response: Response, _context: PageContext) -> Reading | None:
    """404 or 410 on the canonical URL. The unambiguous case."""
    if response.status in (404, 410):
        return Reading(
            state=Liveness.CLOSED,
            kind=ProbeKind.HTTP_GONE,
            confidence=0.98,
            detail={"http_status": response.status, "final_url": response.final_url},
        )
    return None


def server_error(response: Response, _context: PageContext) -> Reading | None:
    """5xx is the source having a bad day, not the job ending."""
    if response.status >= 500:
        return Reading(
            state=Liveness.UNCERTAIN,
            kind=ProbeKind.NETWORK_ERROR,
            confidence=0.0,
            detail={"http_status": response.status},
        )
    return None


def not_modified(response: Response, _context: PageContext) -> Reading | None:
    """304: the page we last read as open has not changed since.

    Confidence is below a full fetch on purpose. `304` is a statement about
    the bytes, and a source that leaves an expired posting byte-identical
    would produce one — so this is evidence the page still says what it said,
    which is a slightly weaker claim than evidence the job is open.
    """
    if response.status == 304:
        return Reading(
            state=Liveness.OPEN,
            kind=ProbeKind.NOT_MODIFIED,
            confidence=0.85,
            detail={"http_status": 304},
        )
    return None


def soft_404(response: Response, context: PageContext) -> Reading | None:
    """200 OK, but we did not land on a job page.

    **The signal that matters most in this layer.** Expired postings on the
    largest source answer `200` and redirect to a jobs-collection page, so a
    checker that trusts status codes alone marks the majority of a real corpus
    as open forever — and does it silently, which is worse than failing.

    Two independent tests, and either is enough:

    * the final URL matches a known place expired postings land;
    * the final URL no longer matches what a job URL looks like on this source.

    Both need a pattern for the source. Without one this signal says nothing
    rather than guessing, because "this URL looks unfamiliar" is not evidence
    about a job and a wrong closure here is permanent.
    """
    if not (200 <= response.status < 300):
        return None

    for destination in EXPIRY_DESTINATIONS:
        if destination.search(response.final_url):
            return Reading(
                state=Liveness.CLOSED,
                kind=ProbeKind.SOFT_404,
                confidence=0.95,
                detail={
                    "http_status": response.status,
                    "final_url": response.final_url,
                    "requested_url": context.requested_url,
                    "matched": destination.pattern,
                },
            )

    pattern = context.job_url_pattern
    if pattern is None:
        return None
    if pattern.search(context.requested_url) and not pattern.search(response.final_url):
        return Reading(
            state=Liveness.CLOSED,
            kind=ProbeKind.SOFT_404,
            confidence=0.9,
            detail={
                "http_status": response.status,
                "final_url": response.final_url,
                "requested_url": context.requested_url,
                "matched": "redirected off the job URL pattern",
            },
        )
    return None


def expired_posting(response: Response, context: PageContext) -> Reading | None:
    """schema.org `JobPosting.validThrough` has passed.

    The employer's own machine-readable statement of when the posting stops
    being valid. Rare enough that it cannot be relied on, free enough that not
    reading it would be careless: it arrives in the same response.
    """
    valid_through = _valid_through(response.text)
    if valid_through is None:
        return None
    if valid_through >= context.now:
        return None
    return Reading(
        state=Liveness.CLOSED,
        kind=ProbeKind.STRUCTURED_DATA,
        confidence=0.92,
        detail={
            "http_status": response.status,
            "final_url": response.final_url,
            "valid_through": valid_through.isoformat(),
        },
    )


def closed_phrase(response: Response, _context: PageContext) -> Reading | None:
    """The page says so in words.

    Last of the closing signals and the weakest: a page can say this about a
    different role in a sidebar. It is kept because it is the only signal that
    works on a source which serves expired postings at the same URL with the
    same status code and no structured data — and that is a real shape.

    What limits the damage is the rollup rather than the confidence number: a
    Tier-C closure alone cannot remove a job, because rule 3 needs *every*
    listing closed and rule 1 belongs to the feeds.
    """
    if not (200 <= response.status < 300) or not response.text:
        return None
    for phrase in CLOSED_PHRASES:
        match = phrase.search(response.text)
        if match:
            return Reading(
                state=Liveness.CLOSED,
                kind=ProbeKind.CLOSED_PHRASE,
                confidence=0.8,
                detail={
                    "http_status": response.status,
                    "final_url": response.final_url,
                    "phrase": match.group(0)[:120],
                },
            )
    return None


def still_listed(response: Response, _context: PageContext) -> Reading | None:
    """Nothing said it was closed, and the page is where it should be."""
    if 200 <= response.status < 300:
        return Reading(
            state=Liveness.OPEN,
            kind=ProbeKind.HTTP_OK,
            confidence=0.9,
            detail={"http_status": response.status, "final_url": response.final_url},
        )
    return None


#: Tried in order; the first reading wins.
#:
#: Read top to bottom this is the whole policy of the HTTP probe:
#: blocked beats everything, then the unambiguous codes, then the three ways a
#: 200 can still mean "gone", and only then "it is open".
SIGNAL_ORDER: tuple[Signal, ...] = (
    rate_limited,
    gone,
    server_error,
    not_modified,
    soft_404,
    expired_posting,
    closed_phrase,
    still_listed,
)


def decide(response: Response, context: PageContext) -> Reading:
    """The first signal that speaks, or uncertainty."""
    for signal in SIGNAL_ORDER:
        reading = signal(response, context)
        if reading is not None:
            return reading
    return Reading(
        state=Liveness.UNCERTAIN,
        kind=ProbeKind.NETWORK_ERROR,
        confidence=0.0,
        detail={"http_status": response.status, "final_url": response.final_url},
    )


# --------------------------------------------------------------------------- #
#  JSON-LD
# --------------------------------------------------------------------------- #


def _valid_through(html: str) -> datetime | None:
    """Pull `validThrough` out of a JobPosting block, if there is one.

    Regex rather than a DOM. The only thing read out of a page is this block
    and a handful of phrases, and an HTML parser would be a dependency bought
    to avoid two regexes — on a page that is, in the failure case this module
    cares about, not the page we asked for anyway.
    """
    for block in JSON_LD_BLOCK.findall(html):
        try:
            payload = json.loads(block.strip())
        except (ValueError, TypeError):
            continue
        for node in _job_postings(payload):
            raw = node.get("validThrough")
            if isinstance(raw, str):
                parsed = _parse_iso(raw)
                if parsed is not None:
                    return parsed
    return None


def _job_postings(payload: object) -> list[dict[str, object]]:
    """Walk the shapes JSON-LD actually arrives in: a node, a list, a @graph."""
    found: list[dict[str, object]] = []
    stack: list[object] = [payload]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, dict):
            types = node.get("@type")
            names = types if isinstance(types, list) else [types]
            if "JobPosting" in names:
                found.append(node)
            graph = node.get("@graph")
            if graph is not None:
                stack.append(graph)
    return found


def _parse_iso(raw: str) -> datetime | None:
    """Tolerant of the forms sources actually emit, strict about timezone.

    A date with no timezone is read as UTC. Guessing is better than discarding
    the signal, and the error is at most a day on a field whose whole purpose
    is to be compared against today.
    """
    from datetime import UTC, date

    text = raw.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        try:
            parsed = datetime.combine(date.fromisoformat(text[:10]), datetime.min.time())
        except ValueError:
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
