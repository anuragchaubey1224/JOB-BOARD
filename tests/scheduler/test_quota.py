"""The token bucket: an allocated budget made into an enforced one."""

from __future__ import annotations

import pytest

from liveness.scheduler.quota import TokenBucket


def test_a_fresh_bucket_starts_full() -> None:
    """Otherwise every sweeper restart would pause for a burst-refill before
    doing any work, and a crash-looping worker would never probe at all."""
    bucket = TokenBucket(2.0, burst=10)
    assert bucket.tokens_at(0.0) == 10


def test_tokens_accrue_at_the_rate_and_stop_at_the_burst() -> None:
    bucket = TokenBucket(2.0, burst=10)
    assert bucket.take(0.0, 10) is True
    assert bucket.tokens_at(1.0) == pytest.approx(2.0)
    assert bucket.tokens_at(3.0) == pytest.approx(6.0)
    assert bucket.tokens_at(1_000.0) == 10  # capped, not banked


def test_spending_is_refused_rather_than_raised() -> None:
    """Running out is the expected case in a loop whose whole purpose is to be
    rate limited, and an exception is the wrong shape for an expected case."""
    bucket = TokenBucket(1.0, burst=1)
    assert bucket.take(0.0) is True
    assert bucket.take(0.0) is False
    assert bucket.take(1.0) is True


def test_a_refused_take_spends_nothing() -> None:
    """The bug that turns a rate limiter into a slow leak: a failed take that
    still consumes partial credit."""
    bucket = TokenBucket(1.0, burst=5)
    bucket.take(0.0, 3)
    assert bucket.take(0.0, 4) is False
    assert bucket.tokens_at(0.0) == pytest.approx(2.0)
    assert bucket.take(0.0, 2) is True


def test_wait_s_says_when_the_next_take_will_work() -> None:
    bucket = TokenBucket(2.0, burst=4)
    bucket.take(0.0, 4)
    assert bucket.wait_s(0.0) == pytest.approx(0.5)
    assert bucket.wait_s(0.0, 4) == pytest.approx(2.0)
    assert bucket.wait_s(2.0) == 0.0


def test_the_sustained_rate_over_an_hour_is_the_configured_rate() -> None:
    """The claim that actually matters to a source's abuse detection, checked
    over simulated time rather than asserted from the formula."""
    rate = 0.93
    bucket = TokenBucket(rate, burst=5)
    spent = 0
    for tick in range(3_600 * 10):  # 0.1 s resolution, one hour
        if bucket.take(tick / 10.0):
            spent += 1
    assert spent == pytest.approx(rate * 3_600, rel=0.01)


def test_a_clock_that_goes_backwards_does_not_mint_tokens() -> None:
    """A wall clock can step back — NTP, a leap second, a VM resume. Negative
    accrual would hand out free quota exactly when the system is least able to
    notice."""
    bucket = TokenBucket(1.0, burst=5)
    bucket.take(100.0, 5)
    assert bucket.tokens_at(90.0) == pytest.approx(0.0)
    assert bucket.take(90.0) is False


def test_a_cost_larger_than_the_burst_is_refused_loudly() -> None:
    """It could never be served, so returning False would be a caller spinning
    forever on a wait that never ends."""
    bucket = TokenBucket(1.0, burst=5)
    with pytest.raises(ValueError, match="can never"):
        bucket.take(0.0, 6)


def test_the_default_burst_is_the_most_conservative_reading_of_the_rate() -> None:
    """A source that states a rate and no burst allowance gets the strictest
    interpretation, not the most convenient one. The floor of one token exists
    only so that a sub-1-rps source can make progress at all."""
    assert TokenBucket(4.0).burst == 4.0
    assert TokenBucket(0.93).burst == 1.0


@pytest.mark.parametrize("bad", [0.0, -1.0])
def test_a_non_positive_rate_is_refused(bad: float) -> None:
    with pytest.raises(ValueError, match="rate_per_s"):
        TokenBucket(bad)


def test_the_bucket_never_reads_a_clock() -> None:
    """Every method takes `now`, so the module imports nothing at all.

    Asserted on the AST rather than on the text, because the docstrings
    mention sleeping and a substring check would catch the prose. The import
    list is the real evidence: no `time`, no `asyncio`, nothing to stub. That
    is what lets the simulated hour above run in milliseconds.
    """
    import ast
    import pathlib

    import liveness.scheduler.quota as module

    tree = ast.parse(pathlib.Path(module.__file__).read_text())
    imported = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        and getattr(node, "module", None) != "__future__"
    ]
    assert imported == []
