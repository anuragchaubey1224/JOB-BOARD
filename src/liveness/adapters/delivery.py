"""Map the product's delivered job payload onto `job` + `listing_liveness`.

This module exists so the system is shown running on the **actual payload
shape** rather than on a convenient fiction. Everything in it was written
against the 59 real records of the measured corpus (10 batches), and the
choices it makes are the ones that payload forced.

The headline choice: **classification reads the apply URL, not the `source`
field.** That looks like a detail and is not. §4.4 of the design records the
measured class mix as A 8.5% / B 16.9% / C 61.0% / D 13.6%, and those four
numbers are exactly what you get by trusting `source`. Trusting the URL
instead gives A 6.8% / B 28.8% / C 64.4% / D 0%, and the difference is three
separate bugs:

1. **`source: "digest"` is not a source.** It is how a job was *delivered* —
   a digest email — and 8 of 59 records carry it. Their real hosts are
   unstop x2, linkedin x3, indeed, instahyre, and one `jobs.ashbyhq.com`.
   That last one is an authoritative ATS being swept as an unknown.
2. **`source: "zoho"` was counted authoritative and is not.** Absence from a
   feed proves closure only when the feed enumerates *every* open req
   (§4.4). A Zoho Recruit tenant career page is one listing at a time. Calling
   it Tier A means a sweep could conclude "not in the feed, therefore closed"
   from a feed that never claimed to be complete — a **false close**, the one
   error P3 says costs more than all the others.
3. **The D bucket was entirely artificial.** It was `digest`. Classify by
   host and nothing is unclassified, because every record has an apply URL.

The second direction matters too: a `source: "foundit"` record in the corpus
carries a `linkedin.com` apply URL, and one labelled `linkedin_vendor` points
at `jobs.lever.co`. The label describes *where the record was found*. The URL
describes *what we have to talk to*, and only the second one decides what a
probe costs and what its answer is worth.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from liveness.domain.enums import SourceClass
from liveness.domain.models import Job, Listing

# --------------------------------------------------------------------------
# Host classification
# --------------------------------------------------------------------------

#: Hosts whose operator publishes a feed that enumerates *every* open req for a
#: board. Membership here is what licenses "absent from the feed, therefore
#: closed", so it is deliberately short: a host earns Tier A by having a
#: documented endpoint that returns the complete list, not by being an ATS.
AUTHORITATIVE_HOSTS: dict[str, str] = {
    "boards.greenhouse.io": "greenhouse",
    "job-boards.greenhouse.io": "greenhouse",
    "api.greenhouse.io": "greenhouse",
    "jobs.lever.co": "lever",
    "api.lever.co": "lever",
    "jobs.ashbyhq.com": "ashby",
    "api.ashbyhq.com": "ashby",
}

#: Matched as a suffix, because every tenant gets its own subdomain.
AUTHORITATIVE_SUFFIXES: tuple[tuple[str, str], ...] = (
    (".myworkdayjobs.com", "workday"),
    (".wd1.myworkdayjobs.com", "workday"),
    (".wd3.myworkdayjobs.com", "workday"),
)

#: Direct pages we can fetch without a serious rate limit. An ATS *page*
#: without an enumerable feed belongs here, not above — see the zoho note.
SCRAPEABLE_HOSTS: dict[str, str] = {
    "unstop.com": "unstop",
    "internshala.com": "internshala",
    "instahyre.com": "instahyre",
    "wellfound.com": "wellfound",
    "angel.co": "wellfound",
}

SCRAPEABLE_SUFFIXES: tuple[tuple[str, str], ...] = (
    (".zohorecruit.in", "zoho"),
    (".zohorecruit.com", "zoho"),
    (".recruitee.com", "recruitee"),
    (".workable.com", "workable"),
    (".bamboohr.com", "bamboohr"),
)

#: Rate-limited or bot-protected. 64% of the measured corpus, and 56% is one
#: host. This is the whole reason the budget work in §7 exists.
HARD_HOSTS: dict[str, str] = {
    "linkedin.com": "linkedin",
    "in.linkedin.com": "linkedin",
    "naukri.com": "naukri",
    "indeed.com": "indeed",
    "in.indeed.com": "indeed",
    "foundit.in": "foundit",
    "monsterindia.com": "foundit",
    "glassdoor.com": "glassdoor",
    "glassdoor.co.in": "glassdoor",
    "shine.com": "shine",
    "timesjobs.com": "timesjobs",
}


@dataclass(frozen=True, slots=True)
class Classification:
    """What the apply URL says about how this listing can be verified."""

    source: str
    source_class: SourceClass
    ats_board: str | None = None
    ats_req_id: str | None = None


def host_of(url: str | None) -> str:
    """Bare host, lowercased, `www.` dropped. Empty string for anything
    unparseable, so callers branch on one thing rather than two."""
    if not url:
        return ""
    try:
        netloc = urlparse(url).netloc.lower()
    except ValueError:
        return ""
    return netloc.split("@")[-1].split(":")[0].removeprefix("www.")


def _suffix_match(host: str, table: tuple[tuple[str, str], ...]) -> str | None:
    for suffix, name in table:
        if host.endswith(suffix):
            return name
    return None


# Path shapes, measured from the corpus:
#   job-boards.greenhouse.io/enterpret/jobs/7723230003
#   jobs.lever.co/hevodata/993a3ed3-3014-432f-b0f4-28d300d58d9a/apply
#   jobs.ashbyhq.com/oaknorth/9bb335d1-9f05-4034-aee9-e62a9b3dcf97/application
#   mnrtechnologies.zohorecruit.in/jobs/Careers/189745000001430002
_ATS_PATHS: dict[str, re.Pattern[str]] = {
    "greenhouse": re.compile(r"^/(?:embed/job_app\?for=)?(?P<board>[^/?#]+)/jobs/(?P<req>\d+)"),
    "lever": re.compile(r"^/(?P<board>[^/?#]+)/(?P<req>[0-9a-f-]{8,})"),
    "ashby": re.compile(r"^/(?P<board>[^/?#]+)/(?P<req>[0-9a-f-]{8,})"),
    "workday": re.compile(r"^/(?:[a-z-]+/)?(?P<board>[^/?#]+)/job/[^/]+/(?P<req>[^/?#]+)"),
}


def ats_identity(source: str, url: str) -> tuple[str | None, str | None]:
    """`(board, req_id)` for an ATS URL, `(None, None)` otherwise.

    The board is the batching key: §6 makes Tier-A probes cheap by reading one
    feed per board rather than one request per listing, and the corpus already
    shows the win — two separate Enterpret requisitions arrived in the same
    batch, so one feed read verifies both.
    """
    pattern = _ATS_PATHS.get(source)
    if pattern is None:
        return None, None
    match = pattern.match(urlparse(url).path or "")
    if match is None:
        return None, None
    return match.group("board"), match.group("req")


def classify(apply_url: str | None, *, label: str | None = None) -> Classification:
    """Decide source and verifiability from the URL, falling back to the label.

    The fallback exists only for a record whose apply URL is missing or
    unparseable — 0 of 59 in the corpus, but a payload is not a contract. When
    it fires the result is UNKNOWN, which §4.4 treats as HARD: the expensive,
    safe direction. A misclassification that makes us probe *more* is a budget
    problem; one that makes us trust a feed we do not have is a false close.
    """
    host = host_of(apply_url)

    if not host:
        return Classification(source=_slug(label) or "unknown", source_class=SourceClass.UNKNOWN)

    name = AUTHORITATIVE_HOSTS.get(host) or _suffix_match(host, AUTHORITATIVE_SUFFIXES)
    if name is not None:
        board, req = ats_identity(name, apply_url or "")
        if board is None:
            # An ATS host whose path we do not recognise. Downgrade rather
            # than guess: Tier A without a board cannot be batched, and
            # `Listing` refuses the combination anyway (and is right to).
            return Classification(source=name, source_class=SourceClass.SCRAPEABLE)
        return Classification(
            source=name,
            source_class=SourceClass.AUTHORITATIVE,
            ats_board=board,
            ats_req_id=req,
        )

    name = SCRAPEABLE_HOSTS.get(host) or _suffix_match(host, SCRAPEABLE_SUFFIXES)
    if name is not None:
        return Classification(source=name, source_class=SourceClass.SCRAPEABLE)

    name = HARD_HOSTS.get(host)
    if name is not None:
        return Classification(source=name, source_class=SourceClass.HARD)

    # An unrecognised host is a company careers page far more often than not —
    # `sambanova.ai`, `jobs.ea.com` and `accenture.com` in the corpus, all
    # three of them ordinary pages that answer a GET. Treating them as
    # SCRAPEABLE rather than UNKNOWN is a claim about cost, not about
    # authority: nothing here can ever prove closure by absence.
    return Classification(source=_company_source(host), source_class=SourceClass.SCRAPEABLE)


def _company_source(host: str) -> str:
    """A per-company source name, so one careers page being slow or blocked
    cannot throttle every other company's."""
    return f"careers:{host}"


