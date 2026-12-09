"""Fit the per-source close hazard from observed transitions.

**This module exists to retire a warning.** §10 carries it in a block quote:

> `λ` (the per-day close hazard) is currently **assumed at 2%/day**. Every
> figure in §7.2 and §10 scales with it. It must be fitted from data —
> historical `listed → closed` transitions with open listings treated as
> censored — before any of these numbers is quoted as measured.

`λ` is linear in every stale-impression figure the design quotes, and it sets
`k` through the budget solve, so a `λ` that is wrong by 2x makes the entire
schedule wrong by 2x. §4.5 says keeping `probe_log` is how `λ` stops being an
assumption. This is the arithmetic that cashes that in.

**The estimator.** For an exponential hazard observed with right-censoring,
the maximum-likelihood estimate is the occurrence/exposure rate:

    λ̂ = (listings observed to close) / (total listing-days observed)

Listings still open contribute their exposure and no event, which is exactly
what "censored" means — dropping them would bias `λ` upward by only counting
the ones that died. The estimator needs no iteration and no solver, which is
why it is eleven lines and testable by hand.

**What it cannot see.** Exposure starts at the *first observation*, not at the
posting date. A listing that was open for 100 days before we first probed it
contributes only the days we watched. That is left truncation, and it is the
honest choice: we have no evidence about a window we did not observe, and
assuming the listing was open from `posted_at` would credit the estimator with
exposure nobody checked.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

#: Below this many observed closures a rate estimate is noise. At 10 events
#: the 95% interval still spans roughly a factor of 3.6 either way, which is
#: wide — but above it the interval narrows as 1/sqrt(d) and the estimate
#: starts to be worth more than the seed it replaces. Chosen as the point
#: where the normal approximation below is sound, not tuned to a result.
MIN_CLOSURES_TO_TRUST = 10

#: 1.96 — the two-sided 95% normal quantile.
_Z95 = 1.959963984540054


@dataclass(frozen=True, slots=True)
class HazardFit:
    """What the data says about one source's close rate, and whether to use it."""

    source: str
    closures: int
    exposure_days: float
    seed: float
    #: The fitted rate, or `None` when there is no exposure to divide by.
    fitted: float | None
    ci_low: float | None
    ci_high: float | None

    @property
    def trustworthy(self) -> bool:
        """Enough events for the estimate to beat the seed it would replace."""
        return (
            self.fitted is not None
            and self.closures >= MIN_CLOSURES_TO_TRUST
            and self.exposure_days > 0
        )

    @property
    def recommended(self) -> float:
        """What `source_policy.lambda_per_day` should be set to.

        An untrustworthy fit keeps the seed rather than splitting the
        difference. A blend would produce a number that is neither measured
        nor declared, and the provenance of every figure in this system is
        supposed to be legible (§0).
        """
        return self.fitted if self.trustworthy and self.fitted is not None else self.seed

    @property
    def ratio_to_seed(self) -> float | None:
        """How wrong the assumption was. The number worth putting in front of
        a human: 1.0 means the seed was right, 3.0 means the schedule has been
        solved for a third of the real risk."""
        if self.fitted is None or self.seed <= 0:
            return None
        return self.fitted / self.seed

    @property
    def seed_is_inside_the_interval(self) -> bool:
        """True when the data cannot distinguish the assumption from the fit.

        Worth separating from `trustworthy`: a fit can have plenty of events
        and still agree with the seed, which is a result, not a failure.
        """
        if self.ci_low is None or self.ci_high is None:
            return False
        return self.ci_low <= self.seed <= self.ci_high


def fit(source: str, *, closures: int, exposure_days: float, seed: float) -> HazardFit:
    """Fit one source.

    The interval is the standard log-scale (delta-method) one for a rate:
    `λ̂ · exp(±1.96/√d)`. It needs only `exp` and `sqrt`, it is symmetric in
    the right place — multiplicatively, since a rate cannot go negative — and
    it is sound in the regime where `MIN_CLOSURES_TO_TRUST` lets the estimate
    be used at all. An exact chi-square interval would be tighter at d < 10,
    where the fit is refused anyway.
    """
    if closures < 0:
        raise ValueError(f"{source}: closures cannot be negative")
    if exposure_days < 0:
        raise ValueError(f"{source}: exposure cannot be negative")

    if exposure_days <= 0:
        return HazardFit(source, closures, exposure_days, seed, None, None, None)

    rate = closures / exposure_days
    if closures == 0:
        # No events: the point estimate is 0, which is certainly wrong, so no
        # interval is offered either. The upper bound that *is* meaningful —
        # "λ is probably below 3/exposure" — is deliberately not dressed up as
        # a fit; `trustworthy` is False and the seed stands.
        return HazardFit(source, closures, exposure_days, seed, rate, None, None)

    spread = math.exp(_Z95 / math.sqrt(closures))
    return HazardFit(
        source=source,
        closures=closures,
        exposure_days=exposure_days,
        seed=seed,
        fitted=rate,
        ci_low=rate / spread,
        ci_high=rate * spread,
    )


#: Long enough for `careers:<host>` names without wrapping the table.
_SOURCE_WIDTH = 26


def render(fits: list[HazardFit]) -> list[str]:
    """A table for a human deciding whether to write these back.

    Shows the seed beside the fit because the decision is a comparison, and
    names the reason a fit is being withheld rather than silently dropping the
    row — a source with too little data is information about the sweep, not an
    absence of information.
    """
    header = (
        f"  {'source':<{_SOURCE_WIDTH}}{'closed':>7}{'obs.days':>10}"
        f"{'fitted/day':>12}{'seed/day':>10}{'ratio':>9}   verdict"
    )
    lines = ["", header, "  " + "-" * (len(header) - 2)]

    for f in sorted(fits, key=lambda f: f.source):
        name = f.source if len(f.source) <= _SOURCE_WIDTH else f.source[: _SOURCE_WIDTH - 1] + "…"
        fitted = "—" if f.fitted is None else f"{f.fitted:.4f}"
        ratio = "—" if f.ratio_to_seed is None else f"{f.ratio_to_seed:,.1f}x"
        if not f.trustworthy:
            verdict = f"keep seed ({f.closures} < {MIN_CLOSURES_TO_TRUST} closures)"
        elif f.seed_is_inside_the_interval:
            verdict = "seed confirmed"
        else:
            verdict = f"USE FIT  95% CI [{f.ci_low:.4f}, {f.ci_high:.4f}]"
        lines.append(
            f"  {name:<{_SOURCE_WIDTH}}{f.closures:>7}{f.exposure_days:>10.3f}"
            f"{fitted:>12}{f.seed:>10.4f}{ratio:>9}   {verdict}"
        )

    lines += [
        "",
        "  Exposure starts at first observation, not at the posting date: days",
        "  nobody watched are not days of evidence (left truncation). Listings",
        "  still open contribute their exposure and no event — that is what",
        "  censoring means, and dropping them would bias λ upward.",
        "",
    ]
    return lines
