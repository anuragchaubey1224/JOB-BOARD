"""Identity is what makes R2 correct, so it is tested in both directions.

A missed match leaves one stale copy visible; a false match removes a live job
from every deck with nothing left watching it. The second is the expensive one,
and most of what is below exists to pin the line between them.
"""

from __future__ import annotations

import pytest

from liveness.domain.identity import (
    JOB_KEY_LENGTH,
    company_key,
    job_key,
    location_key,
    resolve_or_mint,
    same_company,
    stable_job_id,
    title_key,
)

# --------------------------------------------------------------- company


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Acme Technologies Pvt Ltd", "acmetechnologies"),
        ("ACME TECHNOLOGIES PRIVATE LIMITED", "acmetechnologies"),
        ("  acme   technologies  ", "acmetechnologies"),
        ("Acme-Technologies, Inc.", "acmetechnologies"),
        ("Zürich Insurance", "zurichinsurance"),  # accents folded
        ("Zurich Insurance", "zurichinsurance"),
    ],
)
def test_legal_form_and_spelling_do_not_change_identity(raw: str, expected: str) -> None:
    assert company_key(raw) == expected


def test_a_name_made_only_of_legal_forms_keeps_its_tokens() -> None:
    """Stripping to empty would collapse every such company into one key, and
    one key means one liveness verdict for all of them."""
    assert company_key("Limited") == "limited"
    assert company_key("Pvt Ltd") != ""


# --------------------------------------------------------------- resolution


def test_the_case_from_section_4_1_resolves() -> None:
    """`mnrtechnologies` (zoho) and `mnr technologies global pvt ltd` (foundit)
    are the same employer, observed two days apart in the corpus.

    Note what normalisation alone does: it leaves `mnrtechnologies` and
    `mnrtechnologiesglobal`, which are not equal. §4.1 claims the key function
    collapses them and it does not — `global` is noise in this name and part of
    the name in others, so no local rule on a single string can tell. The merge
    is a pairwise judgement, taken in one place, with a guard.
    """
    zoho = company_key("mnrtechnologies")
    foundit = company_key("mnr technologies global pvt ltd")

    assert zoho != foundit
    assert same_company(zoho, foundit)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Apple", "Apple Technologies Pvt Ltd"),  # 5-char prefix: coincidence is plausible
        ("Tata", "Tata Consultancy Services"),
        ("Acme", "Acme Foods"),  # 'foods' is a name, not a qualifier
        ("Infosys", "Infosys BPM"),  # 'bpm' is not in the qualifier list
        ("", "Anything"),
    ],
)
def test_short_or_meaningful_remainders_never_merge(left: str, right: str) -> None:
    """The guard that matters. A false merge closes a live job in every deck,
    and nothing afterwards is looking at that job to contradict it."""
    assert not same_company(company_key(left), company_key(right))


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("mnrtechnologies", "mnr technologies global"),
        ("cloudflare", "cloudflare india pvt ltd"),
        ("thoughtworks", "thoughtworks technologies"),
    ],
)
def test_a_long_prefix_with_a_qualifier_remainder_merges(left: str, right: str) -> None:
    assert same_company(company_key(left), company_key(right))


def test_the_prefix_guard_is_adjustable_without_touching_this_module() -> None:
    """Exposed as an argument rather than read from configuration, because the
    domain layer may not import configuration (build plan §1)."""
    assert not same_company("apple", "appleglobal")
    assert same_company("apple", "appleglobal", min_shared_prefix=5)


def test_resolution_reuses_an_existing_key_instead_of_minting_one() -> None:
    existing = {company_key("mnrtechnologies"): "abc123"}
    reused = resolve_or_mint(
        "MNR Technologies Global Pvt Ltd", "Backend Engineer", "Pune", existing
    )
    assert reused == "abc123"


def test_resolution_mints_a_new_key_when_nothing_matches() -> None:
    existing = {company_key("Stripe"): "abc123"}
    minted = resolve_or_mint("Acme Foods", "Backend Engineer", "Pune", existing)
    assert minted == job_key("Acme Foods", "Backend Engineer", "Pune")
    assert minted != "abc123"


# --------------------------------------------------------------- title


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Sr. Backend Engineer", "senior backend engineer"),
        ("SR BACKEND ENGINEER", "senior backend engineer"),
        ("Urgent Hiring! Backend Engineer", "backend engineer"),
        ("Backend Engineer (R-20931)", "backend engineer"),
        ("Backend Engineer #4471", "backend engineer"),
        ("Jr Software Engg", "junior software engineering"),
    ],
)
def test_recruiting_noise_is_removed_and_abbreviations_expanded(raw: str, expected: str) -> None:
    assert title_key(raw) == expected


def test_seniority_is_expanded_never_dropped() -> None:
    """Merging these would close the junior role when the senior one filled —
    a false match with a cause that looks reasonable in a log."""
    assert title_key("Senior Backend Engineer") != title_key("Backend Engineer")
    assert title_key("Sr Backend Engineer") == title_key("Senior Backend Engineer")


