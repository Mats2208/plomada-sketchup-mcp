"""0.7: from floors built side by side (each where an architect's sheet draws it) to one building.

A sheet places every floor plan at its own spot, so the floors cannot be stacked by their coordinates. The
columns can: structure runs through the building, so the translation that lands the most column centres of a
floor on the reference floor's column centres is the one that aligns them. align_offset finds it by voting over
every pair of centres, then refines it as the mean of the matched pairs.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

Vec = tuple[float, float]

MATCH_MM = 300.0  # a column centre this close to a reference centre matches it


def centres(columns: Sequence[dict]) -> list[Vec]:
    """The centre of each column record (round: at; outline: the mean of its ring), mm."""
    out = []
    for c in columns:
        if c.get("at") is not None:
            out.append((float(c["at"][0]), float(c["at"][1])))
        elif c.get("outline"):
            ring = c["outline"]
            out.append((sum(p[0] for p in ring) / len(ring), sum(p[1] for p in ring) / len(ring)))
    return out


def align_offset(floor: Sequence[Vec], reference: Sequence[Vec], tol: float = MATCH_MM) -> tuple[Vec, int]:
    """(dx, dy) that moves floor onto reference, and how many column centres then match. (0, 0) and 0 when
    either has no columns."""
    if not floor or not reference:
        return (0.0, 0.0), 0
    best: tuple[int, float, Vec] | None = None
    for f in floor:
        for r in reference:
            t = (r[0] - f[0], r[1] - f[1])
            pairs = _matches(floor, reference, t, tol)
            err = sum(d for _, _, d in pairs)
            key = (len(pairs), -err)
            if best is None or key > (best[0], -best[1]):
                best = (len(pairs), err, t)
    assert best is not None
    t = best[2]
    pairs = _matches(floor, reference, t, tol)
    if pairs:
        t = (
            sum(reference[j][0] - floor[i][0] for i, j, _ in pairs) / len(pairs),
            sum(reference[j][1] - floor[i][1] for i, j, _ in pairs) / len(pairs),
        )
    return (round(t[0], 1), round(t[1], 1)), len(pairs)


def _matches(floor: Sequence[Vec], reference: Sequence[Vec], t: Vec, tol: float) -> list[tuple[int, int, float]]:
    out = []
    used: set[int] = set()
    for i, f in enumerate(floor):
        p = (f[0] + t[0], f[1] + t[1])
        j, d = min(
            ((j, math.dist(p, r)) for j, r in enumerate(reference) if j not in used),
            key=lambda x: x[1],
            default=(-1, math.inf),
        )
        if d <= tol:
            used.add(j)
            out.append((i, j, d))
    return out
