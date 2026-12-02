"""0.7: an architect's sheet with several plans (region), columns, glazing, furniture blocks and built-in
furniture drawn as linework (extras), the junction repairs build_plan(repair=true) applies, the Object record
and the underlay segments."""

from __future__ import annotations

import itertools
import math
from pathlib import Path

import ezdxf
import pytest

from plomada_bridge.extras import _category, check_region, in_region, underlay_segments
from plomada_bridge.infer import InferOptions, LayerRoles, infer_plan
from plomada_bridge.models import Object, parse_plan
from plomada_bridge.repair import repair_overlap

ROLES = LayerRoles(
    walls=["02. MUROS"],
    doors=["07. PUERTAS"],
    windows=["06. VENTANAS"],
    rooms=["13. TEXTOS"],
    columns=["03. COLUMNAS"],
    furniture=["09. MOBILIARIO FIJO", "10. MOBILIARIO"],
    ignore=["14. EJES"],
)


def _room(msp, x0: float, w: float = 8.0, d: float = 6.0, t: float = 0.2) -> None:
    """A closed room of 0.2 m walls drawn as two rectangles (metres), its lower-left inner corner at (x0, 0)."""
    for off in (0.0, t):
        a, b = x0 - off, -off
        c, e = x0 + w + off, d + off
        msp.add_lwpolyline([(a, b), (c, b), (c, e), (a, e)], close=True, dxfattribs={"layer": "02. MUROS"})


def _sheet(tmp_path: Path) -> Path:
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 6  # metres, as Belen's drawing
    for name in ("02. MUROS", "03. COLUMNAS", "06. VENTANAS", "09. MOBILIARIO FIJO", "10. MOBILIARIO", "13. TEXTOS"):
        doc.layers.add(name)
    col = doc.blocks.new("COLUMNA 60X90")
    col.add_lwpolyline([(-0.3, -0.45), (0.3, -0.45), (0.3, 0.45), (-0.3, 0.45)], close=True)
    chair = doc.blocks.new("SILLA DE ESCRITORIO")
    chair.add_lwpolyline([(-0.25, -0.25), (0.25, -0.25), (0.25, 0.25), (-0.25, 0.25)], close=True)
    chair.add_line((-0.25, 0.3), (0.25, 0.3))  # the back: front is -y in the block
    msp = doc.modelspace()
    _room(msp, 0.0)
    _room(msp, 100.0)  # a second plan 100 m to the right: outside the region
    msp.add_blockref("COLUMNA 60X90", (12.0, 3.0), dxfattribs={"layer": "03. COLUMNAS"})
    msp.add_blockref("COLUMNA 60X90", (16.0, 3.0), dxfattribs={"layer": "03. COLUMNAS"})
    for y in (-1.0, -1.05, -1.1):  # a glazed facade drawn as three lines, outside the walls
        msp.add_line((10.0, y), (18.0, y), dxfattribs={"layer": "06. VENTANAS"})
    msp.add_blockref("SILLA DE ESCRITORIO", (3.0, 2.0), dxfattribs={"layer": "10. MOBILIARIO", "rotation": 90})
    # a counter 0.6 x 3 m drawn as two polylines that miss each other by 5 mm (a hairline gap)
    msp.add_lwpolyline([(1.0, 4.5), (4.0, 4.5), (4.0, 5.1), (2.5, 5.1)], dxfattribs={"layer": "09. MOBILIARIO FIJO"})
    msp.add_lwpolyline([(2.495, 5.1), (1.0, 5.1), (1.0, 4.505)], dxfattribs={"layer": "09. MOBILIARIO FIJO"})
    msp.add_mtext("ESTUDIO", dxfattribs={"layer": "13. TEXTOS", "char_height": 0.3, "insert": (4.0, 1.0)})
    path = tmp_path / "lamina.dxf"
    doc.saveas(path)
    return path


@pytest.fixture
def sheet(tmp_path: Path) -> Path:
    return _sheet(tmp_path)


