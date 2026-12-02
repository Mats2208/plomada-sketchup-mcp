"""0.7: fixes the wall junctions an architect's drawing leaves ambiguous, so a plan inferred from a real drawing
builds without hand edits. The extension refuses two walls that overlap without a junction it can resolve
("walls W5 and W15 overlap by 15.1 mm2 near (x, y) ... end one wall on the axis of the other"); repair_overlap
does exactly that: the wall end nearest the overlap is moved onto the other wall's axis (a T junction), or,
when neither wall ends there, the shorter wall is cut back to stop at the other's face. build_plan(repair=true)
retries with each fix and reports every one."""

from __future__ import annotations

import copy
import itertools
import math
import re
from typing import Any

OVERLAP = re.compile(
    r"walls (?P<a>\S+) and (?P<b>\S+) overlap by (?P<area>[\d.]+) mm2 near \((?P<x>-?[\d.]+), (?P<y>-?[\d.]+)\)"
)
SHORT = re.compile(r"wall (?P<a>\S+) is too short for its joints")
BLOCKED = re.compile(r"opening (?P<o>\S+) on wall (?P<w>\S+) is blocked by wall (?P<b>[^\s,]+)")
JOINT = re.compile(
    r"opening (?P<o>\S+) on wall (?P<w>\S+) crosses into a corner joint \((?P<lo>[\d.]+)-(?P<hi>[\d.]+) mm along wall "
    r"\S+ segment (?P<seg>\d+), whose straight run is (?P<runs>[\d.\- and]+)\)"
)
MAX_REPAIRS = 40


def _pt(v: Any) -> tuple[float, float]:
    return (float(v[0]), float(v[1]))


