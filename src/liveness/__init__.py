"""Job liveness — never show a job that has closed at the source.

Design, data model and cost analysis: `architecture.md` at the repo root.

Layering (enforced by `tests/test_architecture.py`):

    domain  <-  store  <-  services (gate / sweeper / preflight)  <-  api
       ^                        ^
       +---- probes ------------+
       +---- scheduler ---------+

Dependencies point inward only.  `domain` imports nothing of ours; `probes` and
`scheduler` import `domain` and nothing else, which is what lets the rollup
truth table and the sqrt-rule be unit tests rather than integration tests.
"""

__version__ = "0.1.0"