def _infer(path: Path, **kw):
    return infer_plan(path, InferOptions(units="m", layers=ROLES, extras=True, **kw))


def test_region_reads_one_plan_of_a_sheet(sheet: Path) -> None:
    whole = _infer(sheet)
    one = _infer(sheet, region=(-5.0, -5.0, 50.0, 20.0))
    xs = [v[0] for w in one.plan.walls for v in w.axis]
    assert max(xs) < 50_000, "walls of the second plan leaked into the region"
    assert len(whole.plan.walls) > len(one.plan.walls)
    assert one.report["region"]["entities"] < sum(1 for _ in ezdxf.readfile(sheet).modelspace())


def test_extras_columns_glazing_objects_and_fixed(sheet: Path) -> None:
    res = _infer(sheet, region=(-5.0, -5.0, 50.0, 20.0))
    plan = res.plan
    assert len(plan.columns) == 2
    c = plan.columns[0].outline
    xs, ys = [p[0] for p in c], [p[1] for p in c]
    assert max(xs) - min(xs) == pytest.approx(600, abs=2) and max(ys) - min(ys) == pytest.approx(900, abs=2)
    assert len(plan.curtain_walls) == 1, "three parallel glass lines are one curtain wall"
    cw = plan.curtain_walls[0].path
    assert math.dist(cw[0][:2], cw[1][:2]) == pytest.approx(8000, abs=5)
    chairs = [o for o in plan.objects if o.name == "SILLA DE ESCRITORIO"]
    assert len(chairs) == 1
    ch = chairs[0]
    assert ch.at == pytest.approx((3000, 2000)) and ch.rotation == pytest.approx(90)
    assert ch.box == pytest.approx((-250, -250, 250, 300)) and ch.category == "chair"
    counters = [o for o in plan.objects if o.name.startswith("MOBILIARIO_FIJO")]
    assert len(counters) == 1, "the hairline gap closes and the counter is one piece"
    assert counters[0].category == "bench" and counters[0].height == 450
    assert plan.slabs and plan.slabs[0].id == "LOSA"


def test_extras_off_is_the_06_plan(sheet: Path) -> None:
    res = infer_plan(sheet, InferOptions(units="m", layers=ROLES, region=(-5.0, -5.0, 50.0, 20.0)))
    assert not res.plan.columns and not res.plan.objects and not res.plan.curtain_walls


def test_region_checks() -> None:
    assert check_region(None) is None
    with pytest.raises(ValueError):
        check_region((10, 0, 0, 5))


def test_underlay_segments_skip_layers(sheet: Path) -> None:
    doc = ezdxf.readfile(sheet)
    ents = [e for e in doc.modelspace() if in_region(e, (-5.0, -5.0, 50.0, 20.0))]
    segs, per = underlay_segments(ents, 1000.0)
    no_glass, _ = underlay_segments(ents, 1000.0, skip=["06.*"])
    assert len(segs) - len(no_glass) == per["06. VENTANAS"] == 3
    assert all(abs(s[0]) < 50_000 for s in segs)


@pytest.mark.parametrize(
    ("name", "cat"),
    [("BUTACA", "armchair"), ("Pottery turntable pl", "equipment"), ("CORTINA", "partition"), ("UR-UR", "toilet")],
)
def test_categories_do_not_match_inside_words(name: str, cat: str) -> None:
    assert _category(name, "10. MOBILIARIO")[0] == cat


def test_object_record() -> None:
    ring = [[0, 0], [500, 0], [500, 500], [0, 500]]
    o = Object(id="O1", name="BUTACA", outline=ring, at=(250, 250), box=(-250, -250, 250, 250))
    assert o.wire()["kind"] == "object"
    with pytest.raises(ValueError):
        Object(id="O2", name="X", outline=ring, box=(0, 0, 10, 10))  # box without at
    plan = parse_plan({"walls": [{"id": "W1", "axis": [[0, 0], [4000, 0]], "thickness": 150}], "objects": [o.wire()]})
    assert plan.to_wire()["objects"][0]["name"] == "BUTACA"


