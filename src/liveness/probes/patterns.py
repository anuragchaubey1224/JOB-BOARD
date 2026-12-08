"""What a live job page looks like, per source, and what a dead one says.

Both tables are data rather than code because both change for reasons that have
nothing to do with this system: a source redesigns its URLs, or reworks the
wording of its expiry page. Neither should be a deploy, and in the finished
system these belong next to `source_policy`. They are here as defaults.
"""

from __future__ import annotations

import re

#: What a canonical job URL looks like on each source.
#:
#: Used for one thing: deciding whether the URL we *arrived* at is still a job
#: page. An expired posting on the largest source answers `200 OK` and
#: redirects to a jobs-collection page, so a checker that trusts status codes
#: marks the majority of a real corpus as open forever.
#:
#: Observed while capturing fixtures for this part: requesting a Greenhouse
#: board page redirected to `careers.<company>.com/positions/` — a collection
#: page, 200 OK, with no job on it. The pattern is not hypothetical.
JOB_URL_PATTERNS: dict[str, re.Pattern[str]] = {
    "linkedin": re.compile(r"linkedin\.com/jobs/view/\d+"),
    "indeed": re.compile(r"indeed\.[a-z.]+/(viewjob|job)\b"),
    "naukri": re.compile(r"naukri\.com/job-listings-"),
    "internshala": re.compile(r"internshala\.com/(internship|job)/detail/"),
    "unstop": re.compile(r"unstop\.com/(o/|jobs/|internships/)"),
    "instahyre": re.compile(r"instahyre\.com/job-"),
    "foundit": re.compile(r"foundit\.(in|com)/job/"),
    "greenhouse": re.compile(r"(boards|job-boards)\.greenhouse\.io/[^/]+/jobs/\d+"),
    "lever": re.compile(r"jobs\.lever\.co/[^/]+/[0-9a-f-]{36}"),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/[^/]+/[0-9a-f-]{36}"),
    "zoho": re.compile(r"zohorecruit\.com/.*/(jobs|JobDetail)"),
}

#: Collection and error destinations an expired posting lands on.
#:
#: Checked in addition to the pattern above, because "does not look like a job
#: URL" and "looks like the place expired jobs go" are different claims, and
#: the second one is much harder to be wrong about.
EXPIRY_DESTINATIONS: tuple[re.Pattern[str], ...] = (
    re.compile(r"linkedin\.com/jobs/(collections|search)"),
    re.compile(r"/jobs/?$"),
    re.compile(r"/positions/?$"),
    re.compile(r"/careers/?$"),
    re.compile(r"/job-not-found|/expired|/notfound"),
)

#: Phrases a page uses when the role is gone.
#:
#: The weakest of the closing signals — a page can say this about a *different*
#: role in a sidebar — which is why it is checked last and carries lower
#: confidence. It is also why a single one of these cannot remove a job on its
#: own: the source classes that get scraped are Tier C, and rule 3 of the
#: rollup needs *every* listing closed before a job goes.
CLOSED_PHRASES: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"no longer accepting applications",
        r"this (job|position|posting|role) (is|has been) (no longer|closed|filled|expired)",
        r"(job|position|posting) (has )?expired",
        r"applications? (are |is )?(now )?closed",
        r"this (job|posting) is no longer available",
        r"position has been filled",
        r"we are no longer hiring for this",
        r"no longer available",
    )
)

#: Where schema.org JobPosting data lives in a page.
JSON_LD_BLOCK = re.compile(
    r"<script[^>]+type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>",
    re.DOTALL | re.IGNORECASE,
)
