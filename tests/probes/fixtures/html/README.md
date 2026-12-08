# HTML fixtures

`ats/*.json` are **trimmed copies of real responses**, captured while writing
Part 4 from public job boards (Greenhouse `airbnb`, Lever `leverdemo`, Ashby
`ashby`). Field names and id types are therefore observed, not assumed.
`ashby_board_unlisted.json` is the one exception and says so in the file: the
live board had no unlisted postings, so that case is derived by flipping a flag.

`html/*.html` are **constructed**. Capturing a genuinely expired posting means
waiting for one to expire on a source that blocks automated requests, so these
reproduce the documented shapes instead:

| file | what it is |
|---|---|
| `linkedin_soft_404.html` | 200 OK, redirected to a jobs-collection page |
| `linkedin_live.html` | 200 OK, still on the job URL |
| `validthrough_expired.html` | JSON-LD `JobPosting` with a past `validThrough` |
| `validthrough_future.html` | the same, still valid |
| `graph_jobposting.html` | `JobPosting` nested in an `@graph`, as some sites emit |
| `closed_phrase.html` | the page says the role is no longer accepting applications |
| `phrase_in_sidebar.html` | the phrase, but about a *different* role — the false positive |

The distinction matters when reading the test results: the ATS parsers are
verified against real data, the HTML signals against reproductions.
