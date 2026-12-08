"""The impression distribution the scheduler is allocating against.

A Zipf law over distinct shown jobs.  This is the one *assumed* input to the
whole of §7.2 and it is worth being blunt about: the sqrt-rule's advantage
comes entirely from concentration, so if impressions were uniform the rule
would be exactly a flat TTL and Part 5 would not exist.

`zipf_s = 1.0` is a placeholder for a number that deck assembly can measure in
an afternoon (open item #4).  What makes the assumption safe to ship is not
that it is probably right, but that `concentration` reports it in the same
output as the result — so a reader sees the input the claim rests on, and
`sensitivity` below shows how the answer moves if it is wrong.
"""

from __future__ import annotations

from collections.abc import Sequence


def zipf_impressions(n_jobs: int, total_impressions: float, s: float = 1.0) -> list[float]:
    """Impressions per job, rank 1 first, summing to `total_impressions`.

    Returns floats rather than counts.  Rounding 20,000 ranks to integers
    changes the total by more than it changes any individual job, and the
    numbers are an expectation over a day, not a tally.
    """
    if n_jobs < 1:
        raise ValueError(f"n_jobs must be at least 1, got {n_jobs}")
    if total_impressions <= 0:
        raise ValueError(f"total_impressions must be positive, got {total_impressions}")
    if s <= 0:
        raise ValueError(f"s must be positive, got {s}")
    weights = [1.0 / (rank**s) for rank in range(1, n_jobs + 1)]
    harmonic = sum(weights)
    return [total_impressions * w / harmonic for w in weights]


def concentration(
    impressions: Sequence[float], cuts: Sequence[int]
) -> list[tuple[int, float, float]]:
    """`(top_n, share of jobs, share of impressions)` — the table in §7.2.

    The evidence for the rule, printed before the rule's result rather than
    after it: a reader who disbelieves 49.5% of impressions in 0.5% of jobs
    should stop reading there, not at the end.
    """
    total = sum(impressions)
    n = len(impressions)
    rows = []
    for cut in cuts:
        take = min(cut, n)
        rows.append((take, take / n, sum(impressions[:take]) / total))
    return rows
