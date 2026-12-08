"""The read path.

One `SMISMEMBER` per render against a shared verdict, no join, no per-user
state, no network probe. This is where the problem statement is answered: a
job closed at the source stops being shown, and it stops being shown to
everyone at once because nobody holds a private copy of the answer.
"""

from liveness.gate.gate import LivenessGate
from liveness.gate.models import DeckItem, GatedDeck, GateSource, ShownJob
from liveness.gate.selection import impression_counts, select

__all__ = [
    "DeckItem",
    "GateSource",
    "GatedDeck",
    "LivenessGate",
    "ShownJob",
    "impression_counts",
    "select",
]
