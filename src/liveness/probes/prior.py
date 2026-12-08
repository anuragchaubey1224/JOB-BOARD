"""Tier C: what age alone implies, and why it never decides anything.

A posting's chance of still being open decays with its age. That is free
information — no request, no quota — and it is genuinely useful for *ordering*:
the scheduler spends its budget where the expected harm is highest, and
expected harm is impressions multiplied by the chance of having closed since
the last check.

It is useless for *deciding*. A job removed because a model thought it was
probably gone by now has been removed for a reason that traces to no
observation, and principle P7 says every verdict carries its provenance. There
is no provenance here — only an exponent.

So this module returns UNCERTAIN, always. `Verdict` enforces the same rule
independently, which is deliberate belt and braces: the invariant is worth
more than the line of code it costs twice.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

from liveness.domain.enums import Liveness, ProbeKind
from liveness.domain.models import Verdict


def survival_probability(age_days: float, lambda_per_day: float) -> float:
    """`P(still open | age)` under a constant hazard.

    The simplest model that is not obviously wrong, and the one the budget
    arithmetic in §7.2 assumes. A constant hazard says a posting is as likely
    to close in its tenth day as in its first, which is not true — most close
    in a burst around the hiring decision — but fitting a shape needs the
    censored data that open item #1 is about, and a wrong shape with a fitted
    rate is worse than a crude shape with an honest label.
    """
    if age_days < 0:
        raise ValueError(f"age_days must not be negative, got {age_days}")
    if not 0 < lambda_per_day < 1:
        raise ValueError(f"lambda_per_day must be in (0, 1), got {lambda_per_day}")
    return math.exp(-lambda_per_day * age_days)


def staleness_risk(hours_since_check: float, lambda_per_day: float) -> float:
    """`P(closed since we last looked)`. The scheduler's priority term.

    This, not survival, is what ordering uses: a job checked an hour ago is
    low risk however old it is, and a job checked a fortnight ago is high risk
    however new. §7.2 writes it as `impressions x (1 - exp(-lambda x age))`.
    """
    if hours_since_check < 0:
        raise ValueError(f"hours_since_check must not be negative, got {hours_since_check}")
    return 1.0 - survival_probability(hours_since_check / 24.0, lambda_per_day)


def prior_verdict(
    *,
    first_seen_at: datetime,
    lambda_per_day: float,
    now: datetime | None = None,
) -> Verdict:
    """An unconfident label with no request behind it.

    `confidence` carries the model's own estimate so the rollup and the
    scheduler can read it, while the state stays UNCERTAIN. A high-confidence
    guess is still a guess; what makes it safe is that it cannot be a closure.
    """
    moment = now or datetime.now(UTC)
    age_days = max(0.0, (moment - first_seen_at).total_seconds() / 86_400.0)
    survival = survival_probability(age_days, lambda_per_day)
    return Verdict(
        state=Liveness.UNCERTAIN,
        kind=ProbeKind.SURVIVAL_PRIOR,
        confidence=survival,
        observed_at=moment,
        detail={
            "age_days": round(age_days, 3),
            "lambda_per_day": lambda_per_day,
            "p_open": round(survival, 4),
        },
    )