# --------------------------------------------------------------------------
# Identity
# --------------------------------------------------------------------------

#: **Legal forms only.** The first version of this list also held
#: `technologies`, `solutions`, `systems`, `global` and `india`, which looked
#: like the same kind of word and is not: stripping them turned
#: `mnr technologies global pvt ltd` into `mnr`, a key that would have merged
#: every unrelated company whose name starts the same way. A legal form is
#: genuinely never part of what distinguishes two employers. A descriptor
#: usually is.
_LEGAL_SUFFIXES = (
    "private limited",
    "pvt ltd",
    "pvt limited",
    "p ltd",
    "pte ltd",
    "pty ltd",
    "llp",
    "ltd",
    "limited",
    "inc",
    "incorporated",
    "llc",
    "corp",
    "corporation",
    "gmbh",
    "plc",
    "nv",
    "bv",
    "ag",
    "sarl",
)

_PUNCT = re.compile(r"[^a-z0-9]+")

#: Below this, a shared prefix is a coincidence rather than evidence.
#: Measured on the corpus's 54 distinct employers: at 10 characters there are
#: exactly two prefix pairs and **both are true duplicates** —
#: `electronicarts`/`electronicartsea` and
#: `mnrtechnologies`/`mnrtechnologiesglobal`. The shortest real keys are `gp`,
#: `ibm`, `sap` and `citi`, so nothing short is at risk. The counterexample
#: the threshold exists for is `info` against `infosys`: four characters, and
#: two completely different companies.
MIN_DISTINCTIVE_PREFIX = 10


