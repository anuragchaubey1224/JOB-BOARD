"""Identity — `company_key`, `CompanyResolver`, and the normalisers.

R2 says a job that closes disappears for every user. It can only do that if
every copy of the job shares one `job_key`, so everything in this file is
load-bearing for the system's second requirement.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from liveness.adapters.delivery import (
    MIN_DISTINCTIVE_PREFIX,
    CompanyResolver,
    company_key,
    job_key_for,
    location_norm,
    parse_timestamp,
    title_norm,
)

# --------------------------------------------------------------- company_key


def test_a_domain_beats_whatever_somebody_typed() -> None:
    """`acmerobotics.com` is a fact about the employer. "acme robotics global
    pvt ltd" is a fact about whoever filled in the posting form."""
    assert company_key("Acme Robotics Global Pvt Ltd", domain="acmerobotics.com") == (
        "acmerobotics"
    )
    assert company_key("whatever", domain="https://www.acmerobotics.com/careers") == (
        "acmerobotics"
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Acme Robotics Pvt Ltd", "acmerobotics"),
        ("Acme Robotics Private Limited", "acmerobotics"),
        ("Acme Robotics, Inc.", "acmerobotics"),
        ("ACME  ROBOTICS   LLP", "acmerobotics"),
        ("Acme Robotics GmbH", "acmerobotics"),
        ("acme-robotics", "acmerobotics"),
    ],
)
def test_legal_forms_are_stripped(name, expected) -> None:
    assert company_key(name) == expected


def test_a_descriptor_is_not_a_legal_form() -> None:
    """**The regression this file exists for.**

    The first version of the suffix list also held `technologies`, `global`,
    `solutions` and `systems`, because they look like the same kind of word.
    They are not. Stripping them turned "mnr technologies global pvt ltd" into
    `mnr` — a key that would have merged every unrelated employer whose name
    starts the same way, silently, into one job that closes together.

    A legal form is genuinely never what distinguishes two employers. A
    descriptor usually is.
    """
    assert company_key("Acme Technologies Global Pvt Ltd") == "acmetechnologiesglobal"
    assert company_key("Northwind Systems Ltd") == "northwindsystems"
    assert company_key("Brightwave Solutions Inc") == "brightwavesolutions"


def test_a_company_called_nothing_but_a_legal_form_keeps_its_name() -> None:
    """Stripping must never empty the key. "Limited" is a real trading name,
    and an empty `company_key` is a constraint violation downstream."""
    assert company_key("Limited") == "limited"
    assert company_key("Corp") == "corp"


def test_a_nameless_record_is_refused_rather_than_given_a_blank_key() -> None:
    with pytest.raises(ValueError, match="needs a name or a domain"):
        company_key("")
    with pytest.raises(ValueError):
        company_key(None)


# --------------------------------------------------------------- the resolver


def test_the_duplicate_pair_collapses() -> None:
    """The case §4.1 names as the reason `job` exists at all.

    One internship, two days apart, two sources, two ids: "acmerobotics" (with
    a domain) and "acme robotics global pvt ltd" (without). If liveness were
    keyed on either source id, closing one copy would leave the other live —
    R2 violated in precisely the case that matters most.
    """
    a = company_key("acmerobotics", domain="acmerobotics.com")
    b = company_key("acme robotics global pvt ltd")
    assert a != b  # the pure function cannot see the other name

    resolver = CompanyResolver([a, b])
    assert resolver.resolve(a) == resolver.resolve(b) == "acmerobotics"


def test_resolution_does_not_depend_on_arrival_order() -> None:
    """A job ingested on Monday must get the same key as the same job ingested
    on Friday. The shorter key always wins, so the result is a property of the
    set rather than of the sequence."""
    a, b = "acmerobotics", "acmeroboticsglobal"
    assert CompanyResolver([a, b]).resolve(b) == CompanyResolver([b, a]).resolve(b)
    assert CompanyResolver([b, a]).resolve(b) == "acmerobotics"


def test_a_short_shared_prefix_is_a_coincidence_not_evidence() -> None:
    """`info` and `infosys`: four characters, two completely different
    companies. The threshold is what keeps them apart, and it was set from the
    corpus — at 10 characters the 54 real employers produce exactly two prefix
    pairs and both are true duplicates."""
    resolver = CompanyResolver(["info", "infosys"])
    assert resolver.resolve("info") != resolver.resolve("infosys")
    assert len("info") < MIN_DISTINCTIVE_PREFIX