def _wall(wid: str, axis: list[list[float]], t: float = 150.0) -> dict:
    return {"id": wid, "axis": axis, "thickness": t}


def test_repair_moves_an_end_onto_the_other_axis() -> None:
    plan = {"walls": [_wall("W1", [[0, 0], [5000, 0]]), _wall("W2", [[2000, -135], [2000, 3000]])], "openings": []}
    msg = "walls W1 and W2 overlap by 15.1 mm2 near (2000.0, -60.0) without a junction Plomada can resolve"
    fixed, how = repair_overlap(plan, msg)
    w2 = next(w for w in fixed["walls"] if w["id"] == "W2")
    assert w2["axis"][0] == [2000.0, 0.0] and "T junction" in how
    assert plan["walls"][1]["axis"][0] == [2000, -135], "the input plan is not modified"


def test_repair_never_flies_off_on_near_parallel_walls() -> None:
    plan = {"walls": [_wall("W1", [[0, 0], [5000, 0]]), _wall("W2", [[1000, -50], [4000, 10]])], "openings": []}
    msg = "walls W1 and W2 overlap by 900.0 mm2 near (1000.0, -20.0) without a junction"
    fixed, _ = repair_overlap(plan, msg)
    for w in fixed["walls"]:
        for v in w["axis"]:
            assert abs(v[0]) < 10_000 and abs(v[1]) < 10_000


def test_repair_slides_or_drops_openings() -> None:
    plan = {
        "walls": [_wall("W18", [[0, 0], [6500, 0]])],
        "openings": [{"id": "D4", "wall": "W18", "opening_kind": "door", "offset": 1150.5, "width": 900}],
    }
    msg = (
        "opening D4 on wall W18 crosses into a corner joint (1150.5-2050.5 mm along wall W18 segment 0, "
        "whose straight run is 0-2000 and 2300-4900 and 5050-6500); move it along the wall"
    )
    fixed, how = repair_overlap(plan, msg)
    assert fixed["openings"][0]["offset"] == pytest.approx(1099.0, abs=1.0) and "slid" in how
    msg2 = "opening D4 on wall W18 is blocked by wall W13, which meets it at 1000-1150 mm along wall W18"
    fixed2, how2 = repair_overlap(plan, msg2)
    assert fixed2["openings"] == [] and "(W13)" in how2
    assert repair_overlap(plan, "something else entirely") is None


# --- 0.7 context rules: doors, vegetation, furniture by what surrounds it ------------------------