def test_developer_keeps_its_dev() -> None:
    """Abbreviations expand as whole tokens only."""
    assert title_key("Developer") == "developer"


# --------------------------------------------------------------- location


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Bengaluru", "bangalore"),
        ("Bangalore", "bangalore"),
        ("Bengaluru, Karnataka, India", "bangalore"),
        ("Work From Home", "remote"),
        ("WFH", "remote"),
        ("New Delhi", "delhi"),
        ("Pune, Maharashtra", "pune"),
        ("Kolkata, West Bengal", "kolkata"),
        ("West Bengal", "west bengal"),  # the region *is* the location: it stands
        ("Goa", "goa"),
        ("  ", None),
        (None, None),
    ],
)
def test_the_same_place_under_different_names(raw: str | None, expected: str | None) -> None:
    assert location_key(raw) == expected


def test_no_location_is_not_the_same_as_remote() -> None:
    """Treating a missing location as remote would merge every location-less
    listing from a source into one phantom job."""
    assert location_key(None) is None
    assert location_key("Remote") == "remote"


# --------------------------------------------------------------- job_key


def test_job_key_is_deterministic_across_processes() -> None:
    """Python's `hash()` is salted per process, so a key built on it would
    change at every restart and orphan every row in the database."""
    import subprocess
    import sys

    script = (
        "import sys; sys.path.insert(0, 'src');"
        "from liveness.domain.identity import job_key;"
        "print(job_key('Acme Pvt Ltd', 'Sr Backend Engineer', 'Bengaluru'))"
    )
    out = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert out == job_key("Acme Pvt Ltd", "Sr Backend Engineer", "Bengaluru")


def test_job_key_is_stable_for_known_inputs() -> None:
    """A golden test, and the only reason it exists: `job_key` is a storage
    format. Changing how it is computed re-keys every row, every Redis member
    and every deck reference. If this test fails, the change was either
    deliberate and needs a migration, or accidental and needs reverting."""
    assert job_key("Acme Pvt Ltd", "Sr Backend Engineer", "Bengaluru") == "b81754efa75b57cf"
    assert job_key("Acme Technologies", "Backend Engineer", None) == "c8f703d7be540efd"


def test_variant_spellings_of_one_posting_produce_one_key() -> None:
    assert job_key("Acme Pvt Ltd", "Sr. Backend Engineer", "Bengaluru") == job_key(
        "ACME PRIVATE LIMITED", "Senior Backend Engineer", "Bangalore, Karnataka"
    )


def test_different_roles_produce_different_keys() -> None:
    base = job_key("Acme", "Backend Engineer", "Pune")
    assert base != job_key("Acme", "Frontend Engineer", "Pune")
    assert base != job_key("Acme", "Backend Engineer", "Mumbai")
    assert base != job_key("Globex", "Backend Engineer", "Pune")
    assert base != job_key("Acme", "Backend Engineer", None)


def test_field_boundaries_cannot_be_confused() -> None:
    """Without a separator the digest of ("ab", "c") and ("a", "bc") would be
    the same, and two unrelated jobs would share one key."""
    assert job_key("ab", "c d", "e") != job_key("a", "b c d", "e")


def test_key_length_matches_the_memory_estimate() -> None:
    assert len(job_key("Acme", "Engineer", "Pune")) == JOB_KEY_LENGTH == 16


@pytest.mark.parametrize(
    ("company", "title"), [("", "Engineer"), ("!!!", "Engineer"), ("Acme", "")]
)
def test_an_unusable_input_fails_loudly(company: str, title: str) -> None:
    """Minting a key from nothing would give every such listing the same key."""
    with pytest.raises(ValueError):
        job_key(company, title, None)


def test_no_collisions_across_a_realistic_corpus() -> None:
    companies = [f"Company {i} Pvt Ltd" for i in range(60)]
    titles = ["Backend Engineer", "Frontend Engineer", "Data Scientist", "SDET", "Product Manager"]
    locations = ["Bangalore", "Pune", "Remote", None]
    keys = [job_key(c, t, loc) for c in companies for t in titles for loc in locations]
    assert len(set(keys)) == len(keys)


# --------------------------------------------------------------- listing id


def test_stable_job_id_is_namespaced_by_source() -> None:
    """Source ids are unique within a source, not across them. Two boards will
    eventually both hand us `12345`."""
    assert stable_job_id("Greenhouse", "12345") == "greenhouse:12345"
    assert stable_job_id("lever", "12345") != stable_job_id("greenhouse", "12345")


def test_stable_job_id_stays_readable() -> None:
    """Not hashed: an operator going from a row to the source's own record
    should not need a lookup table to do it."""
    assert "12345" in stable_job_id("greenhouse", "12345")


@pytest.mark.parametrize(("source", "source_id"), [("", "1"), ("greenhouse", "")])
def test_stable_job_id_requires_both_parts(source: str, source_id: str) -> None:
    with pytest.raises(ValueError):
        stable_job_id(source, source_id)
