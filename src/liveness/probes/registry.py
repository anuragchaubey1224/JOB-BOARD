"""Which probe answers for which source.

Driven by the source's class, which lives in `source_policy` as data. A source
moving from scraped to authoritative — because someone found its ATS board —
should be a row update, not a deploy (§4.4).

There is no probe for Tier C that differs from Tier B. The difference between
them is not *how* they are checked but how much quota they have and how often,
and that is the scheduler's business. Putting a third adapter here would be a
class that exists to express a number.
"""

from __future__ import annotations

from typing import Protocol

from liveness.domain.enums import SourceClass
from liveness.domain.models import Listing, Verdict
from liveness.probes.ats import FEEDS, BoardFeed


class ListingProbe(Protocol):
    async def check(self, listing: Listing) -> Verdict: ...


def feed_for(source: str) -> BoardFeed | None:
    """The board feed for a source, if it has one.

    `None` is the normal case: 8.5% of apply URLs in the measured corpus were
    on a source with a feed.
    """
    return FEEDS.get(source)


def is_batchable(listing: Listing) -> bool:
    """Whether this listing is settled by a board sweep rather than its own request.

    Both conditions are required. A listing can be on an authoritative source
    and still lack the board token, in which case it has to be probed like
    anything else — and `Listing` already refuses to be built that way, so this
    is a check on configuration rather than on data.
    """
    return (
        listing.source_class is SourceClass.AUTHORITATIVE
        and listing.ats_board is not None
        and listing.source in FEEDS
    )