def _project(
    p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]
) -> tuple[tuple[float, float], float, float]:
    """Nearest point to p on segment ab, its distance and the parameter t (0..1)."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    ll = dx * dx + dy * dy
    t = 0.0 if ll == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / ll))
    q = (a[0] + t * dx, a[1] + t * dy)
    return q, math.dist(p, q), t


def _segments(w: dict[str, Any]) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    pts = [_pt(v) for v in w["axis"]]
    if w.get("closed"):
        pts.append(pts[0])
    return list(itertools.pairwise(pts))


def _length(w: dict[str, Any]) -> float:
    return sum(math.dist(a, b) for a, b in _segments(w))


def _line_project(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    """p projected on the infinite line ab."""
    dx, dy = b[0] - a[0], b[1] - a[1]
    ll = dx * dx + dy * dy or 1.0
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / ll
    return (a[0] + t * dx, a[1] + t * dy)


def repair_overlap(plan: dict[str, Any], message: str) -> tuple[dict[str, Any], str] | None:
    """The plan with the junction the refusal names fixed, and a sentence saying how; None when the message is
    not a junction refusal this can fix."""
    m = OVERLAP.search(message)
    if m:
        return _fix_overlap(plan, m.group("a"), m.group("b"), (float(m.group("x")), float(m.group("y"))))
    m = SHORT.search(message)
    if m:
        return _drop(plan, m.group("a"), "too short for its joints")
    m = BLOCKED.search(message)
    if m:
        plan = copy.deepcopy(plan)
        plan["openings"] = [x for x in plan.get("openings", []) if x["id"] != m.group("o")]
        return plan, f"{m.group('o')} dropped: a wall ({m.group('b')}) meets {m.group('w')} inside it"
    m = JOINT.search(message)
    if m:
        return _fit_opening(plan, m)
    return None


def _fit_opening(plan: dict[str, Any], m: re.Match[str]) -> tuple[dict[str, Any], str] | None:
    """An opening that runs into a corner joint slides into the straight run it overlaps most (keeping its
    width); one wider than every run is dropped."""
    plan = copy.deepcopy(plan)
    ops = {o["id"]: o for o in plan.get("openings", [])}
    o = ops.get(m.group("o"))
    if o is None:
        return None
    lo, hi = float(m.group("lo")), float(m.group("hi"))
    runs = [tuple(float(v) for v in r.split("-")) for r in m.group("runs").split(" and ") if "-" in r]
    width = hi - lo
    best = None
    for a, b in runs:
        if b - a < width + 1.0:
            continue
        new_lo = min(max(lo, a + 0.5), b - width - 0.5)
        shift = new_lo - lo
        if best is None or abs(shift) < abs(best):
            best = shift
    if best is None:
        plan["openings"] = [x for x in plan["openings"] if x["id"] != o["id"]]
        return plan, f"{o['id']} dropped: {width:.0f} mm wide, wider than any straight run of {m.group('w')}"
    o["offset"] = round(o["offset"] + best, 1)
    return plan, f"{o['id']} slid {best:+.0f} mm along {m.group('w')} out of a corner joint"


def _fix_overlap(plan: dict[str, Any], ida: str, idb: str, p: tuple[float, float]) -> tuple[dict[str, Any], str] | None:
    plan = copy.deepcopy(plan)
    walls = {w["id"]: w for w in plan["walls"]}
    if ida not in walls or idb not in walls:
        return None
    best = None
    for mover, host in ((walls[ida], walls[idb]), (walls[idb], walls[ida])):
        if mover.get("closed"):
            continue
        for end in (0, -1):
            e = _pt(mover["axis"][end])
            d = math.dist(e, p)
            reach = max(mover["thickness"], host["thickness"]) * 2.0 + 200.0
            if d > reach:
                continue
            q, dist, _ = min((_project(e, a, b) for a, b in _segments(host)), key=lambda r: r[1])
            if best is None or d < best[0]:
                best = (d, mover, end, q, host, dist)
    if best is not None:
        _, mover, end, q, host, dist = best
        # keep the end on its own line: slide it along the wall's last segment onto the host axis
        nxt = _pt(mover["axis"][1 if end == 0 else -2])
        e = _pt(mover["axis"][end])
        hseg = min(_segments(host), key=lambda s: _project(e, *s)[1])
        hit = _intersect(e, nxt, hseg[0], hseg[1])
        reach = max(mover["thickness"], host["thickness"]) * 2.0 + 200.0
        if hit is None or math.dist(hit, e) > reach:  # nearly parallel: the crossing is far away
            hit = q
        old = mover["axis"][end]
        new = [round(hit[0], 1), round(hit[1], 1)] + ([old[2]] if len(old) > 2 else [])
        if math.dist(_pt(new), nxt) < max(mover["thickness"], 200.0):
            return _drop(plan, mover["id"], f"ends inside {host['id']}")
        mover["axis"][end] = new
        _shift_openings(plan, mover, end, e, _pt(new))
        return plan, (
            f"{mover['id']}: its end at ({e[0]:.0f}, {e[1]:.0f}) moved {math.dist(e, _pt(new)):.0f} mm onto "
            f"the axis of {host['id']} (a T junction)"
        )
    a, b = walls[ida], walls[idb]
    shorter = a if _length(a) <= _length(b) else b
    return _drop(plan, shorter["id"], f"crosses {(b if shorter is a else a)['id']} with no end near the crossing")


def _intersect(p1, p2, p3, p4) -> tuple[float, float] | None:
    """Where the line p1p2 crosses the line p3p4 (None when parallel)."""
    d = (p2[0] - p1[0]) * (p4[1] - p3[1]) - (p2[1] - p1[1]) * (p4[0] - p3[0])
    if abs(d) < 1e-9:
        return None
    t = ((p3[0] - p1[0]) * (p4[1] - p3[1]) - (p3[1] - p1[1]) * (p4[0] - p3[0])) / d
    return (p1[0] + t * (p2[0] - p1[0]), p1[1] + t * (p2[1] - p1[1]))


def _shift_openings(
    plan: dict[str, Any], wall: dict[str, Any], end: int, old: tuple[float, float], new: tuple[float, float]
) -> None:
    """Offsets run from the axis's first point: moving that point shifts every opening on the wall."""
    if end != 0:
        return
    nxt = _pt(wall["axis"][1])
    delta = math.dist(old, nxt) - math.dist(new, nxt)
    for o in plan.get("openings", []):
        if o["wall"] == wall["id"]:
            o["offset"] = max(0.0, round(o["offset"] - delta, 1))


def _drop(plan: dict[str, Any], wid: str, why: str) -> tuple[dict[str, Any], str] | None:
    plan = copy.deepcopy(plan)
    if len(plan["walls"]) <= 1:
        return None
    plan["walls"] = [w for w in plan["walls"] if w["id"] != wid]
    gone = [o["id"] for o in plan.get("openings", []) if o["wall"] == wid]
    plan["openings"] = [o for o in plan.get("openings", []) if o["wall"] != wid]
    return plan, f"{wid} dropped: {why}" + (f" (with its openings {', '.join(gone)})" if gone else "")