def test_short_real_names_are_never_swallowed() -> None:
    """The shortest keys in the corpus are `gp`, `ibm`, `sap` and `citi`. None
    of them may absorb a longer company that happens to start the same way."""
    resolver = CompanyResolver(["sap", "ibm", "gp"])
    assert resolver.resolve("sapient") == "sapient"
    assert resolver.resolve("ibmwatsonhealthanalytics") == "ibmwatsonhealthanalytics"


def test_the_resolver_can_be_seeded_from_what_is_already_stored() -> None:
    """Identity has to hold across deliveries, not just within one. Seeding
    from `job.company_key` is the whole of that; the rule does not change,
    only how much it has seen."""
    resolver = CompanyResolver(known=["acmerobotics"])
    assert resolver.resolve("acmeroboticsglobal") == "acmerobotics"


def test_resolving_the_same_key_twice_is_stable() -> None:
    resolver = CompanyResolver()
    first = resolver.resolve("northwindanalytics")
    assert resolver.resolve("northwindanalytics") == first


# --------------------------------------------------------------- normalisers


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Backend Engineer", "backend engineer"),
        ("Urgent Hiring! SDE Intern (WFH) 2027 batch", "sde intern"),
        ("Full Stack + AI Intern", "full stack ai intern"),
        ("Data Engineer [Remote]", "data engineer"),
        ("ML Engineer - 12 LPA", "ml engineer"),
        ("", ""),
    ],
)
def test_title_normalisation_drops_what_varies_between_postings(raw, expected) -> None:
    """Bracketed asides and recruiter noise differ between two postings of the
    same role and change nothing about what the role is."""
    assert title_norm(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("India (Remote)", "remote"),
        ("Remote - India", "remote"),
        ("WFH", "remote"),
        ("Bangalore, Karnataka, India (Onsite)", "bangalore karnataka india onsite"),
        ("", None),
        (None, None),
    ],
)
def test_remote_collapses_to_one_token(raw, expected) -> None:
    """ "India (Remote)" and "Remote - India" are the same place for deciding
    whether two postings are one job. Keeping the country would split them."""
    assert location_norm(raw) == expected


def test_the_job_key_is_content_addressed_and_stable() -> None:
    """Two processes ingesting the same job from different feeds must derive
    the same key without talking to each other — that is what makes ingest
    idempotent and parallel."""
    key = job_key_for("backend engineer", "northwind", "remote")
    assert key == job_key_for("backend engineer", "northwind", "remote")
    assert len(key) == 16
    assert key != job_key_for("backend engineer", "northwind", "pune")
    assert key != job_key_for("backend engineer", "brightwave", "remote")


def test_a_missing_location_is_not_the_same_as_an_empty_one() -> None:
    assert job_key_for("x", "y", None) == job_key_for("x", "y", "")


# --------------------------------------------------------------- timestamps


def test_both_timestamp_shapes_in_the_corpus_parse() -> None:
    """The payload holds `2026-12-06T16:24:26Z` *and*
    `2026-12-06T15:55:46.62272` — the second with no zone at all."""
    assert parse_timestamp("2026-12-06T16:24:26Z") == datetime(2026, 12, 6, 16, 24, 26, tzinfo=UTC)
    naive = parse_timestamp("2026-12-06T15:55:46.62272")
    assert naive is not None
    assert naive.tzinfo is UTC


def test_a_naive_timestamp_is_read_as_utc_on_purpose() -> None:
    """Reading it as local time instead moves a posting by hours, which is a
    visible error in `λT` on a short-TTL source. The choice is stated rather
    than inherited from whatever the host machine's zone happens to be."""
    assert parse_timestamp("2026-12-06T00:00:00") == datetime(2026, 12, 6, tzinfo=UTC)


@pytest.mark.parametrize("raw", [None, "", "not a date", "2026-13-45", []])
def test_an_unparseable_timestamp_is_none_not_an_exception(raw) -> None:
    """A bad date is a missing date. Raising would reject an otherwise
    perfectly checkable listing over a field that only tunes its schedule."""
    assert parse_timestamp(raw) is None
