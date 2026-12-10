"""Wire shapes.

Separate from the domain types on purpose.  `JobVerdict` and `GatedDeck` are
shaped by what the rollup and the gate need; a response is shaped by what a
client needs and is a thing you are then stuck with.  Keeping them apart means
a rename inside the domain is not a breaking API change, and an API field
nobody uses is not a field the rollup has to carry.
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class ShownJobOut(BaseModel):
    job_key: str
    rank: int
    promoted: bool = Field(description="took the place of a job removed as closed (§4.6 reserves)")


class DeckOut(BaseModel):
    deck_id: str
    items: list[ShownJobOut]
    removed: list[str] = Field(description="job keys dropped as closed")
    short: int = Field(description="places the reserves could not fill")
    source: str = Field(description="cache | store | unfiltered")
    verified: bool = Field(
        description=(
            "false only when neither store was reachable. Surface it rather "
            "than ignore it: a board honest about being unverified is a "
            "different product from one that silently pretends."
        )
    )


#: The ids `make demo` produces. They are deterministic — `stable_job_id`
#: comes from the payload and `job_key` is content-addressed from it — so
#: these stay correct across runs, and Swagger UI's "Try it out" works on the
#: first click instead of asking an interviewer to go and find an id.
#: `test_the_openapi_examples_resolve` fails if they ever stop resolving.
DEMO_DECK_ID = "demo-1"
DEMO_STABLE_JOB_ID = "cp0000000000002"
DEMO_JOB_KEY = "11c8d2d8a447e59c"


class PreflightIn(BaseModel):
    stable_job_id: str = Field(examples=[DEMO_STABLE_JOB_ID])


class PreflightOut(BaseModel):
    stable_job_id: str
    job_key: str
    state: str = Field(description="open | closed | uncertain")
    applyable: bool = Field(
        description=(
            "true for uncertain. Refusing an application because the system "
            "could not reach a page charges its failure to the user."
        )
    )
    probed: bool
    reason: str
    joined: bool = Field(description="answered by a probe another caller started")
    checked_at: datetime | None
    job_closed: bool = Field(description="this call removed the job for everyone")


class ReportIn(BaseModel):
    job_key: str = Field(examples=[DEMO_JOB_KEY])
    user_id: str = Field(
        examples=["you"],
        description="distinct users; reporting twice as the same user counts once",
    )


class ReportOut(BaseModel):
    job_key: str
    reports: int = Field(description="distinct users, not submissions")
    closed: bool = Field(description="this report crossed the threshold (§4.3 rule 2)")
    state: str


class MetricsOut(BaseModel):
    """§10's table, minus the row that cannot honestly be filled in.

    `false_close_rate` is the guardrail metric and it is **absent**: measuring
    it needs ground truth about jobs we declared closed, which nobody has.
    Reporting a zero there would be worse than reporting nothing.
    """

    jobs_total: int
    jobs_by_state: dict[str, int]
    listings_total: int
    verdict_coverage: float
    overdue_listings: int
    sweeper_lag_s_p95: float
    probes_24h_by_source: dict[str, int]
    expected_stale_impression_rate: float
    quota_utilisation: dict[str, float] = Field(
        description="probes used / daily_limit, per source (§10 cost row)"
    )
    verdicts_by_rule: dict[str, int] = Field(
        description="which §4.3 rule settled each verdict — P7 traceability, in aggregate"
    )
    closure_detection_lag_s_p50: float
    closure_detection_lag_s_p95: float = Field(
        description=(
            "observed window a closed job stayed visible — the empirical "
            "companion to expected_stale_impression_rate, which is modelled"
        )
    )
    preflight_requests: int
    preflight_probes: int
    preflight_probe_rate: float
    preflight_coalesced: int
    preflight_by_reason: dict[str, int]
