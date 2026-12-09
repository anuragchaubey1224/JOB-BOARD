"""The adapter against the real delivered payload, when one is available.

The measured corpus is private, so this suite cannot ship with it — point
`LIVENESS_CORPUS` at a delivery JSON file and these run; leave it unset and
they skip. Everything they assert is also asserted against the committed
fixture beside them; what this adds is the one thing a fixture cannot, which
is that the shapes in that fixture are the shapes the real payload has.
"""

from __future__ import annotations

import json
import os
import pathlib
from datetime import UTC, datetime

import pytest

from liveness.adapters.delivery import adapt_payload, iter_records
from liveness.domain.enums import SourceClass

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)

_path = os.environ.get("LIVENESS_CORPUS")
pytestmark = pytest.mark.skipif(
    not _path or not pathlib.Path(_path).exists(),
    reason="set LIVENESS_CORPUS to a delivery payload to run these",
)


@pytest.fixture
def corpus() -> dict:
    return json.loads(pathlib.Path(_path).read_text())  # type: ignore[arg-type]


def test_every_delivered_record_maps(corpus) -> None:
    """Nothing in the real payload is unusable. A rejection here is a shape
    the adapter has not met, and the point of running against real data is to
    find those before production does."""
    rows, rejected = adapt_payload(corpus, now=NOW)
    assert rejected == []
    assert len(rows) == len(list(iter_records(corpus)))


def test_classifying_by_url_leaves_nothing_unclassified(corpus) -> None:
    """The measured headline. By `source` label the corpus is 13.6% UNKNOWN —
    all of it `digest`, which is a delivery channel. By URL it is 0%, because
    every record has an apply URL and a host is a fact."""
    rows, _ = adapt_payload(corpus, now=NOW)
    assert [r for r in rows if r.listing.source_class is SourceClass.UNKNOWN] == []


def test_the_authoritative_listings_are_batchable(corpus) -> None:
    """Tier A is only cheap if listings group by board. Every authoritative
    listing must carry one, or absence-from-feed means nothing."""
    rows, _ = adapt_payload(corpus, now=NOW)
    tier_a = [r for r in rows if r.listing.source_class is SourceClass.AUTHORITATIVE]
    assert tier_a, "the corpus has no authoritative listings to check"
    assert all(r.listing.ats_board and r.listing.ats_req_id for r in tier_a)


def test_identity_collapses_at_least_as_well_as_it_separates(corpus) -> None:
    """Fewer jobs than listings, and never more. More would mean the resolver
    invented a distinction; the only direction worth watching is whether it
    merged something it should not have, which the fixture tests pin down."""
    rows, _ = adapt_payload(corpus, now=NOW)
    jobs = {r.job.job_key for r in rows}
    assert 0 < len(jobs) <= len(rows)