def company_key(name: str | None, *, domain: str | None = None) -> str:
    """The identity the whole of R2 rests on.

    A domain wins when we have one. `mnrtechnologies.com` is a fact about the
    employer; `mnr technologies global pvt ltd` is a fact about whoever typed
    the posting. The corpus has that exact pair — the same internship twice,
    two days apart, as `a71a97a254` (zoho) and `5d97d50fdd` (foundit) — and
    only one of the two records carries a domain, which is why name
    normalisation has to work on its own as well.

    This function is deliberately **pure and conservative**: strip the legal
    form, drop everything that is not alphanumeric, stop. It will not collapse
    `mnrtechnologies` and `mnrtechnologiesglobal` on its own, and it should
    not — two keys can only be judged against each other, and a pure function
    sees one name at a time. That judgement is `CompanyResolver`'s.
    """
    if domain:
        # The field holds a bare domain in every record of the corpus, but
        # `https://www.acme.com/careers` parses to the host `https` if you
        # assume that, so handle both shapes rather than trust the sample.
        text = domain.strip().lower()
        root = host_of(text) if "//" in text else host_of(f"//{text}")
        root = (root or text).removeprefix("www.").split("/")[0]
        # Drop the TLD only; `acmerobotics.com` -> `acmerobotics`.
        parts = root.split(".")
        if len(parts) > 1:
            root = ".".join(parts[:-1])
        collapsed = _PUNCT.sub("", root)
        if collapsed:
            return collapsed

    text = _PUNCT.sub(" ", (name or "").lower()).strip()
    if not text:
        raise ValueError("company_key needs a name or a domain")

    changed = True
    while changed:
        changed = False
        for suffix in _LEGAL_SUFFIXES:
            if text.endswith(" " + suffix):
                stripped = text[: -len(suffix) - 1].strip()
                if stripped:  # never strip a name down to nothing
                    text, changed = stripped, True
                    break
    return _PUNCT.sub("", text) or _PUNCT.sub("", (name or "").lower())


