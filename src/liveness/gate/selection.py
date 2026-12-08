"""Which jobs survive, given which are closed.  Pure, no IO.

Separated from the gate itself so the interesting question — what a user sees
when three of their fifteen jobs have closed — is a unit test with no cache, no
database and no event loop.  What is left in `gate.py` is the degradation
ladder, which is the part that genuinely needs a failing dependency to test.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence

from liveness.gate.models import DeckItem, ShownJob


def select(
    items: Sequence[DeckItem], closed: Collection[str], *, jobs_shown: int
) -> tuple[tuple[ShownJob, ...], tuple[str, ...], int]:
    """Drop closed jobs, fill the gaps from the reserve, take the top N.

    Returns `(shown, removed, short)`.

    Promotion needs no special case: a deck is stored in rank order with the
    reserve at the end, so removing an item and taking the first N again *is*
    the promotion.  Writing it as an explicit "find a replacement" step would
    be the same result with a second ordering rule to keep in step with the
    first.

    `short` is the gap that could not be filled — the deck had fewer than N
    survivors.  It is returned rather than silently absorbed because it is the
    only evidence that the reserve was too small.
    """
    if jobs_shown <= 0:
        raise ValueError(f"jobs_shown must be positive, got {jobs_shown}")

    ordered = sorted(items, key=lambda item: item.rank)
    survivors = [item for item in ordered if item.job_key not in closed]
    removed = tuple(item.job_key for item in ordered if item.job_key in closed)

    shown = tuple(
        ShownJob(job_key=item.job_key, rank=item.rank, promoted=item.is_reserve)
        for item in survivors[:jobs_shown]
    )
    return shown, removed, max(0, jobs_shown - len(shown))


def impression_counts(decks: Sequence[Sequence[DeckItem]]) -> dict[str, int]:
    """How many decks contain each job.  For `store.bump_impressions`.

    **This belongs to deck assembly, not to the read path** (§7.3).  Decks are
    built in batches, so the number of decks containing a job is known at the
    moment they are built; counting again at render would be a million writes
    per cycle for a number already in hand.

    It lives in this module because it operates on the same `DeckItem`, and it
    is a function rather than a method so that nothing about it suggests the
    gate should call it.  The gate does not.
    """
    counts: dict[str, int] = {}
    for deck in decks:
        for item in deck:
            counts[item.job_key] = counts.get(item.job_key, 0) + 1
    return counts
