"""Part 10 — measurement, including the measurement the design is waiting on.

Pure arithmetic over counts the store supplies. Nothing here opens a
connection or reads a clock, so every number it produces can be checked by
hand in a test.
"""

from liveness.metrics.hazard import MIN_CLOSURES_TO_TRUST, HazardFit, fit, render

__all__ = ["MIN_CLOSURES_TO_TRUST", "HazardFit", "fit", "render"]