class CompanyResolver:
    """Collapses company keys that are the same employer written two ways.

    **Why this is not a pure function.** `mnrtechnologies` and
    `mnrtechnologiesglobal` are one employer, and no amount of looking at
    either string alone will say so — the evidence is that the other one
    exists. Resolution is a judgement between candidates, so it needs the set
    of candidates, so it needs state. Pretending otherwise is how the first
    version of the suffix list ended up stripping `technologies`.

    **The rule.** A key that is a prefix of a key already seen resolves to the
    shorter one, provided the shared prefix is at least
    `MIN_DISTINCTIVE_PREFIX` characters. Shorter wins because the extra tail
    is almost always a descriptor somebody appended (`...global`, `...ea`),
    and because it makes the result independent of arrival order.

    **What it will get wrong.** A real company whose name is a long extension
    of another real company's. The corpus has none, and the threshold keeps
    the plausible ones (`info`/`infosys`) apart — but this is a heuristic over
    names, and the honest mitigation is the one above it: when a record
    carries `company_domain`, that is used instead and none of this runs.

    In-memory because ingest is batch work on one delivery. Seed it from the
    `job` table's distinct `company_key`s to resolve across deliveries; the
    rule does not change, only how much it has seen.
    """

    __slots__ = ("_canonical", "_min_prefix")

    def __init__(
        self, known: Iterable[str] = (), *, min_prefix: int = MIN_DISTINCTIVE_PREFIX
    ) -> None:
        self._min_prefix = min_prefix
        self._canonical: set[str] = set()
        for key in known:
            self.resolve(key)

    def resolve(self, key: str) -> str:
        """The canonical key for `key`, remembering it for later calls."""
        if key in self._canonical:
            return key

        if len(key) >= self._min_prefix:
            # Snapshot: the loop retires keys from the set it walks.
            for seen in tuple(self._canonical):
                if key.startswith(seen) and len(seen) >= self._min_prefix:
                    return seen
                if seen.startswith(key):
                    # The new key is the shorter one: it becomes canonical and
                    # the longer one is retired, so both spellings land here
                    # whichever order they arrive in.
                    self._canonical.discard(seen)
                    self._canonical.add(key)
                    return key

        self._canonical.add(key)
        return key

    @property
    def known(self) -> frozenset[str]:
        return frozenset(self._canonical)


_TITLE_NOISE = re.compile(
    r"\b(?:urgent(?:ly)?|immediate|hiring|wfh|work from home|apply now|"
    r"fresher[s]?|20\d\d(?:\s*batch)?|[a-z]?\d+\s*lpa)\b"
)
_BRACKETED = re.compile(r"[\(\[\{][^)\]\}]*[\)\]\}]")


def title_norm(title: str | None) -> str:
    """Normalised title. Drops bracketed asides and recruiter noise, both of
    which vary between two postings of the same role and neither of which
    changes what the role is."""
    text = (title or "").lower()
    text = _BRACKETED.sub(" ", text)
    text = _TITLE_NOISE.sub(" ", text)
    text = _PUNCT.sub(" ", text)
    return " ".join(text.split())


