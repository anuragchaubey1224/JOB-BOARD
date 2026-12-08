"""What a user sees when some of their deck has closed.

No cache, no database, no event loop — which is the point of `select` being a
separate function. The interesting behaviour of the read path is decidable from
a list and a set.
"""

from __future__ import annotations

import pytest

from liveness.gate.models import DeckItem
from liveness.gate.selection import impression_counts, select


def deck(size: int = 14, *, shown: int = 10) -> list[DeckItem]:
    """A deck as assembled: ranked, with the surplus marked reserve."""
    return [DeckItem(f"job{i:02d}", rank=i, is_reserve=i > shown) for i in range(1, size + 1)]


def keys(shown) -> list[str]:
    return [item.job_key for item in shown]


# --------------------------------------------------------------- the normal case


def test_a_clean_deck_shows_the_first_ten_in_rank_order() -> None:
    shown, removed, short = select(deck(), closed=set(), jobs_shown=10)
    assert keys(shown) == [f"job{i:02d}" for i in range(1, 11)]
    assert removed == ()
    assert short == 0
    assert not any(item.promoted for item in shown)


def test_a_closed_job_is_replaced_by_the_next_reserve() -> None:
    """Promotion needs no special case: the deck is in rank order with the
    reserve at the end, so removing an item and taking the first ten again
    *is* the promotion."""
    shown, removed, short = select(deck(), closed={"job03"}, jobs_shown=10)

    assert "job03" not in keys(shown)
    assert keys(shown)[-1] == "job11"
    assert removed == ("job03",)
    assert short == 0
    assert [item.job_key for item in shown if item.promoted] == ["job11"]


def test_removing_four_uses_the_whole_reserve() -> None:
    shown, _removed, short = select(
        deck(), closed={"job01", "job04", "job07", "job09"}, jobs_shown=10
    )
    assert len(shown) == 10
    assert short == 0
    assert [item.job_key for item in shown if item.promoted] == [
        "job11",
        "job12",
        "job13",
        "job14",
    ]


def test_closing_a_reserve_costs_nothing_visible() -> None:
    """A reserve that closes is removed from a deck nobody was going to see it
    in, so the shown list is unchanged."""
    shown, removed, short = select(deck(), closed={"job13"}, jobs_shown=10)
    assert keys(shown) == [f"job{i:02d}" for i in range(1, 11)]
    assert removed == ("job13",)
    assert short == 0


# --------------------------------------------------------------- the reserve runs out


def test_a_short_deck_is_reported_rather_than_padded() -> None:
    """`short` is the only evidence that four reserves was not enough. By the
    time anyone looks at a deck, a short one and a small one are
    indistinguishable."""
    closed = {f"job{i:02d}" for i in range(1, 7)}
    shown, removed, short = select(deck(), closed=closed, jobs_shown=10)

    assert len(shown) == 8
    assert short == 2
    assert len(removed) == 6


def test_an_entirely_closed_deck_returns_nothing_and_says_so() -> None:
    shown, removed, short = select(
        deck(), closed={f"job{i:02d}" for i in range(1, 15)}, jobs_shown=10
    )
    assert shown == ()
    assert len(removed) == 14
    assert short == 10


# --------------------------------------------------------------- edges


def test_an_empty_deck_is_not_an_error() -> None:
    assert select([], closed=set(), jobs_shown=10) == ((), (), 10)


def test_unknown_closed_keys_are_ignored() -> None:
    """The closed set is global; most of it has nothing to do with this deck."""
    shown, removed, _short = select(deck(), closed={"someone-elses-job"}, jobs_shown=10)
    assert len(shown) == 10
    assert removed == ()


def test_rank_order_is_restored_before_anything_else_happens() -> None:
    """Deck rows arrive in whatever order the query returned them."""
    scrambled = list(reversed(deck()))
    shown, _removed, _short = select(scrambled, closed=set(), jobs_shown=10)
    assert keys(shown) == [f"job{i:02d}" for i in range(1, 11)]


def test_selection_does_not_mutate_the_deck() -> None:
    original = deck()
    snapshot = list(original)
    select(original, closed={"job02"}, jobs_shown=10)
    assert original == snapshot


@pytest.mark.parametrize("jobs_shown", [0, -1])
def test_a_deck_that_shows_nothing_is_rejected(jobs_shown: int) -> None:
    with pytest.raises(ValueError, match="jobs_shown"):
        select(deck(), closed=set(), jobs_shown=jobs_shown)


# --------------------------------------------------------------- impressions


def test_impressions_are_counted_from_assembled_decks() -> None:
    """§7.3: the number of decks containing a job is known when the decks are
    built. Counting at render would be a million writes a cycle for a number
    already in hand."""
    shared = DeckItem("popular", rank=1)
    decks = [[shared, DeckItem("rare-a", rank=2)], [shared, DeckItem("rare-b", rank=2)], [shared]]
    assert impression_counts(decks) == {"popular": 3, "rare-a": 1, "rare-b": 1}


def test_reserves_count_as_impressions_too() -> None:
    """A reserve is verified like anything else: it is one promotion away from
    being on a screen, and finding out it is closed at that moment is too
    late."""
    assert impression_counts([[DeckItem("j1", rank=12, is_reserve=True)]]) == {"j1": 1}


def test_counting_no_decks_is_empty_not_an_error() -> None:
    assert impression_counts([]) == {}
