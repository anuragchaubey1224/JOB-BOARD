"""One signal, one set of fixtures.

Separate functions get separate tests because they have separate failure
modes: a status-code test proves nothing about soft-404 detection, and a
soft-404 test proves nothing about reading `validThrough`.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from liveness.domain.enums import Liveness, ProbeKind
from liveness.probes.http import Response
from liveness.probes.signals import (
    SIGNAL_ORDER,
    PageContext,
    closed_phrase,
    decide,
    expired_posting,
    gone,
    not_modified,
    rate_limited,
    soft_404,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
JOB_URL = "https://www.linkedin.com/jobs/view/3912345678"
COLLECTION_URL = "https://www.linkedin.com/jobs/collections/recommended"


def ctx(url: str = JOB_URL, source: str = "linkedin") -> PageContext:
    return PageContext(requested_url=url, source=source, now=NOW)


def response(status: int = 200, *, final_url: str = JOB_URL, text: str = "", **headers) -> Response:
    return Response(status=status, final_url=final_url, text=text, headers=headers)


# --------------------------------------------------------------- soft-404


def test_a_soft_404_is_closed_not_open(html) -> None:
    """The headline test of this part.

    An expired posting on the source carrying 56% of apply URLs answers
    `200 OK` and lands on a jobs-collection page. A checker that trusts status
    codes marks the majority of a real corpus as open forever — and does it
    silently, which is worse than failing.
    """
    reading = decide(
        response(200, final_url=COLLECTION_URL, text=html("linkedin_soft_404.html")), ctx()
    )

    assert reading.state is Liveness.CLOSED
    assert reading.kind is ProbeKind.SOFT_404
    assert reading.detail["http_status"] == 200
    assert reading.detail["final_url"] == COLLECTION_URL


def test_a_live_posting_at_its_own_url_is_open(html) -> None:
    reading = decide(response(200, text=html("linkedin_live.html")), ctx())
    assert reading.state is Liveness.OPEN
    assert reading.kind is ProbeKind.HTTP_OK


@pytest.mark.parametrize(
    "final_url",
    [
        "https://www.linkedin.com/jobs/collections/recommended",
        "https://careers.acme.com/positions/",
        "https://boards.greenhouse.io/acme/jobs",
        "https://acme.com/careers",
        "https://acme.com/job-not-found",
    ],
)
def test_known_expiry_destinations_close_whatever_the_source(final_url: str) -> None:
    """Two independent tests, either sufficient: landing somewhere expired jobs
    are known to go, or leaving the source's job URL shape. This is the first,
    and it works on sources we have no pattern for."""
    reading = soft_404(response(200, final_url=final_url), ctx(source="unknown-source"))
    assert reading is not None
    assert reading.state is Liveness.CLOSED


def test_an_unknown_source_is_never_closed_on_shape_alone() -> None:
    """Without a pattern for the source, "this URL looks unfamiliar" is not
    evidence about a job — and a wrong closure here is permanent, because
    nothing afterwards looks at a closed job to contradict it."""
    reading = soft_404(
        response(200, final_url="https://somewhere-else.example/x"), ctx(source="brand-new")
    )
    assert reading is None


def test_a_redirect_within_the_same_job_stays_open() -> None:
    """Sources rewrite their own URLs — adding a slug, dropping a query — and
    a redirect that lands on another job URL is not an expiry."""
    reading = soft_404(
        response(200, final_url="https://www.linkedin.com/jobs/view/3912345678/?refId=x"), ctx()
    )
    assert reading is None


# --------------------------------------------------------------- status codes


@pytest.mark.parametrize("status", [404, 410])
def test_gone_closes(status: int) -> None:
    reading = gone(response(status), ctx())
    assert reading is not None
    assert reading.state is Liveness.CLOSED
    assert reading.kind is ProbeKind.HTTP_GONE


@pytest.mark.parametrize("status", [401, 403, 429])
def test_being_blocked_is_uncertainty_and_is_checked_first(status: int) -> None:
    """403 is both "forbidden" and the most common shape of "we noticed you are
    a bot". It is first in the order because a source that starts blocking us
    would otherwise look like a source whose every job closed at once."""
    assert SIGNAL_ORDER[0] is rate_limited

    reading = decide(response(status), ctx())
    assert reading.state is Liveness.UNCERTAIN
    assert reading.kind is ProbeKind.RATE_LIMITED


@pytest.mark.parametrize("status", [500, 502, 503])
def test_a_server_error_is_the_source_having_a_bad_day(status: int) -> None:
    reading = decide(response(status), ctx())
    assert reading.state is Liveness.UNCERTAIN
    assert reading.kind is not ProbeKind.HTTP_GONE


def test_not_modified_keeps_the_job_open_with_less_confidence() -> None:
    """304 is a statement about the bytes. A source that leaves an expired
    posting byte-identical would produce one, so this is evidence the page
    still says what it said — slightly weaker than evidence the job is open."""
    reading = not_modified(response(304), ctx())
    assert reading is not None
    assert reading.state is Liveness.OPEN
    assert reading.confidence < 0.9


# --------------------------------------------------------------- structured data


def test_a_past_valid_through_closes(html) -> None:
    reading = decide(response(200, text=html("validthrough_expired.html")), ctx())
    assert reading.state is Liveness.CLOSED
    assert reading.kind is ProbeKind.STRUCTURED_DATA
    assert reading.detail["valid_through"].startswith("2026-11-30")


def test_a_future_valid_through_says_nothing(html) -> None:
    assert expired_posting(response(200, text=html("validthrough_future.html")), ctx()) is None


def test_job_posting_nested_in_a_graph_is_found(html) -> None:
    """JSON-LD arrives as a node, a list, or an `@graph`. Handling only the
    first would silently discard the signal on every site using the third."""
    reading = expired_posting(response(200, text=html("graph_jobposting.html")), ctx())
    assert reading is not None
    assert reading.state is Liveness.CLOSED


@pytest.mark.parametrize(
    "block",
    [
        "<script type='application/ld+json'>{not json at all</script>",
        '<script type=\'application/ld+json\'>{"@type":"Organization"}</script>',
        '<script type=\'application/ld+json\'>{"@type":"JobPosting"}</script>',
        "",
    ],
)
def test_unusable_structured_data_is_ignored_not_guessed_at(block: str) -> None:
    assert expired_posting(response(200, text=block), ctx()) is None


def test_a_date_without_a_timezone_is_read_as_utc() -> None:
    """Guessing beats discarding on a field whose whole purpose is to be
    compared against today; the error is at most a day."""
    page = (
        '<script type="application/ld+json">'
        '{"@type":"JobPosting","validThrough":"2026-01-01"}</script>'
    )
    reading = expired_posting(response(200, text=page), ctx())
    assert reading is not None


# --------------------------------------------------------------- phrases


def test_a_page_that_says_it_is_closed_is_closed(html) -> None:
    reading = closed_phrase(response(200, text=html("closed_phrase.html")), ctx())
    assert reading is not None
    assert reading.state is Liveness.CLOSED
    assert reading.kind is ProbeKind.CLOSED_PHRASE


def test_the_phrase_signal_is_the_weakest_closing_signal(html) -> None:
    reading = closed_phrase(response(200, text=html("closed_phrase.html")), ctx())
    structured = expired_posting(response(200, text=html("validthrough_expired.html")), ctx())
    assert reading is not None and structured is not None
    assert reading.confidence < structured.confidence


def test_a_phrase_about_another_role_is_a_known_false_positive(html) -> None:
    """Recorded as the behaviour it is, rather than hidden.

    The signal fires on a page where the phrase belongs to a *different* role
    in a sidebar. There is no local fix — matching position in the DOM would
    need a parser and would still be a guess about layout.

    What limits the damage is the rollup, not this function: a Tier-C closure
    cannot remove a job on its own, because rule 3 needs *every* listing closed
    and rule 1 belongs to the feeds. The weak signal is safe because the system
    around it does not treat it as strong.
    """
    reading = closed_phrase(response(200, text=html("phrase_in_sidebar.html")), ctx())
    assert reading is not None  # it does fire
    assert reading.confidence == 0.8


# --------------------------------------------------------------- the order


def test_closure_signals_are_tried_before_the_open_signal() -> None:
    """A 200 that is also a soft-404 must not be read as open. The order is the
    policy, which is why it is a readable tuple rather than nested branches."""
    names = [signal.__name__ for signal in SIGNAL_ORDER]
    assert names.index("soft_404") < names.index("still_listed")
    assert names.index("expired_posting") < names.index("still_listed")
    assert names.index("closed_phrase") < names.index("still_listed")
    assert names.index("rate_limited") < names.index("gone")


def test_an_unrecognised_response_is_uncertain_not_open() -> None:
    reading = decide(response(302, final_url=JOB_URL), ctx())
    assert reading.state is Liveness.UNCERTAIN
