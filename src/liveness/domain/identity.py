"""Turning a source's listing into a canonical job identity.

This is the quiet prerequisite for R2.  "Remove it for every user" is only
correct if the three copies of a role that arrived from three boards are known
to be the same role.  Get it wrong in one direction and a closed job stays
visible through its other copy; get it wrong in the other and closing one job
removes a different, live one.

Those two errors are not symmetric, and the asymmetry decides the design:

* **a missed match** leaves one stale listing visible until it is probed on its
  own — bad, bounded, and self-correcting;
* **a false match** removes a live job from every deck, with no probe that will
  ever contradict it, because the system is not looking at that job any more.

So normalisation strips only what carries no identity, and anything beyond that
is a *resolution* question — a judgement with a guard on it — rather than part
of the key.  `company_key` is deterministic and conservative; `same_company`
is the separate, explicitly-bounded step.

**Where this departs from architecture.md §4.1.** That section says
`mnrtechnologies` and `mnr technologies global pvt ltd` must collapse to one
key by stripping non-alphanumerics and legal suffixes.  They do not: stripping
`pvt` and `ltd` leaves `mnrtechnologiesglobal`, which is not `mnrtechnologies`.
No purely local normalisation closes that gap, because `global` is part of some
companies' names and noise in others.  `same_company` closes it with a stated
guard; the key function stays conservative.  Open item #3 remains open —
this is the start of entity resolution, not the whole of it.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata

# --------------------------------------------------------------------------- #
#  vocabulary
# --------------------------------------------------------------------------- #

#: Legal forms.  These carry no identity in any jurisdiction — a company is the
#: same company whether or not its name is written with "Pvt Ltd" after it.
#: Stripping them is safe in a way that stripping anything else is not.
_LEGAL_SUFFIXES = frozenset(
    [
        "pvt",
        "private",
        "ltd",
        "limited",
        "llp",
        "llc",
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "co",
        "company",
        "gmbh",
        "mbh",
        "ag",
        "sa",
        "sas",
        "sarl",
        "bv",
        "nv",
        "plc",
        "pte",
        "pty",
        "sdn",
        "bhd",
        "srl",
        "spa",
        "oy",
        "ab",
        "oyj",
        "as",
        "kk",
        "kg",
        "ug",
        "eurl",
    ]
)

#: Tokens that may *follow* a company's name without changing which company it
#: is: the regional arm, the holding structure, the sector word.  Used only by
#: `same_company`, and only as a trailing remainder — never stripped from a key.
_TRAILING_QUALIFIERS = frozenset(
    [
        "global",
        "international",
        "worldwide",
        "india",
        "usa",
        "uk",
        "emea",
        "apac",
        "europe",
        "asia",
        "group",
        "holdings",
        "holding",
        "ventures",
        "enterprises",
        "industries",
        "technologies",
        "technology",
        "tech",
        "solutions",
        "systems",
        "services",
        "labs",
        "software",
        "digital",
        "consulting",
        "consultancy",
    ]
)

#: Minimum shared prefix, in characters, before `same_company` will merge.
#:
#: This is the guard that stops `apple` from absorbing `apple technologies pvt
#: ltd`: five characters is a plausible coincidence, fifteen is not.  Eight is
#: a judgement, and it is deliberately on the cautious side, because the error
#: it prevents is the expensive one.  Exposed as an argument so the composition
#: root can tune it without this module learning what configuration is.
MIN_SHARED_PREFIX = 8

#: Whole-token abbreviations.  Only expanded as complete tokens, so `dev` in
#: `developer` is untouched and `sr` in `sr engineer` is not.
_TITLE_ABBREVIATIONS = {
    "sr": "senior",
    "snr": "senior",
    "jr": "junior",
    "jnr": "junior",
    "engg": "engineering",
    "engr": "engineer",
    "mgr": "manager",
    "exec": "executive",
    "asst": "assistant",
    "assoc": "associate",
    "ii": "2",
    "iii": "3",
    "iv": "4",
}

#: Recruiting noise that appears in titles and is not part of the role.
_TITLE_NOISE = re.compile(
    r"""
    \b(
        urgent(ly)?\s+(hiring|required) | we\s+are\s+hiring | hiring\s+for |
        immediate\s+(joiner|joining) | apply\s+now | work\s+from\s+home |
        job\s+id | req(uisition)?\s*(id|no)?
    )\b
    """,
    re.VERBOSE,
)

#: Requisition numbers trailing a title: "Backend Engineer #4471", "... (R-20931)".
#: The en dash is deliberate and not a typo for a hyphen: job boards emit both,
#: and a pattern that only knows the hyphen leaves half the req ids in the key.
_TITLE_REQ_ID = re.compile(r"[\(\[#\-–]\s*[a-z]{0,3}[-\s]?\d{3,}\s*[\)\]]?\s*$")  # noqa: RUF001

#: Cities that arrive under more than one name.  A short, explicit table beats a
#: clever rule: every entry is a fact someone can check, and a wrong entry
#: merges two cities rather than silently distorting all of them.
_LOCATION_ALIASES = {
    "bengaluru": "bangalore",
    "bombay": "mumbai",
    "gurugram": "gurgaon",
    "calcutta": "kolkata",
    "madras": "chennai",
    "trivandrum": "thiruvananthapuram",
    "new delhi": "delhi",
    "delhi ncr": "delhi",
    "ncr": "delhi",
    "bangalore urban": "bangalore",
    "work from home": "remote",
    "wfh": "remote",
    "anywhere": "remote",
    "fully remote": "remote",
    "remote india": "remote",
}

#: Administrative regions and countries that qualify a city without naming one.
#:
#: Dropping these is safe in a way that dropping a city name is not: removing
#: "karnataka" from "bangalore karnataka" cannot merge Bangalore with Pune, it
#: can only stop one city from having two keys.  That is the cheap error, so
#: this list may be generous where `_TRAILING_QUALIFIERS` had to be cautious.
#:
#: Phrases, not tokens, because "west bengal" must not become "west".
#: Names that are also cities — delhi, chandigarh, puducherry — are absent on
#: purpose; "goa" is present and survives on its own through the fallback below.
_REGION_PHRASES = sorted(
    """
    andhra pradesh|arunachal pradesh|himachal pradesh|madhya pradesh|uttar pradesh
    |tamil nadu|west bengal|jammu and kashmir|jammu kashmir
    |assam|bihar|chhattisgarh|goa|gujarat|haryana|jharkhand|karnataka|kerala
    |maharashtra|manipur|meghalaya|mizoram|nagaland|odisha|orissa|punjab
    |rajasthan|sikkim|telangana|tripura|uttarakhand|ladakh
    |india|bharat|usa|united states|uk|united kingdom|canada|australia
    |singapore|germany|netherlands|ireland|uae|dubai region
    """.replace("\n", "").split("|"),
    key=lambda phrase: -len(phrase),
)
_REGION_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(p.strip()) for p in _REGION_PHRASES if p.strip()) + r")\b"
)

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _fold(raw: str) -> str:
    """Lowercase, strip accents, normalise whitespace.

    Accents are folded because the same employer is written `Zürich` on one
    board and `Zurich` on another, and two keys for one company is the missed
    match described at the top of this module.
    """
    decomposed = unicodedata.normalize("NFKD", raw)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(stripped.lower().split())


def _tokens(raw: str) -> list[str]:
    return [t for t in _NON_ALNUM.sub(" ", _fold(raw)).split() if t]


# --------------------------------------------------------------------------- #
#  company
# --------------------------------------------------------------------------- #


def company_tokens(raw: str) -> tuple[str, ...]:
    """Identity-bearing tokens of a company name, legal forms removed.

    Suffixes are stripped only from the end, and never all of them: a name that
    is *nothing but* legal forms keeps its tokens, because an empty key would
    collapse every such company into one.
    """
    tokens = _tokens(raw)
    while len(tokens) > 1 and tokens[-1] in _LEGAL_SUFFIXES:
        tokens.pop()
    return tuple(tokens)


def company_key(raw: str) -> str:
    """Canonical company key: identity tokens, concatenated.

    Concatenated rather than joined, because the same employer appears as both
    `mnrtechnologies` and `mnr technologies` and only a form without separators
    makes those equal.  The cost is that token boundaries are lost, which is why
    `same_company` works on characters rather than words.
    """
    return "".join(company_tokens(raw))


def same_company(left: str, right: str, *, min_shared_prefix: int = MIN_SHARED_PREFIX) -> bool:
    """Whether two company keys are the same employer.

    True when the keys are equal, or when one is a prefix of the other and
    everything after that prefix is made of trailing qualifiers — the regional
    arm, the holding word, the sector word.

    Both conditions are required, and the prefix length guard is what makes the
    rule safe:

        mnrtechnologies / mnrtechnologiesglobal   -> same   (15 chars, 'global')
        apple           / appletechnologies       -> not    (5 chars, too short)
        tata            / tataconsultancy         -> not    (4 chars, too short)
        acme            / acmefoods               -> not    ('foods' is a name)

    Deliberately not transitive, and deliberately not a key function.  It is a
    pairwise judgement used when deciding whether an incoming listing joins an
    existing job, which is where a human could also be asked.
    """
    if not left or not right:
        return False
    if left == right:
        return True

    shorter, longer = sorted((left, right), key=len)
    if not longer.startswith(shorter) or len(shorter) < min_shared_prefix:
        return False

    return _is_all_qualifiers(longer[len(shorter) :])


def _is_all_qualifiers(remainder: str) -> bool:
    """Whether a concatenated remainder splits entirely into qualifier words.

    Greedy longest-match, which is enough: the qualifier list has no entry that
    is a prefix of another, so there is nothing for backtracking to find.
    """
    if not remainder:
        return False
    position = 0
    while position < len(remainder):
        for candidate in sorted(_TRAILING_QUALIFIERS, key=len, reverse=True):
            if remainder.startswith(candidate, position):
                position += len(candidate)
                break
        else:
            return False
    return True


# --------------------------------------------------------------------------- #
#  title and location
# --------------------------------------------------------------------------- #


def title_key(raw: str) -> str:
    """Normalised job title.

    Seniority words are expanded, never removed.  `Senior Backend Engineer` and
    `Backend Engineer` are different jobs with different candidates, and
    merging them would close one when the other filled — which is a false match
    with a plausible-looking cause.
    """
    text = _fold(raw)
    text = _TITLE_NOISE.sub(" ", text)
    text = _TITLE_REQ_ID.sub("", text).strip()
    tokens = [_TITLE_ABBREVIATIONS.get(t, t) for t in _tokens(text)]
    return " ".join(tokens)


def location_key(raw: str | None) -> str | None:
    """Normalised location, or `None` when the source gave none.

    Three steps, in order: the whole string is checked against the alias table,
    then administrative regions are removed, then each surviving token is
    aliased.  "Bangalore", "Bengaluru, Karnataka" and "Bengaluru, Karnataka,
    India" all have to reach the same key, or the same role posted on three
    boards becomes three jobs and R2 silently stops applying to two of them.

    `None` and `"remote"` are kept distinct.  A posting with no stated location
    is not a remote posting, and treating it as one would merge every
    location-less listing from a source into a single phantom job.
    """
    if raw is None:
        return None
    folded = " ".join(_tokens(raw))
    if not folded:
        return None
    if folded in _LOCATION_ALIASES:
        return _LOCATION_ALIASES[folded]

    # Strip regions; if that leaves nothing, the region *was* the location
    # ("Goa", "West Bengal") and the original stands.
    without_region = " ".join(_REGION_RE.sub(" ", folded).split()) or folded
    if without_region in _LOCATION_ALIASES:
        return _LOCATION_ALIASES[without_region]
    return " ".join(_LOCATION_ALIASES.get(t, t) for t in without_region.split())


# --------------------------------------------------------------------------- #
#  keys
# --------------------------------------------------------------------------- #

#: Length of `job_key` in hex characters.  64 bits of BLAKE2b.
#:
#: At the design scale of one million jobs the birthday bound puts the chance of
#: any collision at about 2.7e-8 — n^2 / 2^65.  A collision would merge two
#: unrelated jobs, so it is worth being explicit that this is a risk accepted
#: with a number attached rather than one not noticed.  Sixteen characters is
#: also what the Redis memory estimate in §4.7 is built on.
JOB_KEY_LENGTH = 16

#: Changing this changes every key in the database.  It is a storage format, not
#: an implementation detail; `tests/domain/test_identity.py` pins known inputs
#: to known outputs so that a change has to be deliberate.
_JOB_KEY_VERSION = "v1"


def job_key(company: str, title: str, location: str | None = None) -> str:
    """The canonical id for a role.  Deterministic across processes and runs.

    A cryptographic digest rather than the readable triple, for two reasons:
    the triple is unbounded in length and would make a poor primary key, and it
    would put a company's name into every Redis entry and every log line.

    Not Python's `hash()`: that is salted per process, so the same job would get
    a different key after a restart.
    """
    fields = (
        _JOB_KEY_VERSION,
        company_key(company),
        title_key(title),
        location_key(location) or "",
    )
    if not fields[1]:
        raise ValueError(f"company normalised to empty: {company!r}")
    if not fields[2]:
        raise ValueError(f"title normalised to empty: {title!r}")

    # Unit separator: a byte that cannot occur in a normalised field, so
    # ("ab", "c") and ("a", "bc") cannot produce the same digest.
    payload = "\x1f".join(fields).encode("utf-8")
    return hashlib.blake2b(payload, digest_size=JOB_KEY_LENGTH // 2).hexdigest()


def resolve_or_mint(
    company: str,
    title: str,
    location: str | None,
    existing: dict[str, str],
    *,
    min_shared_prefix: int = MIN_SHARED_PREFIX,
) -> str:
    """Join an incoming listing to an existing job, or mint a new key for it.

    `existing` maps `company_key -> job_key` for the jobs already known under
    this exact `(title_key, location_key)`.  Narrowing by title and location
    before comparing companies is what keeps `same_company` honest: it is a
    loose rule, and it is only ever asked about two companies already hiring for
    the same role in the same place.

    The two-step shape is the point.  `job_key` alone is conservative and would
    leave `mnrtechnologies` and `mnr technologies global pvt ltd` as two jobs;
    making `job_key` itself clever enough to merge them would make every key in
    the database depend on a heuristic.  Instead the key function stays fixed
    and the heuristic lives in one call, at ingest, where it can be logged,
    measured, and later replaced by something better without a migration.

    **Consequence worth stating:** when resolution fires, the surviving
    `job_key` is the one minted from whichever spelling arrived first.  The key
    is opaque, so nothing reads meaning out of it — but it does mean the key is
    a function of arrival order, not of the name alone.  That is the price of
    not re-keying the database every time a tidier spelling shows up.
    """
    incoming = company_key(company)
    for known_key, known_job in existing.items():
        if same_company(incoming, known_key, min_shared_prefix=min_shared_prefix):
            return known_job
    return job_key(company, title, location)


def stable_job_id(source: str, source_id: str) -> str:
    """The source-scoped listing id, as stored in `listing_liveness`.

    Namespaced because source ids are only unique within a source, and two
    boards will eventually both hand us `12345`.  Kept readable rather than
    hashed: this one is for operators, who need to go from a row to the source's
    own record without a lookup table.
    """
    source_norm = _fold(source)
    if not source_norm or not source_id:
        raise ValueError(f"stable_job_id needs both parts, got {source!r} / {source_id!r}")
    return f"{source_norm}:{source_id.strip()}"
