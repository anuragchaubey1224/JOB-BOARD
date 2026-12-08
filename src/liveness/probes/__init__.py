"""Verification: one interface, adapters per tier.

    A  ATS feed      one request settles a whole board; absence proves closure
    B  HTTP probe    one request per listing; 404, soft-404, validThrough, phrase
    C  survival prior  free, and never closes anything

Imports `domain` and nothing else of ours. No configuration, no store, no
clock it did not receive — so every test here runs off a saved fixture and
none of them touch the network. A probe suite that makes real requests is a
rate-limit incident waiting for a CI schedule, on exactly the sources that
block.
"""

from liveness.probes.ats import (
    FEEDS,
    AshbyFeed,
    BoardFeed,
    BoardSnapshot,
    GreenhouseFeed,
    LeverFeed,
    snapshot_from_payload,
    sweep_board,
    unreachable_board,
)
from liveness.probes.http import Fetcher, FetchFailed, HttpxFetcher, Response
from liveness.probes.prior import prior_verdict, staleness_risk, survival_probability
from liveness.probes.probe import HttpProbe
from liveness.probes.registry import feed_for, is_batchable
from liveness.probes.signals import PageContext, Reading, decide

__all__ = [
    "FEEDS",
    "AshbyFeed",
    "BoardFeed",
    "BoardSnapshot",
    "FetchFailed",
    "Fetcher",
    "GreenhouseFeed",
    "HttpProbe",
    "HttpxFetcher",
    "LeverFeed",
    "PageContext",
    "Reading",
    "Response",
    "decide",
    "feed_for",
    "is_batchable",
    "prior_verdict",
    "snapshot_from_payload",
    "staleness_risk",
    "survival_probability",
    "sweep_board",
    "unreachable_board",
]