_REMOTE = re.compile(r"\b(remote|anywhere|wfh)\b")


def location_norm(location: str | None) -> str | None:
    """Normalised location, or None when there is nothing to normalise.

    Remote collapses to the single token `remote`: "India (Remote)" and
    "Remote - India" are the same place for the purpose of deciding whether
    two postings are the same job, and keeping the country would split them.
    """
    text = (location or "").lower()
    if not text.strip():
        return None
    if _REMOTE.search(text):
        return "remote"
    text = _PUNCT.sub(" ", text)
    return " ".join(text.split()) or None


def job_key_for(title: str, company: str, location: str | None) -> str:
    """A 16-hex-character key over the normalised triple.

    Content-addressed rather than a counter, so two processes ingesting the
    same job from different feeds derive the same key without talking to each
    other — which is what lets ingest be idempotent and parallel.

    Sixteen characters to match the shape the upstream already uses for its ids;
    64 bits of a SHA-256 over a space this size collides with probability far
    below the rate at which the normalisation itself is wrong.
    """
    raw = f"{title}\x1f{company}\x1f{location or ''}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# --------------------------------------------------------------------------
# Timestamps
# --------------------------------------------------------------------------


def parse_timestamp(value: Any) -> datetime | None:
    """Parse the two shapes `date_posted` actually arrives in.

    The corpus holds both `2026-12-06T16:24:26Z` and
    `2026-12-06T15:55:46.62272` — the second with no zone at all. A naive
    timestamp read as local time rather than UTC moves a posting by hours,
    which is a visible error in `λT` on a short-TTL source. Naive values are
    read as UTC and that choice is stated here rather than inherited from
    whatever `fromisoformat` happens to do.
    """
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


# --------------------------------------------------------------------------
# The adapter
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Adapted:
    """One delivered record, split into the two rows it becomes."""

    job: Job
    listing: Listing
    posted_at: datetime | None
    #: Other `stable_job_id`s the upstream merged into this record before delivering
    #: it. See `iter_records` for why they cannot be turned into listings.
    collapsed: tuple[str, ...] = ()


class UnusableRecord(ValueError):
    """A record that cannot become a listing. Raised rather than skipped so
    the caller decides — a silent drop is a job nobody checks."""


def adapt(
    record: dict[str, Any], *, now: datetime, resolver: CompanyResolver | None = None
) -> Adapted:
    """One delivered record → `(Job, Listing)`.

    `now` is the fallback for `first_seen_at` and is passed in rather than
    read, because an adapter that reads a clock cannot be tested for what it
    does at a particular moment.

    Without a `resolver` the company key is whatever this record alone
    supports. `adapt_payload` supplies one; see its note on why that takes two
    passes.
    """
    meta = record.get("job_metadata") or {}

    stable_job_id = str(record.get("stable_job_id") or meta.get("job_id") or "").strip()
    if not stable_job_id:
        raise UnusableRecord("record has neither stable_job_id nor job_metadata.job_id")

    # Three fields hold a URL and they do not agree; `apply_url` is the one
    # the user is actually sent to, so it is the one whose liveness matters.
    apply_url = _first_url(record.get("apply_url"), meta.get("job_url"), meta.get("link"))
    if not apply_url:
        raise UnusableRecord(f"{stable_job_id}: no apply URL on any of three fields")

    classification = classify(apply_url, label=meta.get("source"))

    title = _first_text(
        meta.get("clean_title"),
        meta.get("normalized_title"),
        record.get("job_title"),
        meta.get("title"),
    )
    company = _first_text(meta.get("company_name"), record.get("company"), meta.get("company"))
    if not title or not company:
        raise UnusableRecord(f"{stable_job_id}: needs both a title and a company")

    key_company = company_key(company, domain=meta.get("company_domain"))
    if resolver is not None:
        key_company = resolver.resolve(key_company)
    key_title = title_norm(title)
    key_location = location_norm(record.get("location") or meta.get("location"))

    posted_at = parse_timestamp(meta.get("date_posted"))
    key = job_key_for(key_title, key_company, key_location)

    return Adapted(
        job=Job(
            job_key=key,
            title_norm=key_title,
            company_key=key_company,
            location_norm=key_location,
            # The posting's own date when it has one: a job first seen today
            # that was posted 116 days ago is 116 days old, and the survival
            # prior (§6 Tier C) is a function of real age, not of when we
            # happened to notice.
            first_seen_at=posted_at or parse_timestamp(record.get("created_at")) or now,
        ),
        listing=Listing(
            stable_job_id=stable_job_id,
            job_key=key,
            source=classification.source,
            source_class=classification.source_class,
            apply_url=apply_url,
            ats_board=classification.ats_board,
            ats_req_id=classification.ats_req_id,
        ),
        posted_at=posted_at,
        collapsed=tuple(str(c) for c in (meta.get("collapsed_identities") or [])),
    )


