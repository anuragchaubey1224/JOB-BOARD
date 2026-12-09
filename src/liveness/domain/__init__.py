"""Pure domain logic: identity, verdicts, and the rollup.

Imports nothing from the rest of this package, and nothing that performs IO.
That is what makes the two claims this layer carries checkable as unit tests
rather than as integration tests — the rollup precedence of architecture.md
§4.3, and the identity rules that R2 depends on.

`tests/test_architecture.py` enforces it.
"""

from liveness.domain.enums import Liveness, ProbeKind, RollupRule, SourceClass
from liveness.domain.identity import (
    company_key,
    job_key,
    location_key,
    resolve_or_mint,
    same_company,
    stable_job_id,
    title_key,
)
from liveness.domain.models import (
    Job,
    JobVerdict,
    Listing,
    ListingObservation,
    SourcePolicy,
    Verdict,
)
from liveness.domain.rollup import roll_up

__all__ = [
    "Job",
    "JobVerdict",
    "Listing",
    "ListingObservation",
    "Liveness",
    "ProbeKind",
    "RollupRule",
    "SourceClass",
    "SourcePolicy",
    "Verdict",
    "company_key",
    "job_key",
    "location_key",
    "resolve_or_mint",
    "roll_up",
    "same_company",
    "stable_job_id",
    "title_key",
]
