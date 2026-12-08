"""What the read path takes in and gives back.

`GatedDeck` carries more than the jobs to show, and each extra field earns its
place by answering a question that is otherwise unanswerable after the fact:

* `source` — where the verdict came from, so a deck served while the cache was
  down is distinguishable from one served normally.  Principle P7 applied to
  the read path: a filtering decision carries its provenance just as a closure
  does.
* `removed` — which jobs were dropped, so "the board looks empty today" has an
  answer that is not a guess.
* `short` — how many slots could not be filled.  This is the number that says
  whether four reserves per deck is enough, and it cannot be recovered later.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from liveness.store.ports import Freshness


class GateSource(StrEnum):
    """Which rung of the degradation ladder answered (§5.1, principle P6)."""

    CACHE = "cache"  # Redis: the normal path, one round trip
    STORE = "store"  # Postgres: slower, same answer
    UNFILTERED = "unfiltered"  # neither was reachable — see `GatedDeck.verified`


@dataclass(frozen=True, slots=True)
class DeckItem:
    """One row of a precomputed deck.

    Decks are assembled in batches and persisted; a deck read today may have
    been built weeks ago, which is exactly why the read path has to filter
    rather than trust what it stored.
    """

    job_key: str
    rank: int
    is_reserve: bool = False


@dataclass(frozen=True, slots=True)
class ShownJob:
    job_key: str
    rank: int
    promoted: bool = False  # came from the reserve because something was dropped
    freshness: Freshness | None = None


@dataclass(frozen=True, slots=True)
class GatedDeck:
    items: tuple[ShownJob, ...]
    removed: tuple[str, ...]
    source: GateSource
    short: int = 0

    @property
    def verified(self) -> bool:
        """Whether liveness was actually checked.

        `False` only when neither store was reachable.  Callers are expected to
        surface it rather than ignore it: a board that is honest about being
        unverified is a different product decision from one that silently
        pretends, and this is the field that makes the honest version possible.
        """
        return self.source is not GateSource.UNFILTERED

    @property
    def promoted_count(self) -> int:
        """How many reserves were used. Rising means decks are decaying faster
        than they are rebuilt, which is a staleness signal upstream of this
        system rather than inside it."""
        return sum(1 for item in self.items if item.promoted)