def _first_url(*candidates: Any) -> str | None:
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text and host_of(text):
            return text
    return None


def _first_text(*candidates: Any) -> str | None:
    for candidate in candidates:
        text = str(candidate or "").strip()
        if text:
            return text
    return None


def _slug(value: str | None) -> str:
    return _PUNCT.sub("_", (value or "").lower()).strip("_")


def iter_records(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Walk the delivery envelope: `{"batches": [{"jobs": [...]}, ...]}`.

    **`siblings` is not walked, and that is not an oversight.** The name
    suggests other copies of the same job; the corpus says otherwise — the
    51 records that carry it list *other jobs in the same delivered batch*,
    different companies and different titles. Reading it as duplicate
    identity would merge unrelated jobs under one `job_key` and close them
    together, which is the worst failure this system has.

    `collapsed_identities` *is* the duplicate signal, and it is carried
    through on `Adapted` rather than turned into listings: all three
    occurrences in the corpus point at ids that are no longer in the payload
    at all, so we know a merge happened but have no URL to probe. Recording
    the fact is honest; inventing a listing for it would not be.
    """
    for batch in payload.get("batches") or ():
        yield from batch.get("jobs") or ()


def adapt_payload(
    payload: dict[str, Any], *, now: datetime, known_companies: Iterable[str] = ()
) -> tuple[list[Adapted], list[tuple[str, str]]]:
    """Adapt a whole delivery. Returns `(adapted, rejected)`.

    **Two passes, deliberately.** `CompanyResolver` decides by comparing a key
    against the ones it has seen, so a single streaming pass would hand the
    first record a key that a later record retires — `mnrtechnologiesglobal`
    if it happened to arrive before `mnrtechnologies`, and the other way round
    on a different day. The first pass only collects keys; the second resolves
    against the complete set. The cost is parsing twice, which for a delivery
    of 59 records is nothing and for a delivery of any size is linear.

    `known_companies` seeds the resolver from `job.company_key`, so identity
    holds across deliveries and not just within one.

    Rejections are returned, not logged and dropped. A record that cannot be
    turned into a listing is a job the user may still be shown and that
    nothing will ever check, so the count belongs in front of whoever runs the
    ingest.
    """
    resolver = CompanyResolver(known_companies)
    for record in iter_records(payload):
        try:
            resolver.resolve(adapt(record, now=now).job.company_key)
        except (UnusableRecord, ValueError):
            continue  # pass two reports it

    adapted: list[Adapted] = []
    rejected: list[tuple[str, str]] = []
    for record in iter_records(payload):
        try:
            adapted.append(adapt(record, now=now, resolver=resolver))
        except (UnusableRecord, ValueError) as exc:
            rejected.append((str(record.get("stable_job_id") or "?"), str(exc)))
    return adapted, rejected
