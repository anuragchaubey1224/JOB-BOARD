"""Part 9 — mapping a real delivered payload onto the liveness model.

An adapter is where a system meets data it did not design. Everything above
this layer works on `Job` and `Listing`, which are shaped by what probing and
scheduling need; this is the one place that knows what the upstream actually
sends, and the one place that has to be rewritten when that changes.
"""

from liveness.adapters.delivery import (
    Adapted,
    Classification,
    CompanyResolver,
    UnusableRecord,
    adapt,
    adapt_payload,
    classify,
    company_key,
    job_key_for,
    location_norm,
    title_norm,
)

__all__ = [
    "Adapted",
    "Classification",
    "CompanyResolver",
    "UnusableRecord",
    "adapt",
    "adapt_payload",
    "classify",
    "company_key",
    "job_key_for",
    "location_norm",
    "title_norm",
]
