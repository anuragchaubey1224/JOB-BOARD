"""Part 8 — the HTTP surface, and the one place that opens a connection.

Two jobs, and the second is the bigger one:

* four handlers, each of which parses, calls one thing and serialises;
* the **composition root** — the only module in the system that reads a DSN,
  opens a pool or constructs a client. Every other part takes its
  collaborators as arguments, which is why every other part is testable in
  milliseconds without Docker.
"""

from liveness.api.app import create_app
from liveness.api.runtime import Runtime, Tuning, build

__all__ = ["Runtime", "Tuning", "build", "create_app"]
