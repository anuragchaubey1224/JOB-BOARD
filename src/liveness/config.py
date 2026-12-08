"""Configuration for the liveness system.

Two rules govern this module, and both are architectural rather than stylistic.

**1. Every number that describes scale, cost or risk lives here — never in a
module.**  Open item #2 in `architecture.md` states that *"what if it were 1M
users" must be a command, not a rewrite*.  That is only true if the config
exists before the first number is written down; done last, the literals are
already scattered through the code.

**2. The settings are split into groups so that a pure module cannot see a
database URL.**  `scheduler` and `probes` are supposed to be testable without
Postgres (build plan §1).  Handing them one god-object with a DSN inside it
would make that rule unenforceable.  They are handed the two or three values
they need instead, and `tests/test_architecture.py` asserts they never import
this module at all.

**Provenance.**  Every field carries a `Provenance` marker saying whether the
number was measured, chosen, or assumed.  `liveness config` prints it.  This
exists because the single largest risk in defending this design is quoting an
assumed figure as if it were observed — `lambda_per_day` in particular is a
placeholder until it is fitted from censored data (open item #1), and every
cost figure in §7.2 moves with it.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, NamedTuple

from pydantic import BaseModel, Field, computed_field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_GROUP_NAMES = ("scale", "hazard", "budget", "freshness", "probe", "store")


class Provenance(StrEnum):
    """Where a number came from.  Printed by `liveness config`."""

    MEASURED = "MEASURED"  # observed in the job corpus this was built against
    CHOSEN = "CHOSEN"  # an engineering decision or a given of the problem statement
    ASSUMED = "ASSUMED"  # a placeholder until fitted; everything downstream moves with it


class Scope(StrEnum):
    """How far one value is meant to reach.

    This answers "won't a single global constant break at scale?", and for two
    of these three the answer is yes, it would.

    `SIZING` values never execute.  They are inputs to the cost model and the
    simulator.  If every one of them were wrong, no user would be shown a wrong
    job; only the budget would be misallocated.

    `PER_SOURCE` values execute, and one global value for them *is* wrong.  In
    the measured corpus median age at delivery ran from 0.4 days to 116 days
    across sources, so a single close hazard is a two-orders-of-magnitude error
    at the extremes.  These live in the `source_policy` table (architecture.md
    §4.4), one row per source, changeable without a deploy.  What is configured
    here is only what a source inherits on its first day, before it has enough
    history to fit its own.

    `GLOBAL` values execute and are genuinely one value: a probe timeout, the
    number of jobs a deck shows, a Redis key name.
    """

    GLOBAL = "GLOBAL"
    PER_SOURCE = "PER_SOURCE"  # seed only — a source_policy row wins at runtime
    SIZING = "SIZING"  # never executes; cost model and simulator only


def setting(
    default: Any,
    *,
    why: str,
    prov: Provenance,
    scope: Scope,
    ref: str = "",
    **constraints: Any,
) -> Any:
    """A field that cannot exist without an explanation and a scope.

    `tests/test_config.py` asserts every field in this module uses it, which is
    what stops an unexplained constant from being added later.
    """
    return Field(
        default,
        description=why,
        json_schema_extra={"provenance": prov.value, "scope": scope.value, "ref": ref},
        **constraints,
    )


# --------------------------------------------------------------------------- #
#  groups
# --------------------------------------------------------------------------- #


class ScaleSettings(BaseModel):
    """How big the problem is.  Drives every cost figure in architecture.md §7."""

    n_users: int = setting(
        100_000,
        why="users on the platform",
        prov=Provenance.CHOSEN,
        scope=Scope.SIZING,
        ref="problem statement",
        ge=1,
    )
    jobs_shown: int = setting(
        10,
        why="jobs visible in a deck",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="problem statement",
        ge=1,
    )
    deck_size: int = setting(
        14,
        why="items stored per deck; the surplus is reserve, promoted when a closed job is dropped",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="architecture.md §4.6",
        ge=1,
    )
    sessions_per_day: float = setting(
        2.0,
        why="deck views per user per day",
        prov=Provenance.ASSUMED,
        scope=Scope.SIZING,
        ref="architecture.md §5.5",
        gt=0,
    )
    apply_ctr: float = setting(
        0.05,
        why="apply rate per distinct (user, job) pair — not per impression; sets preflight volume",
        prov=Provenance.ASSUMED,
        scope=Scope.SIZING,
        ref="architecture.md §5.5",
        gt=0,
        le=1,
    )
    distinct_jobs: int = setting(
        20_000,
        why="distinct jobs across all decks — the real unit of work, set by how much decks overlap",
        prov=Provenance.ASSUMED,
        scope=Scope.SIZING,
        ref="architecture.md §7.1 (cohort-shaped overlap)",
        ge=1,
    )
    zipf_s: float = setting(
        1.0,
        why="exponent of the impression power law; concentration is what the sqrt-rule exploits",
        prov=Provenance.ASSUMED,
        scope=Scope.SIZING,
        ref="open item #4 — replace with real deck-assembly counts",
        gt=0,
    )

    @model_validator(mode="after")
    def _reserve_is_non_negative(self) -> ScaleSettings:
        if self.deck_size < self.jobs_shown:
            raise ValueError(
                f"deck_size ({self.deck_size}) < jobs_shown ({self.jobs_shown}): "
                "the gate would have nothing to promote when it drops a closed job"
            )
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def reserve_per_deck(self) -> int:
        """Spare items behind the visible ten (architecture.md §4.6)."""
        return self.deck_size - self.jobs_shown

    @computed_field  # type: ignore[prop-decorator]
    @property
    def impressions_per_day(self) -> int:
        return int(self.n_users * self.jobs_shown * self.sessions_per_day)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def user_job_pairs_per_day(self) -> int:
        """Distinct (user, job) pairs shown in a day.

        Kept separate from `impressions_per_day` because the two differ by
        `sessions_per_day` and they drive different things.  Seeing the same
        job twice is two impressions, but it is still only one chance to apply.
        """
        return self.n_users * self.jobs_shown

    @computed_field  # type: ignore[prop-decorator]
    @property
    def clicks_per_day(self) -> int:
        """Preflight volume — an apply is once per pair, not once per view.

        Computing this from impressions instead would overstate it by
        `sessions_per_day` and quietly halve the 40x advantage §5.5 claims
        over verifying at board load.
        """
        return int(self.user_job_pairs_per_day * self.apply_ctr)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def users_per_job(self) -> float:
        """Deck overlap.  The cost of this system scales with its inverse."""
        return self.n_users / self.distinct_jobs


class HazardSettings(BaseModel):
    """How fast jobs close.  One number, and it is not yet measured."""

    lambda_per_day: float = setting(
        0.02,
        why="daily close hazard; expected stale impressions are linear in it",
        prov=Provenance.ASSUMED,
        scope=Scope.PER_SOURCE,
        ref="open item #1 — fit from listed->closed with censoring",
        gt=0,
        lt=1,
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def median_lifetime_days(self) -> float:
        """Sanity check on lambda: 0.02/day implies a ~35-day median posting life."""
        return math.log(2) / self.lambda_per_day


class BudgetSettings(BaseModel):
    """What the sweeper is allowed to spend (architecture.md §7.2).

    The binding constraint is per-source quota, not compute — 56% of apply URLs
    sit on one host, which blocks long before the rate itself is a problem.
    """

    probe_rps: float = setting(
        0.93,
        why="sweeper probe budget; the point giving ~947 stale impressions per million",
        prov=Provenance.CHOSEN,
        scope=Scope.PER_SOURCE,
        ref="architecture.md §7.2",
        gt=0,
    )
    min_ttl_s: int = setting(
        900,
        why="floor on recheck interval; stops the hottest job consuming the whole budget",
        prov=Provenance.CHOSEN,
        scope=Scope.PER_SOURCE,
        ref="architecture.md §7.2",
        ge=1,
    )
    max_ttl_s: int = setting(
        14 * 24 * 3600,
        why="ceiling on recheck interval; stops the cold tail from never being checked at all",
        prov=Provenance.CHOSEN,
        scope=Scope.PER_SOURCE,
        ref="architecture.md §7.2",
        ge=1,
    )

    @model_validator(mode="after")
    def _ttl_window_is_ordered(self) -> BudgetSettings:
        if self.min_ttl_s >= self.max_ttl_s:
            raise ValueError(f"min_ttl_s ({self.min_ttl_s}) must be < max_ttl_s ({self.max_ttl_s})")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def probes_per_day(self) -> int:
        return int(self.probe_rps * 86_400)


class FreshnessSettings(BaseModel):
    """Preflight freshness budget `F`, per source class (architecture.md §5.6).

    A stored OPEN verdict younger than `F` is trusted instead of re-probed.
    `F` differs by source class because the quota it protects differs by orders
    of magnitude.  `None` means "never probe at preflight".
    """

    tier_a_s: int | None = setting(
        None,
        why="ATS feeds: never probe — the feed sweep keeps an authoritative local mirror",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="architecture.md §5.6",
    )
    tier_b_s: int = setting(
        300,
        why="cheap direct sources: short budget, quota is not scarce",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="architecture.md §5.6",
        ge=0,
    )
    tier_c_s: int = setting(
        900,
        why="rate-limited majority: longest budget; measured 1.82x fewer probes at 15 min",
        prov=Provenance.MEASURED,
        scope=Scope.GLOBAL,
        ref="architecture.md §5.6 (0.0104% added staleness vs 0.095% sweeper residual)",
        ge=0,
    )


class ProbeSettings(BaseModel):
    """How a single probe behaves.  Timeouts are a correctness setting here, not
    a performance one: a timeout must produce UNCERTAIN, never CLOSED (§8)."""

    timeout_s: float = setting(
        5.0,
        why="per-probe ceiling; exceeded means UNCERTAIN, never CLOSED",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="architecture.md §8",
        gt=0,
    )
    max_concurrency: int = setting(
        64,
        why="in-flight probes per worker; probing is IO-bound so this is memory, not CPU",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="architecture.md §12",
        ge=1,
    )
    max_redirects: int = setting(
        5,
        why="redirects must be followed to see the final URL — soft-404 detection depends on it",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="architecture.md §6",
        ge=0,
    )
    consecutive_fail_limit: int = setting(
        3,
        why="failures before a listing is parked as UNCERTAIN and backed off",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="architecture.md §8",
        ge=1,
    )


class StoreSettings(BaseModel):
    """Connection details.  Deliberately isolated: no pure module may reach this."""

    postgres_dsn: str = setting(
        "postgresql://liveness:liveness@localhost:55432/liveness",
        why="truth; matches docker-compose.yml",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
    )
    redis_url: str = setting(
        "redis://localhost:56379/0",
        why="hot copy for the gate; derived, never authoritative",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="architecture.md §4.7",
    )
    closed_set_key: str = setting(
        "closed:v1",
        why="the one key the read path touches; versioned so a rebuild can swap atomically",
        prov=Provenance.CHOSEN,
        scope=Scope.GLOBAL,
        ref="architecture.md §4.7",
    )


# --------------------------------------------------------------------------- #
#  root
# --------------------------------------------------------------------------- #


class Settings(BaseSettings):
    """The composition root's view.  Nothing else should hold this object.

    Services receive the group they need — `Sweeper(budget=..., probe=...)` —
    so that what a component can reach is visible in its signature.
    """

    model_config = SettingsConfigDict(
        env_prefix="LIVENESS_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        # Guards keyword arguments only.  pydantic-settings never passes an
        # unrecognised LIVENESS_* variable to the model, so `forbid` cannot
        # see one -- that check is `unknown_env_vars()` below.
        extra="forbid",
    )

    env: str = setting("dev", why="dev | test | prod", prov=Provenance.CHOSEN, scope=Scope.GLOBAL)
    log_level: str = setting(
        "INFO", why="root log level", prov=Provenance.CHOSEN, scope=Scope.GLOBAL
    )

    scale: ScaleSettings = Field(default_factory=ScaleSettings)
    hazard: HazardSettings = Field(default_factory=HazardSettings)
    budget: BudgetSettings = Field(default_factory=BudgetSettings)
    freshness: FreshnessSettings = Field(default_factory=FreshnessSettings)
    probe: ProbeSettings = Field(default_factory=ProbeSettings)
    store: StoreSettings = Field(default_factory=StoreSettings)

    # -- derived across groups ------------------------------------------- #

    @computed_field  # type: ignore[prop-decorator]
    @property
    def flat_sweep_rps(self) -> float:
        """Requests/sec to check every distinct job once a day, flat.

        The baseline the sqrt-rule is measured against (§7.1).
        """
        return self.scale.distinct_jobs / 86_400.0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def preflight_rps(self) -> float:
        """Click-time probe volume (§5.5)."""
        return self.scale.clicks_per_day / 86_400.0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def board_load_verification_rps(self) -> float:
        """What verifying at board load would cost — the rejected alternative (§5.5).

        Carried as a derived value rather than a comment so the comparison is
        recomputed whenever scale changes, instead of being a number remembered
        from one particular set of assumptions.
        """
        return self.scale.impressions_per_day / 86_400.0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def preflight_advantage(self) -> float:
        """How many times cheaper preflight is than verify-on-view.  §5.5 says ~40x."""
        return self.board_load_verification_rps / self.preflight_rps


# --------------------------------------------------------------------------- #
#  environment variable names
# --------------------------------------------------------------------------- #


class UnknownSettingError(ValueError):
    """A LIVENESS_* variable was set that matches no field."""


def known_env_vars() -> set[str]:
    """Every environment variable name this configuration responds to."""
    names: set[str] = set()
    for field_name, field in Settings.model_fields.items():
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            for sub in annotation.model_fields:
                names.add(f"LIVENESS_{field_name}__{sub}".upper())
        else:
            names.add(f"LIVENESS_{field_name}".upper())
    return names


def unknown_env_vars(environ: Mapping[str, str]) -> list[str]:
    """LIVENESS_* names that match no field.

    Written by hand because nothing else does it.  `extra="forbid"` cannot:
    pydantic-settings builds its input from the fields it knows about, so a
    variable it does not recognise never reaches the model and is discarded in
    silence.

    Silence is the wrong behaviour here.  `LIVENESS_SCALE_N_USERS` (one
    underscore instead of two) is a plausible typo, and the result is a process
    that runs at a scale nobody chose while printing a configuration that looks
    deliberate.  A system whose whole purpose is not showing people something
    untrue should not be casual about its own numbers.

    Pure, and takes the mapping as an argument, so it is tested without touching
    the real environment.
    """
    known = known_env_vars()
    return sorted(
        k for k in environ if k.upper().startswith("LIVENESS_") and k.upper() not in known
    )


def load_settings(
    *, strict_env: bool = True, environ: Mapping[str, str] | None = None, **overrides: Any
) -> Settings:
    """Build settings from environment and `.env`.

    Not cached on purpose: tests build throwaway instances, and a process has
    exactly one composition root that calls this once.
    """
    if strict_env:
        stray = unknown_env_vars(os.environ if environ is None else environ)
        if stray:
            raise UnknownSettingError(
                "unrecognised environment variables: "
                + ", ".join(stray)
                + ". Check the spelling against `liveness config`; nested settings "
                "use a double underscore, as in LIVENESS_SCALE__N_USERS."
            )
    return Settings(**overrides)


# --------------------------------------------------------------------------- #
#  provenance reporting
# --------------------------------------------------------------------------- #


class FieldReport(NamedTuple):
    name: str
    value: Any
    provenance: str
    scope: str
    why: str
    ref: str


def field_provenance(model: BaseModel) -> list[FieldReport]:
    """One report row per declared field of a group."""
    rows: list[FieldReport] = []
    for name, field in type(model).model_fields.items():
        extra = field.json_schema_extra or {}
        if not isinstance(extra, dict):  # pragma: no cover - defensive
            extra = {}
        rows.append(
            FieldReport(
                name=name,
                value=getattr(model, name),
                provenance=str(extra.get("provenance", "")),
                scope=str(extra.get("scope", "")),
                why=field.description or "",
                ref=str(extra.get("ref", "")),
            )
        )
    return rows


def fields_with_scope(settings: Settings, scope: Scope) -> list[str]:
    """Dotted names of every field with this scope.

    `PER_SOURCE` is the interesting one: a `source_policy` row overrides those,
    so what is configured here applies only to a source that has no row yet.
    """
    return [
        f"{group}.{row.name}"
        for group in _GROUP_NAMES
        for row in field_provenance(getattr(settings, group))
        if row.scope == scope.value
    ]


def assumed_fields(settings: Settings) -> list[str]:
    """Dotted names of every ASSUMED value.  Printed as a warning by the CLI."""
    return [
        f"{group}.{row.name}"
        for group in _GROUP_NAMES
        for row in field_provenance(getattr(settings, group))
        if row.provenance == Provenance.ASSUMED.value
    ]
