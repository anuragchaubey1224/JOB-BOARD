"""Tier A: one request answers for a whole company.

An applicant tracking system publishes every open requisition on a board. One
fetch therefore settles every listing on that board at once — including
listings on aggregators we cannot probe, and listings we have never seen.
That is the force multiplier in the whole design: §7.1 shows the budget is
bounded by per-source quota, and this tier spends almost none of it.

**Absence is evidence here, and nowhere else.** Every other probe observes one
listing and cannot tell "gone" from "I could not look". A feed enumerates the
complete set, so a requisition missing from it is a requisition the employer
has withdrawn.

**The asymmetry flips in this tier, and only here.** Everywhere else a wrong
closure is the expensive error because nothing afterwards looks at a closed job
to contradict it. Tier A listings *are* re-examined: §4.2 reopens a closed
listing when it reappears in a fresh feed. So an empty board that turns out to
have been a bad response repairs itself on the next sweep, which is why a
successful-but-empty feed is trusted rather than treated as suspicious.

What is *not* trusted is a feed that did not return 200. A 404 means the board
token is wrong or the company has left this ATS; a timeout means nothing at
all. Neither is a statement about any requisition, and closing a whole
company's postings on one is the largest single mistake available here.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from liveness.domain.enums import Liveness, ProbeKind
from liveness.domain.models import Listing, Verdict

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BoardSnapshot:
    """Every open requisition on one board, at one moment.

    Only ever constructed from a successful feed read. There is deliberately no
    way to represent a failed one: a snapshot that might be wrong would be a
    snapshot every caller has to remember to check.
    """

    board: str
    source: str
    open_req_ids: frozenset[str]
    fetched_at: datetime

    def lists(self, req_id: str | None) -> bool:
        return req_id is not None and req_id in self.open_req_ids


class BoardFeed(Protocol):
    """One ATS's public job-board API."""

    source: str

    def url(self, board: str) -> str: ...

    def open_req_ids(self, payload: object) -> set[str]: ...


# --------------------------------------------------------------------------- #
#  the three feeds
#
#  Shapes confirmed against live responses while writing this part, not
#  inferred: Greenhouse returns an object with a `jobs` list and integer ids,
#  Lever returns a bare array with UUID ids, Ashby returns an object with a
#  `jobs` list, UUID ids, and an `isListed` flag that presence alone does not
#  capture.  The fixtures under tests/probes/fixtures/ats are trimmed copies of
#  those real responses.
# --------------------------------------------------------------------------- #


class GreenhouseFeed:
    source = "greenhouse"

    def url(self, board: str) -> str:
        return f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs"

    def open_req_ids(self, payload: object) -> set[str]:
        if not isinstance(payload, dict):
            raise ValueError("greenhouse feed: expected an object")
        jobs = payload.get("jobs")
        if not isinstance(jobs, list):
            raise ValueError("greenhouse feed: no jobs array")
        return {str(job["id"]) for job in jobs if isinstance(job, dict) and "id" in job}


class LeverFeed:
    source = "lever"

    def url(self, board: str) -> str:
        return f"https://api.lever.co/v0/postings/{board}?mode=json"

    def open_req_ids(self, payload: object) -> set[str]:
        if not isinstance(payload, list):
            raise ValueError("lever feed: expected an array")
        return {str(job["id"]) for job in payload if isinstance(job, dict) and "id" in job}


class AshbyFeed:
    source = "ashby"

    def url(self, board: str) -> str:
        return f"https://api.ashbyhq.com/posting-api/job-board/{board}"

    def open_req_ids(self, payload: object) -> set[str]:
        """`isListed` matters: a posting can be in the feed and not published.

        Found by reading a real response rather than by assuming presence was
        the whole story. Treating an unlisted posting as open would keep a
        withdrawn role visible for as long as the ATS kept the record.
        """
        if not isinstance(payload, dict):
            raise ValueError("ashby feed: expected an object")
        jobs = payload.get("jobs")
        if not isinstance(jobs, list):
            raise ValueError("ashby feed: no jobs array")
        return {
            str(job["id"])
            for job in jobs
            if isinstance(job, dict) and "id" in job and job.get("isListed", True)
        }


FEEDS: dict[str, BoardFeed] = {
    feed.source: feed for feed in (GreenhouseFeed(), LeverFeed(), AshbyFeed())
}


def snapshot_from_payload(
    feed: BoardFeed, board: str, payload: object, *, fetched_at: datetime | None = None
) -> BoardSnapshot:
    return BoardSnapshot(
        board=board,
        source=feed.source,
        open_req_ids=frozenset(feed.open_req_ids(payload)),
        fetched_at=fetched_at or datetime.now(UTC),
    )


# --------------------------------------------------------------------------- #
#  turning a snapshot into verdicts
# --------------------------------------------------------------------------- #


def sweep_board(
    listings: Sequence[Listing], snapshot: BoardSnapshot, *, now: datetime | None = None
) -> list[tuple[Listing, Verdict]]:
    """One verdict per listing, from one feed read. Pure.

    Confidence is 1.0 in both directions, which no other probe in the system
    claims. It is warranted: the feed is the employer's own list of what is
    open, not an inference from a page that might not have been updated.
    """
    moment = now or datetime.now(UTC)
    results: list[tuple[Listing, Verdict]] = []

    for listing in listings:
        if listing.ats_board != snapshot.board:
            raise ValueError(
                f"{listing.stable_job_id} is on board {listing.ats_board!r}, "
                f"not {snapshot.board!r}; a snapshot settles one board only"
            )
        open_now = snapshot.lists(listing.ats_req_id)
        results.append(
            (
                listing,
                Verdict(
                    state=Liveness.OPEN if open_now else Liveness.CLOSED,
                    kind=ProbeKind.ATS_FEED,
                    confidence=1.0,
                    observed_at=moment,
                    detail={
                        "board": snapshot.board,
                        "req_id": listing.ats_req_id,
                        "open_reqs_on_board": len(snapshot.open_req_ids),
                    },
                ),
            )
        )

    closed = sum(1 for _listing, verdict in results if verdict.state is Liveness.CLOSED)
    if closed:
        logger.info(
            "board %s/%s: %d of %d listings absent from the feed",
            snapshot.source,
            snapshot.board,
            closed,
            len(results),
        )
    return results


def unreachable_board(
    listings: Iterable[Listing], reason: str, *, now: datetime | None = None
) -> list[tuple[Listing, Verdict]]:
    """What a failed feed read produces: uncertainty, for every listing on it.

    Separate from `sweep_board` so the failure path cannot share code with the
    success path and accidentally inherit its conclusions. There is no argument
    combination that turns this into a closure.
    """
    moment = now or datetime.now(UTC)
    return [
        (
            listing,
            Verdict(
                state=Liveness.UNCERTAIN,
                kind=ProbeKind.NETWORK_ERROR,
                confidence=0.0,
                observed_at=moment,
                detail={"board": listing.ats_board, "error": reason[:500]},
            ),
        )
        for listing in listings
    ]
