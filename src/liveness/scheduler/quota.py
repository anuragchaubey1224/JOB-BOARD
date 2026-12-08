"""Per-source spend control.

§7.1: compute and money are not the binding constraint — per-source quota is.
At `D = 100,000` with 56% of apply URLs on one host, a daily sweep is 56,000
requests/day at that host, which gets us blocked long before the rate itself
is a problem.  So the budget `solve_k` allocates has to be *enforced*, not
merely intended, and the thing that enforces it is this.

A token bucket rather than a fixed delay between requests, because the real
constraint has a burst allowance: sources tolerate a short run of requests and
object to a sustained rate.  A bucket expresses both numbers; a sleep
expresses only the second, and expresses it by making every worker wait even
when the source would not have minded.

The clock is an argument.  Nothing here sleeps, blocks, or reads the time, so
the whole of it is testable without a scheduler and a simulated day runs in
microseconds.
"""

from __future__ import annotations


class TokenBucket:
    """`rate_per_s` tokens accrue per second, up to `burst`.

    Deliberately *not* a dataclass: `tokens` and `updated_at` are derived
    state that nothing outside should set, and a frozen value type cannot
    represent a bucket at all.  What is kept honest instead is that every
    method takes `now` and the bucket never looks it up.
    """

    __slots__ = ("_burst", "_rate", "_tokens", "_updated_at")

    def __init__(self, rate_per_s: float, *, burst: float | None = None) -> None:
        if rate_per_s <= 0:
            raise ValueError(f"rate_per_s must be positive, got {rate_per_s}")
        # One token by default: a source with no stated burst allowance gets
        # the most conservative reading of its rate limit, not the most
        # convenient one.
        allowance = rate_per_s if burst is None else burst
        if allowance < 1:
            allowance = 1.0
        self._rate = rate_per_s
        self._burst = float(allowance)
        self._tokens = float(allowance)
        self._updated_at = 0.0

    # -- state ------------------------------------------------------------- #

    @property
    def rate_per_s(self) -> float:
        return self._rate

    @property
    def burst(self) -> float:
        return self._burst

    def tokens_at(self, now: float) -> float:
        """Tokens available at `now`, without consuming any."""
        if now < self._updated_at:
            # Monotonic clocks do not go backwards; a wall clock does. Treat
            # it as no time passing rather than as negative accrual, which
            # would hand out free tokens on a leap second.
            return self._tokens
        return min(self._burst, self._tokens + (now - self._updated_at) * self._rate)

    # -- spending ---------------------------------------------------------- #

    def take(self, now: float, cost: float = 1.0) -> bool:
        """Spend `cost` if it is there.  Returns whether it was.

        Returning a bool rather than raising because running out of quota is
        the expected case in a loop that is *supposed* to be rate limited, and
        exceptions are the wrong shape for an expected case.
        """
        if cost <= 0:
            raise ValueError(f"cost must be positive, got {cost}")
        if cost > self._burst:
            raise ValueError(
                f"cost {cost} exceeds burst {self._burst}: this request can never "
                f"be served and would spin forever"
            )
        available = self.tokens_at(now)
        self._updated_at = max(now, self._updated_at)
        if available < cost:
            self._tokens = available
            return False
        self._tokens = available - cost
        return True

    def wait_s(self, now: float, cost: float = 1.0) -> float:
        """Seconds until `take(cost)` would succeed.  Zero if it would now.

        What the sweeper sleeps on, so that a worker which cannot spend yields
        instead of spinning.  A separate call from `take` on purpose: a worker
        that finds the bucket empty may have something else to do, and
        bundling the two would decide that for it.
        """
        if cost <= 0:
            raise ValueError(f"cost must be positive, got {cost}")
        shortfall = cost - self.tokens_at(now)
        return 0.0 if shortfall <= 0 else shortfall / self._rate