def _sheet_context(tmp_path: Path) -> Path:
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 6
    for name in ("02. MUROS", "07. PUERTAS", "09. MOBILIARIO FIJO", "10. MOBILIARIO", "11. VEGETACION"):
        doc.layers.add(name)
    door = doc.blocks.new("PUERTA SHAFT")  # leaf drawn open along +y, threshold along +x: closed along x
    door.add_line((0, -0.2), (0, 0.3))
    door.add_line((0.02, -0.2), (0.02, 0.3))
    door.add_line((0.02, 0.3), (0, 0.3))
    door.add_arc((-0.025, -0.225), 0.526, 3, 85)
    door.add_line((0, -0.2), (0.5, -0.2))
    chair = doc.blocks.new("SILLA")
    chair.add_lwpolyline([(-0.22, -0.22), (0.22, -0.22), (0.22, 0.22), (-0.22, 0.22)], close=True)
    tree = doc.blocks.new("COPA_X")  # an unnamed canopy: many short wiggly segments, 5 m across
    pts = [
        (2.5 * math.cos(t / 300 * math.tau) * (1 + 0.05 * math.sin(7 * t)), 2.5 * math.sin(t / 300 * math.tau))
        for t in range(600)
    ]
    for a, b in itertools.pairwise(pts):
        tree.add_line(a, b)
    msp = doc.modelspace()
    _room(msp, 0.0, w=12.0, d=8.0)
    msp.add_blockref("PUERTA SHAFT", (6.0, 4.0), dxfattribs={"layer": "07. PUERTAS"})
    # a 2 x 0.9 table with two chairs, a lone 2 x 1.4 bed, a round 0.4 stool, a counter against the north wall
    msp.add_lwpolyline([(1, 1), (3, 1), (3, 1.9), (1, 1.9)], close=True, dxfattribs={"layer": "10. MOBILIARIO"})
    msp.add_blockref("SILLA", (1.5, 0.6), dxfattribs={"layer": "10. MOBILIARIO"})
    msp.add_blockref("SILLA", (2.5, 2.3), dxfattribs={"layer": "10. MOBILIARIO"})
    msp.add_lwpolyline([(8, 1), (10, 1), (10, 2.4), (8, 2.4)], close=True, dxfattribs={"layer": "10. MOBILIARIO"})
    msp.add_circle((5, 2), 0.2, dxfattribs={"layer": "09. MOBILIARIO FIJO"})
    msp.add_lwpolyline([(4, 8), (4, 7.4), (7, 7.4), (7, 8)], dxfattribs={"layer": "09. MOBILIARIO FIJO"})
    msp.add_blockref("COPA_X", (20.0, 4.0), dxfattribs={"layer": "05. PROYECCIONES 2"})
    path = tmp_path / "contexto.dxf"
    doc.saveas(path)
    return path


def test_context_rules(tmp_path: Path) -> None:
    roles = LayerRoles(
        walls=["02. MUROS"],
        doors=["07. PUERTAS"],
        furniture=["09. MOBILIARIO FIJO", "10. MOBILIARIO", "05. PROYECCIONES 2"],
    )
    res = infer_plan(_sheet_context(tmp_path), InferOptions(units="m", layers=roles, extras=True))
    by = {}
    for o in res.plan.objects:
        by.setdefault(o.name, []).append(o)
    leaf = by["PUERTA_HOJA"][0].outline
    assert abs(leaf[1][1] - leaf[0][1]) < 50 and abs(leaf[1][0] - leaf[0][0]) > 400, "closed leaf runs along x"
    assert by["MOBILIARIO_MESA"][0].height == 750  # a piece with two chairs is a table
    assert by["MOBILIARIO_CAMA"][0].height == 500  # a lone 2 x 1.4 rectangle is a bed
    assert by["MOBILIARIO_BANQUETA"][0].height == 450  # a small round piece is a stool
    assert by["MOBILIARIO_FIJO_MESADA"][0].height == 900, "a counter drawn against a wall closes on its face"
    canopy = by["COPA_X"][0]
    assert canopy.model == "VEG_ARBOL_MEDIANO" and canopy.category == "tree"


def test_align_offset_finds_the_column_grid() -> None:
    from plomada_bridge.stack import align_offset

    grid = [(x * 8500.0, y * 6500.0) for x in range(4) for y in range(3)]
    floor = [(x + 123_456.0, y - 2_400.0) for x, y in grid[2:]]  # the same grid drawn elsewhere, two columns fewer
    (dx, dy), n = align_offset(floor, grid)
    assert (dx, dy) == (-123_456.0, 2_400.0) and n == 10
    assert align_offset([], grid) == ((0.0, 0.0), 0)


def test_mirrored_insert_is_recorded(tmp_path: Path) -> None:
    path = _sheet(tmp_path)
    doc = ezdxf.readfile(path)
    doc.modelspace().add_blockref(
        "SILLA DE ESCRITORIO", (5.0, 3.0), dxfattribs={"layer": "10. MOBILIARIO", "xscale": -1.0}
    )
    doc.saveas(path)
    res = _infer(path, region=(-5.0, -5.0, 50.0, 20.0))
    chairs = sorted((o for o in res.plan.objects if o.name == "SILLA DE ESCRITORIO"), key=lambda o: o.at[0])
    assert [c.mirror for c in chairs] == [None, "x"]
