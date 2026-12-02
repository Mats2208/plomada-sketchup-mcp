"""What an architect's drawing holds besides walls (0.7): columns, glazing, the floor slab, every
furniture block placed where it is drawn, and the drawing itself as a flat reference (the underlay).

plan_from_dxf(extras=true) adds these to the inferred plan:

- columns: INSERTs, closed polylines, circles and hatches on column layers (or blocks named COLUMNA,
  COLUMN, PILAR...) become Column records with their exact outline;
- curtain_walls: glazing linework (window layers) that does not sit in a wall becomes straight curtain
  walls, parallel glass lines (a frame drawn as 2 or 3 lines) read as one;
- objects: every furniture, sanitary or equipment block becomes an Object record carrying its block name,
  insert point, rotation, local footprint box and outline, with a height and base guessed from its name
  (BUTACA, SILLA, MESA, ROPERO, WC...) or its layer. The extension places the library model mapped to the
  block name, scaled into the footprint, or extrudes the outline;
- slabs: one floor slab around everything built.

underlay_segments() flattens the drawing (blocks exploded, hatches as their boundaries) for add_underlay.

Everything here works in drawing units until the caller scales by k (to mm).
"""

from __future__ import annotations

import fnmatch
import itertools
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from ezdxf import bbox as ezbbox
from ezdxf import path as ezpath
from shapely.geometry import LineString, MultiPolygon, Point, Polygon
from shapely.ops import polygonize, unary_union

Vec = tuple[float, float]
Region = tuple[float, float, float, float]

FLATTEN = 0.002  # max sagitta when flattening, in drawing-unit fractions of a metre-ish drawing (scaled by k)
GLASS_MIN_MM = 300.0  # glazing pieces shorter than this are frame ticks, not glass
GLASS_BAND_MM = 160.0  # parallel glass lines this close are one curtain wall
GLASS_JOIN_MM = 250.0  # collinear glass pieces this close along their line join
GLASS_ANGLE = math.radians(1.0)
SLAB_CLOSE_MM = 1500.0  # gaps this wide between built things close into one slab
OBJECT_MIN_MM = 120.0  # blocks smaller than this on both sides are symbols, not objects
OUTLINE_MAX_VERTS = 48
VEG_TREE_MM = 3000.0  # a canopy this wide or wider is a tree
VEG_BIG_TREE_MM = 5500.0
VEG_TRUNK_CANOPY_MM = 4000.0  # canopy given to a lone trunk block
TRUNK = re.compile(r"TRONCO|TRUNK", re.IGNORECASE)
PALM = re.compile(r"PALM", re.IGNORECASE)
SEATS = ("chair", "armchair", "sofa", "stool", "bench")
SEAT_REACH_MM = 700.0  # a seat this close to a piece's edge sits at it
INNER_EDGE_MM = 250.0  # a nested outline this close everywhere to its container is the same piece's inner edge
PLANTER_MM = 800.0  # a drawn planter holding a plant
DOOR_TAKEN_MM = 700.0  # a door block this close to a wall opening is that opening's door
LOOSE_LAYER = re.compile(r"MOBIL|MUEBLE|FURN|EQUIP", re.IGNORECASE)
FIXED_LAYER = re.compile(r"FIJO|FIXED|BUILT|EMPOTR|MESADA|COUNTER", re.IGNORECASE)
FIXED_BENCH_WIDTH = 650.0  # mm: narrower built-in pieces are benches
FIXED_MAX_WIDTH = 2000.0  # mm: wider closed faces are zones or rugs, not furniture
FIXED_GAP_MM = 15.0  # half the widest hairline gap closed between pieces of built-in furniture

COLUMN_TOKENS = ("COLUMN", "COLUMNA", "PILAR", "PILLAR", "PILOTE", "STRUCT", "ESTRUCT")
FURNITURE_TOKENS = ("MOBIL", "MUEBLE", "FURN", "EQUIP", "SANIT", "SANR", "ARTEF", "VEGET", "PLANT", "PAISAJ")
SKIP_BLOCK = re.compile(
    r"MONO|PERSON|PEOPLE|HUMAN|PEPL|FIGUR|FLECHA|ARROW|NORTE|NORTH|EJE|GRID|CORTE|SECTION|CIRCULO|"
    r"CTPLN|TITLE|ROTULO|COTA|DIM|LUCES|LIGHT|LAMP|PUERTA|DOOR|VENTANA|WINDOW|ASCENSOR|ELEVATOR|LIFT|"
    r"ESCALERA|STAIR|ESC\b|^\*",
    re.IGNORECASE,
)

# (pattern, category, height mm, base mm): the first match names the object's class. A library map entry
# under designcenter.<block name> wins over all of this in the extension.
CATEGORIES: tuple[tuple[re.Pattern[str], str, float, float], ...] = tuple(
    (re.compile(p, re.IGNORECASE), cat, h, z)
    for p, cat, h, z in (
        (r"POTTERY|TORNO|KILN|HORNO", "equipment", 800.0, 0.0),
        (r"CORTINA|CURTAIN|MAMPARA|PARTITION|BIOMBO", "partition", 2400.0, 0.0),
        (r"BUTACA|ARMCHAIR|SILLON|SILLÓN|LOVESAC|PUFF|POUF|BEANBAG", "armchair", 850.0, 0.0),
        (r"SILLA|CHAIR|SEAT|TABURETE|STOOL|BANCO\b|BENCH", "chair", 850.0, 0.0),
        (r"SOFA|SOFÁ|COUCH", "sofa", 800.0, 0.0),
        (r"CAMA|BED\b|LITERA", "bed", 500.0, 0.0),
        (r"ESCRITORIO|DESK|MESA|TABLE|COUNTER|BARRA", "table", 750.0, 0.0),
        (
            r"ROPERO|ARMARIO|WARDROBE|CLOSET|PLACARD|ESTANTE|SHELF|LIBRER|BOOKCASE|LADDER|RACK|LOCKER",
            "storage",
            2000.0,
            0.0,
        ),
        (r"FRIGOBAR|FRIDGE|HELADERA|REFRIG|NEVERA", "fridge", 850.0, 0.0),
        (r"MICROONDAS|MICROWAVE", "appliance", 300.0, 900.0),
        (r"COCINA|STOVE|COOKTOP|ANAFE|MESADA|TARJA|SINK|FREGADERO|PILETA", "kitchen", 900.0, 0.0),
        (r"INODORO|\bWC\b|TOILET|BIDET|BIDÉ|URINAL|URINARIO|^UR-", "toilet", 420.0, 0.0),
        (r"LAVAMANOS|LAVATORIO|BACHA|BASIN|LAVABO", "basin", 850.0, 0.0),
        (r"DUCHA|SHOWER|BAÑERA|BANERA|BATHTUB|TINA|^A\$C7D711B8D$", "shower", 60.0, 0.0),
        (r"PIANO", "piano", 1000.0, 0.0),
        (r"GUITAR|BATERIA|DRUM|INSTRUM|^CA_MUS|MUSIC", "instrument", 1000.0, 0.0),
        (r"MICROF|MIC\b|ATRIL|STAND", "stand", 1500.0, 0.0),
        (r"EASEL|CABALLETE", "easel", 1700.0, 0.0),
        (r"POTTERY|TORNO|WHEEL|KILN|HORNO", "equipment", 800.0, 0.0),
        (r"CAMERA|CAMARA|PHOTO|FOTOG|STUDIO", "equipment", 1600.0, 0.0),
        (r"CUADRO|PAINTING|FRAME|PICTURE", "art", 900.0, 1200.0),
        (r"CORTINA|CURTAIN|MAMPARA|PARTITION|BIOMBO", "partition", 2400.0, 0.0),
        (r"ARBOL|ÁRBOL|TREE|PALM|PINO|PINE", "tree", 5000.0, 0.0),
        (r"PLANTA|PLANT|MACETA|POT\b|ARBUSTO|SHRUB|BUSH|FLOR", "plant", 1200.0, 0.0),
        (r"TRONCO|TRUNK", "tree", 5000.0, 0.0),
    )
)
LAYER_DEFAULTS: tuple[tuple[re.Pattern[str], str, float, float], ...] = (
    (re.compile(r"FIJO|FIXED|BUILT|EMPOTR|SANIT|SANR|ARTEF", re.IGNORECASE), "fixed", 900.0, 0.0),
    (re.compile(r"VEGET|PLANT|PAISAJ|LANDSC|ARBOL|TREE", re.IGNORECASE), "plant", 1200.0, 0.0),
)
GENERIC = ("furniture", 750.0, 0.0)


@dataclass
class ExtrasOptions:
    columns: list[str] | None = None  # layer patterns; None finds them by name
    furniture: list[str] | None = None
    windows: list[str] | None = None
    walls: list[str] | None = None
    ignore: list[str] | None = None
    doors: list[str] | None = None
    door_points: list[tuple[float, float]] = field(default_factory=list)  # mm, doors already set in walls


@dataclass
class Extras:
    columns: list[dict[str, Any]] = field(default_factory=list)
    curtain_walls: list[dict[str, Any]] = field(default_factory=list)
    objects: list[dict[str, Any]] = field(default_factory=list)
    slabs: list[dict[str, Any]] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)


# --- region -------------------------------------------------------------------------------


def entity_centre(e: Any) -> Vec | None:
    """The centre of an entity's extents in drawing units, or None when it has none."""
    try:
        b = ezbbox.extents([e], fast=True)
    except Exception:  # an entity ezdxf cannot measure stays out of every region
        return None
    if not b.has_data:
        return None
    return ((b.extmin.x + b.extmax.x) / 2.0, (b.extmin.y + b.extmax.y) / 2.0)


def in_region(e: Any, region: Region | None) -> bool:
    """Whether a top-level entity belongs to the region: its extents' centre lies inside."""
    if region is None:
        return True
    c = entity_centre(e)
    if c is None:
        return False
    x0, y0, x1, y1 = region
    return x0 <= c[0] <= x1 and y0 <= c[1] <= y1


def check_region(region: Any) -> Region | None:
    if region is None:
        return None
    x0, y0, x1, y1 = (float(v) for v in region)
    if not (x1 > x0 and y1 > y0):
        raise ValueError(f"region [{x0:g}, {y0:g}, {x1:g}, {y1:g}] must be [xmin, ymin, xmax, ymax] with max > min")
    return (x0, y0, x1, y1)


# --- layer matching -------------------------------------------------------------------------


def _match(layer: str, patterns: list[str] | None) -> bool:
    return bool(patterns) and any(fnmatch.fnmatchcase(layer.upper(), p.upper()) for p in patterns or [])


def _has_token(name: str, tokens: tuple[str, ...]) -> bool:
    up = name.upper()
    return any(t in up for t in tokens)


# --- flattening -----------------------------------------------------------------------------


def segments(e: Any, depth: int = 0, parent_layer: str | None = None) -> list[tuple[Vec, Vec, str]]:
    """Every straight piece of an entity, blocks exploded, curves flattened: (a, b, layer) in drawing units."""
    kind = e.dxftype()
    layer = e.dxf.get("layer", "0")
    if parent_layer is not None and layer == "0":
        layer = parent_layer
    out: list[tuple[Vec, Vec, str]] = []
    if kind == "INSERT":
        if depth > 8:
            return out
        try:
            children = list(e.virtual_entities())
        except Exception:
            return out
        for ch in children:
            out.extend(segments(ch, depth + 1, layer))
        return out
    if kind == "LINE":
        a, b = e.dxf.start, e.dxf.end
        out.append(((float(a.x), float(a.y)), (float(b.x), float(b.y)), layer))
        return out
    if kind in ("TEXT", "MTEXT", "ATTRIB", "ATTDEF", "DIMENSION", "POINT", "IMAGE", "VIEWPORT", "WIPEOUT"):
        return out
    try:
        paths = list(ezpath.from_hatch(e)) if kind == "HATCH" else [ezpath.make_path(e)]
    except Exception:
        return out
    for p in paths:
        try:
            pts = [(float(q.x), float(q.y)) for q in p.flattening(_sagitta(p))]
        except Exception:
            continue
        for a, b in itertools.pairwise(pts):
            if a != b:
                out.append((a, b, layer))
    return out


def _sagitta(p: Any) -> float:
    try:
        b = ezbbox.BoundingBox(p.control_vertices())
        size = max(b.size.x, b.size.y) if b.has_data else 1.0
    except Exception:
        size = 1.0
    return max(size / 400.0, 1e-6)


# --- extras ---------------------------------------------------------------------------------


class _Extractor:
    def __init__(self, entities: list[Any], k: float, opts: ExtrasOptions, walls: list[dict[str, Any]]) -> None:
        self.organic: set[str] = set()  # object ids drawn as vegetation (many short wiggly segments)
        self.entities = entities
        self.k = k
        self.o = opts
        self.walls = walls
        self.out = Extras()
        self.out.report = {
            "columns": 0,
            "curtain_walls": 0,
            "objects": 0,
            "slab": False,
            "object_categories": {},
            "skipped_blocks": {},
            "assumptions": [],
            "issues": [],
        }

    def mm(self, p: Vec) -> Vec:
        return (p[0] * self.k, p[1] * self.k)

    # roles

    def is_column_layer(self, layer: str) -> bool:
        if self.o.columns is not None:
            return _match(layer, self.o.columns)
        return _has_token(layer, COLUMN_TOKENS)

    def is_furniture_layer(self, layer: str) -> bool:
        if self.o.furniture is not None:
            return _match(layer, self.o.furniture)
        return _has_token(layer, FURNITURE_TOKENS)

    def is_window_layer(self, layer: str) -> bool:
        if self.o.windows is not None:
            return _match(layer, self.o.windows)
        return _has_token(layer, ("VENTANA", "WINDOW", "GLAZ", "VIDRIO", "CRISTAL", "GLASS"))

    def ignored(self, layer: str) -> bool:
        return _match(layer, self.o.ignore)

    def run(self) -> Extras:
        column_ents, glass, objects, fixed, loose, doors = [], [], [], [], [], []
        for e in self.entities:
            layer = e.dxf.get("layer", "0")
            if self.ignored(layer):
                continue
            kind = e.dxftype()
            name = e.dxf.name if kind == "INSERT" else ""
            if kind == "INSERT" and (_match(layer, self.o.doors) or _has_token(name, ("PUERTA", "DOOR"))):
                doors.append(e)
            elif self.is_column_layer(layer) or (kind == "INSERT" and _has_token(name, COLUMN_TOKENS)):
                column_ents.append(e)
            elif self.is_window_layer(layer):
                glass.extend(segments(e))
            elif kind == "INSERT" and (self.is_furniture_layer(layer) or _category(name, layer)[0] != "furniture"):
                objects.append(e)
            elif kind in (
                "LINE",
                "LWPOLYLINE",
                "POLYLINE",
                "ARC",
                "CIRCLE",
                "SPLINE",
                "ELLIPSE",
                "HATCH",
            ) and self.is_furniture_layer(layer):
                if FIXED_LAYER.search(layer):
                    fixed.extend(segments(e))
                elif LOOSE_LAYER.search(layer):  # a projections layer mapped for its blocks draws arrows too
                    loose.extend(segments(e))
        self.columns(column_ents)
        self.glazing(glass)
        self.door_leaves(doors)
        self.objects(objects)
        self.fixed(fixed)
        self.fixed(loose, movable=True)
        self.rugs()
        self.slab()
        self.vegetation()
        self.furnish()
        rep = self.out.report
        rep["columns"], rep["curtain_walls"] = len(self.out.columns), len(self.out.curtain_walls)
        rep["objects"] = len(self.out.objects)
        return self.out

    # columns

    def columns(self, ents: list[Any]) -> None:
        shapes = []
        for e in ents:
            segs = segments(e)
            if not segs:
                continue
            lines = [LineString([self.mm(a), self.mm(b)]) for a, b, _ in segs]
            polys = list(polygonize(unary_union(lines)))
            g = unary_union(polys) if polys else unary_union(lines).convex_hull
            if g.is_empty or g.area < 100.0:  # under 1 cm²: a symbol
                continue
            shapes.append(g.convex_hull if g.geom_type != "Polygon" else Polygon(g.exterior))
        merged = unary_union(shapes) if shapes else Polygon()
        for i, poly in enumerate(_polys(merged), start=1):
            ring = _ring(poly)
            if ring:
                self.out.columns.append({"v": 1, "kind": "column", "id": f"C{i}", "outline": ring})

    # glazing

    def _wall_bands(self) -> Any:
        bands = []
        for w in self.walls:
            axis = [(v[0], v[1]) for v in w["axis"]]
            if w.get("closed"):
                axis.append(axis[0])
            if len(axis) >= 2:
                bands.append(LineString(axis).buffer(w["thickness"] / 2.0 + 30.0, cap_style=2))
        return unary_union(bands) if bands else None

    def glazing(self, segs: list[tuple[Vec, Vec, str]]) -> None:
        bands = self._wall_bands()
        pieces = []
        for a, b, _ in segs:
            pa, pb = self.mm(a), self.mm(b)
            if math.dist(pa, pb) < GLASS_MIN_MM:
                continue
            ls = LineString([pa, pb])
            if bands is not None and bands.contains(ls):
                continue  # a window in a wall: plan_from_dxf already made it an opening
            pieces.append((pa, pb))
        groups: list[dict[str, Any]] = []
        for pa, pb in pieces:
            ang = math.atan2(pb[1] - pa[1], pb[0] - pa[0]) % math.pi
            d = (math.cos(ang), math.sin(ang))
            n = (-d[1], d[0])
            off = pa[0] * n[0] + pa[1] * n[1]
            s0, s1 = sorted((pa[0] * d[0] + pa[1] * d[1], pb[0] * d[0] + pb[1] * d[1]))
            for g in groups:
                if abs(_ang_diff(g["ang"], ang)) > GLASS_ANGLE:
                    continue
                goff = g["pt"][0] * g["n"][0] + g["pt"][1] * g["n"][1]
                gs0, gs1 = g["s"]
                ps0 = pa[0] * g["d"][0] + pa[1] * g["d"][1]
                ps1 = pb[0] * g["d"][0] + pb[1] * g["d"][1]
                ps0, ps1 = sorted((ps0, ps1))
                if (
                    abs(off * (1 if _dot(n, g["n"]) > 0 else -1) - goff) <= GLASS_BAND_MM
                    and ps0 <= gs1 + GLASS_JOIN_MM
                    and ps1 >= gs0 - GLASS_JOIN_MM
                ):
                    g["s"] = (min(gs0, ps0), max(gs1, ps1))
                    g["offs"].append(off * (1 if _dot(n, g["n"]) > 0 else -1))
                    break
            else:
                groups.append({"ang": ang, "d": d, "n": n, "pt": pa, "s": (s0, s1), "offs": [off]})
        # merging can chain: one more pass joins groups that grew into each other
        groups = _merge_groups(groups)
        i = 0
        for g in groups:
            s0, s1 = g["s"]
            if s1 - s0 < 600.0:
                continue
            off = (min(g["offs"]) + max(g["offs"])) / 2.0
            p0 = (g["d"][0] * s0 + g["n"][0] * off, g["d"][1] * s0 + g["n"][1] * off)
            p1 = (g["d"][0] * s1 + g["n"][0] * off, g["d"][1] * s1 + g["n"][1] * off)
            i += 1
            self.out.curtain_walls.append(
                {
                    "v": 1,
                    "kind": "curtain_wall",
                    "id": f"CW{i}",
                    "path": [[_r(p0[0]), _r(p0[1])], [_r(p1[0]), _r(p1[1])]],
                }
            )
        if self.out.curtain_walls:
            self.out.report["assumptions"].append(
                "glazing outside the walls read as full-height curtain walls (sill 0, head at the storey height, "
                "mullions every 1200 mm): set sill, head and mullion_spacing where the drawing means a window band"
            )

    # objects

    def objects(self, ents: list[Any]) -> None:
        cats: Counter[str] = Counter()
        skipped: Counter[str] = Counter()
        n = 0
        for e in ents:
            name = e.dxf.name
            layer = e.dxf.get("layer", "0")
            if SKIP_BLOCK.search(name):
                skipped[name] += 1
                continue
            segs = segments(e)
            if not segs:
                skipped[name] += 1
                continue
            pts = [self.mm(p) for a, b, _ in segs for p in (a, b)]
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            if max(xs) - min(xs) < OBJECT_MIN_MM and max(ys) - min(ys) < OBJECT_MIN_MM:
                skipped[name] += 1
                continue
            outline = _outline([LineString([self.mm(a), self.mm(b)]) for a, b, _ in segs])
            if outline is None:
                skipped[name] += 1
                continue
            cat, height, base = _category(name, layer)
            box = self._local_box(e)
            if _organic(segs, max(max(xs) - min(xs), max(ys) - min(ys)) / self.k):
                self.organic.add(f"O{n + 1}")
            n += 1
            cats[cat] += 1
            ins = e.dxf.insert
            rec: dict[str, Any] = {
                "v": 1,
                "kind": "object",
                "id": f"O{n}",
                "name": name,
                "category": cat,
                "at": [_r(ins.x * self.k), _r(ins.y * self.k)],
                "rotation": _r(float(e.dxf.rotation) % 360.0),
                "outline": outline,
                "height": height,
                "z": base,
                "layer": layer,
            }
            # a block whose insert point lies far from its own drawing (a base point left at the origin of
            # another file) keeps only its outline: the model could not be placed by its insert
            cx = sum(p[0] for p in outline) / len(outline)
            cy = sum(p[1] for p in outline) / len(outline)
            if math.dist(rec["at"], (cx, cy)) > 20_000.0:
                del rec["at"]
                self.out.report["issues"].append(
                    f"object {rec['id']} ({name}): its insert point is "
                    f"{math.dist((ins.x * self.k, ins.y * self.k), (cx, cy)) / 1000:.0f} m "
                    "from its drawing; placed by outline only (no library model)"
                )
            elif box is not None:
                rec["box"] = box
            # a mirrored insert turns the other way: the library model must be turned for its mirrored front
            sx, sy = float(e.dxf.xscale), float(e.dxf.yscale)
            if (sx < 0) != (sy < 0):
                rec["mirror"] = "x" if sx < 0 else "y"
            self.out.objects.append(rec)
        self.out.report["object_categories"] = dict(cats.most_common())
        self.out.report["skipped_blocks"] = dict(skipped.most_common(30))
        if self.out.objects:
            self.out.report["assumptions"].append(
                "furniture blocks: height and base guessed from the block name or layer (category); without a library "
                "model mapped to the block name under designcenter, each is its outline extruded to that height"
            )

    def fixed(self, segs: list[tuple[Vec, Vec, str]], movable: bool = False) -> None:
        """Built-in furniture drawn as plain linework on a fixed-furniture layer (benches, counters, bars,
        islands, stepped seats): every closed face of that linework narrower than FIXED_MAX_WIDTH becomes an
        object; under FIXED_BENCH_WIDTH it is a bench (450 mm), else a counter (900 mm)."""
        if not segs:
            return
        lines = [LineString([self.mm(a), self.mm(b)]) for a, b, _ in segs if a != b]
        # drawings leave hairline gaps where pieces meet: grow the lines by FIXED_GAP_MM, take the regions they
        # enclose and grow those back, so a gap under 2 * FIXED_GAP_MM still closes a face
        ink = unary_union([ln.buffer(FIXED_GAP_MM, cap_style=1, join_style=2) for ln in lines])
        if not movable and self.walls:
            # built-in pieces use a wall's face as their back (a counter drawn with three lines): close the faces
            # against the wall faces too, then keep only what is not the wall itself and is mostly drawn as
            # furniture
            walls = unary_union(
                [
                    LineString(
                        [(v[0], v[1]) for v in w["axis"]] + ([tuple(w["axis"][0][:2])] if w.get("closed") else [])
                    ).buffer(w["thickness"] / 2.0, cap_style=2, join_style=2)
                    for w in self.walls
                    if len(w["axis"]) >= 2
                ]
            )
            closing = unary_union([ink, walls.boundary.buffer(FIXED_GAP_MM)])
            found = [Polygon(h).buffer(FIXED_GAP_MM, join_style=2) for p in _polys(closing) for h in p.interiors]
            faces = []
            for f in found:
                if f.area <= 0.05e6 or f.intersection(walls).area > 0.3 * f.area:
                    continue
                drawn = f.boundary.intersection(ink.buffer(FIXED_GAP_MM)).length / max(f.boundary.length, 1.0)
                if drawn >= 0.4:
                    faces.append(f)
        else:
            faces = [Polygon(h).buffer(FIXED_GAP_MM, join_style=2) for p in _polys(ink) for h in p.interiors]
        faces = [f for f in faces if f.area > 0.05e6]
        # a piece drawn with an inner edge (a top and its nosing) nests a near-copy of itself: keep the outer one.
        # A face holding smaller pieces that cover 30 % of it or more is a rug or a zone around them (a round
        # sofa on a rug): it becomes a 15 mm rug and the pieces stay. Smaller nested pieces (a planter set in a
        # table) go with their container.
        kept_faces: list[Polygon] = []
        nested: dict[int, list[Polygon]] = {}
        for f in sorted(faces, key=lambda p: -p.area):
            host = next((i for i, k in enumerate(kept_faces) if k.intersection(f).area > 0.8 * f.area), None)
            if host is None:
                kept_faces.append(f)
            elif f.exterior.hausdorff_distance(kept_faces[host].exterior) > INNER_EDGE_MM:
                # not an inner edge of its container (an offset copy of its outline): a piece standing on it
                nested.setdefault(host, []).append(f)
        rugs: set[int] = set()
        for i, inner in nested.items():
            if sum(f.area for f in inner) >= 0.3 * kept_faces[i].area:
                rugs.add(id(kept_faces[i]))
                kept_faces.extend(inner)
        faces = kept_faces
        n = sum(1 for o in self.out.objects if o["id"].startswith("F"))
        for f in sorted(faces, key=lambda p: (round(p.bounds[1]), round(p.bounds[0]))):
            rect = f.minimum_rotated_rectangle
            xy = list(rect.exterior.coords)
            sides = sorted((math.dist(xy[0], xy[1]), math.dist(xy[1], xy[2])))
            width = f.area / max(sides[1], 1.0)  # mean width: a curved bench is narrow though its box is not
            if (width > FIXED_MAX_WIDTH and id(f) not in rugs) or f.area > 40e6:
                continue
            ring = _ring(Polygon(f.exterior), tol=8.0, max_verts=OUTLINE_MAX_VERTS * 2)
            if ring is None:
                continue
            n += 1
            if id(f) in rugs:
                self.out.objects.append(
                    {
                        "v": 1,
                        "kind": "object",
                        "id": f"F{n}",
                        "name": "MOBILIARIO_ALFOMBRA",
                        "category": "rug",
                        "outline": ring,
                        "height": 15.0,
                        "z": 0.0,
                        "layer": segs[0][2],
                        "material": "MAT_mobiliario",
                    }
                )
                continue
            if movable:  # loose furniture drawn as linework: a table top on legs-height massing
                if width < 300.0:
                    n -= 1
                    continue
                self.out.objects.append(
                    {
                        "v": 1,
                        "kind": "object",
                        "id": f"F{n}",
                        "name": "MOBILIARIO_MESA",
                        "category": "table",
                        "outline": ring,
                        "height": 750.0,
                        "z": 0.0,
                        "layer": segs[0][2],
                        "material": "MAT_madera",
                    }
                )
                continue
            bench = width < FIXED_BENCH_WIDTH
            self.out.objects.append(
                {
                    "v": 1,
                    "kind": "object",
                    "id": f"F{n}",
                    "name": "MOBILIARIO_FIJO_" + ("BANCO" if bench else "MESADA"),
                    "category": "bench" if bench else "counter",
                    "outline": ring,
                    "height": 450.0 if bench else 900.0,
                    "z": 0.0,
                    "layer": segs[0][2],
                    "material": "MAT_madera" if bench else "MAT_mobiliario",
                }
            )
        if n:
            self.out.report["assumptions"].append(
                f"built-in furniture drawn as linework: closed faces under {FIXED_BENCH_WIDTH:g} mm wide are benches "
                f"(450 mm), up to {FIXED_MAX_WIDTH:g} mm counters (900 mm); wider faces (rugs, zones) are left flat"
            )

    def rugs(self) -> None:
        """A loose piece drawn as linework with blocks standing inside it (a piano on it, chairs on it) is a rug
        or a low platform, not a table: 15 mm high."""
        blocks = [o for o in self.out.objects if not o["id"].startswith("F")]
        pts = []
        for o in blocks:
            xs = [p[0] for p in o["outline"]]
            ys = [p[1] for p in o["outline"]]
            pts.append(Point(sum(xs) / len(xs), sum(ys) / len(ys)))
        n = 0
        for o in self.out.objects:
            if o.get("name") != "MOBILIARIO_MESA":
                continue
            poly = Polygon(o["outline"])
            if any(poly.contains(p) for p in pts):
                o.update(name="MOBILIARIO_ALFOMBRA", category="rug", height=15.0, material="MAT_mobiliario")
                n += 1
        if n:
            self.out.report["assumptions"].append(
                f"{n} loose piece(s) with furniture standing inside read as rugs or platforms (15 mm), not tables"
            )

    # doors outside the walls (0.7)

    def door_leaves(self, ents: list[Any]) -> None:
        """A door block that no wall opening took (a shaft's front, a cubicle door between partitions) is built as
        its leaf, closed across its opening, 40 mm thick and 2100 mm high. The swing arc tells where: its centre is
        the hinge, the arc end the drawn (open) leaf reaches is the open position, the other end the closed one."""
        n = 0
        for e in ents:
            leaf = _closed_leaf(e)
            if leaf is None:
                continue
            (hx, hy), (cx, cy) = (self.mm(leaf[0]), self.mm(leaf[1]))
            width = math.dist((hx, hy), (cx, cy))
            if not 400.0 <= width <= 2000.0:
                continue
            ux, uy = (cx - hx) / width, (cy - hy) / width
            nx, ny = -uy * 20.0, ux * 20.0
            ring = [
                [_r(hx + nx), _r(hy + ny)],
                [_r(cx + nx), _r(cy + ny)],
                [_r(cx - nx), _r(cy - ny)],
                [_r(hx - nx), _r(hy - ny)],
            ]
            mid = Point((hx + cx) / 2.0, (hy + cy) / 2.0)
            if any(mid.distance(Point(q)) <= DOOR_TAKEN_MM for q in self.o.door_points):
                continue
            n += 1
            self.out.objects.append(
                {
                    "v": 1,
                    "kind": "object",
                    "id": f"D{n}",
                    "name": "PUERTA_HOJA",
                    "category": "door",
                    "outline": ring,
                    "height": 2100.0,
                    "z": 0.0,
                    "layer": e.dxf.get("layer", "0"),
                    "material": "MAT_madera",
                }
            )
        if n:
            self.out.report["door_leaves"] = n
            self.out.report["assumptions"].append(
                f"{n} door block(s) outside any wall opening built as closed leaves (40 mm, 2100 mm high), "
                "hinged where their swing arc is centred"
            )

    # vegetation (0.7)

    def vegetation(self) -> None:
        """Every plant the drawing holds, classified by its real size and where it stands, not by its block name:
        a canopy of VEG_TREE_MM or more is a tree (large from VEG_BIG_TREE_MM), 1-3 m outside the building a
        shrub, inside or under 1.2 m a potted plant. A trunk block inside a canopy is that tree's trunk (dropped);
        a lone trunk is a tree of VEG_TRUNK_CANOPY_MM. Each gets a generic library key in `model` (VEG_*), so the
        map holds one model per kind instead of one per block name."""
        slab = Polygon(self.out.slabs[0]["outline"]) if self.out.slabs else None
        # a detailed block of a known kind (a guitar, a piano) is drawn with many short segments too: only a
        # block of no known kind is read as vegetation by its drawing
        veg = [
            o
            for o in self.out.objects
            if o.get("category") in ("tree", "plant")
            or (
                o["id"] in self.organic
                and o.get("category") in ("furniture", "fixed")
                and (_size(o) >= VEG_TREE_MM or _has_token(o.get("layer", ""), ("VEGET", "PLANT", "PAISAJ", "JARDIN")))
            )
        ]
        if not veg:
            return
        shapes = {o["id"]: Polygon(o["outline"]) for o in veg}
        kinds: Counter[str] = Counter()
        drop: set[str] = set()
        for o in veg:
            poly = shapes[o["id"]]
            minx, miny, maxx, maxy = poly.bounds
            size = max(maxx - minx, maxy - miny)
            c = poly.centroid
            if TRUNK.search(o["name"]) and size < 1000:
                others = [q for q in veg if q is not o and not TRUNK.search(q["name"])]
                if any(shapes[q["id"]].contains(c) for q in others):
                    drop.add(o["id"])
                    continue
                r = VEG_TRUNK_CANOPY_MM / 2.0
                o["outline"] = _ring(Point(c.x, c.y).buffer(r, 24), tol=5.0) or o["outline"]
                o["at"] = [_r(c.x), _r(c.y)]
                o["box"] = [-r, -r, r, r]
                o["rotation"] = 0.0
                size = VEG_TRUNK_CANOPY_MM
            outside = slab is not None and not slab.buffer(-300).contains(c)
            if PALM.search(o["name"]):
                kind, h = "VEG_PALMERA", 6000.0
            elif size >= VEG_TREE_MM:
                kind, h = ("VEG_ARBOL_GRANDE", 9000.0) if size >= VEG_BIG_TREE_MM else ("VEG_ARBOL_MEDIANO", 6000.0)
            elif size >= 1000.0 and outside:
                kind, h = "VEG_ARBUSTO", 1300.0
            elif size >= 1000.0:
                kind, h = "VEG_MACETA_GRANDE", 1700.0
            else:
                kind, h = "VEG_MACETA_CHICA", 800.0
            tree = kind.startswith("VEG_ARBOL") or kind == "VEG_PALMERA"
            o.update(model=kind, category="tree" if tree else "plant", height=h, z=0.0)
            kinds[kind] += 1
        self.out.objects = [o for o in self.out.objects if o["id"] not in drop]
        self.out.report["vegetation"] = dict(kinds.most_common())
        self.out.report["assumptions"].append(
            f"vegetation by size and place, not block name: canopy {VEG_TREE_MM / 1000:g} m or more a tree, 1-3 m "
            f"outside the building a shrub, else a potted plant ({', '.join(f'{k} {v}' for k, v in kinds.items())}); "
            f"{len(drop)} trunk block(s) inside a canopy merged into their tree"
        )

    # built-in and loose furniture, by what stands around it (0.7)

    def furnish(self) -> None:
        """Linework pieces read by their shape and neighbours: a small round piece is a stool (450); a piece with
        two or more seats around it is a table (750) whatever its layer; a counter (900) stays one only when it
        stands against a wall or holds a sink or a hob, else it is a table."""
        pieces = [o for o in self.out.objects if o["id"].startswith("F") and o.get("category") != "rug"]
        if not pieces:
            return
        seats = [Polygon(o["outline"]).centroid for o in self.out.objects if o.get("category") in SEATS]
        n_stool = 0
        for o in pieces:
            poly = Polygon(o["outline"])
            per = poly.length or 1.0
            roundness = 4 * math.pi * poly.area / (per * per)
            minx, miny, maxx, maxy = poly.bounds
            if poly.area <= 0.3e6 and roundness > 0.7 and max(maxx - minx, maxy - miny) <= 600.0:
                o.update(name="MOBILIARIO_BANQUETA", category="stool", height=450.0, material="MAT_madera")
                seats.append(poly.centroid)
                n_stool += 1
        walls = self._wall_bands()
        kitchen = [
            Polygon(o["outline"]) for o in self.out.objects if o.get("category") in ("kitchen", "basin", "appliance")
        ]
        n_table = n_counter = n_bed = 0
        cols = [Polygon(c["outline"]) for c in self.out.columns if c.get("outline")]
        # a plant's outline is not drawn around it: what surrounds a plant is its planter (kept, see below)
        blocks = [
            Polygon(o["outline"])
            for o in self.out.objects
            if not o["id"].startswith("F") and o.get("category") not in ("plant", "tree")
        ]
        drop: set[str] = set()
        for o in pieces:
            if o.get("category") == "stool":
                continue
            poly = Polygon(o["outline"])
            # linework drawn around a block that fills most of it (a bed's outline, a fridge's niche) is that
            # block's own outline, not a second piece of furniture
            if any(poly.contains(b.centroid) and b.area >= 0.4 * poly.area for b in blocks):
                drop.add(o["id"])
                continue
            poly = Polygon(o["outline"])
            around = sum(1 for p in seats if not poly.contains(p) and poly.distance(p) <= SEAT_REACH_MM)
            width = poly.area / max(_long_side(poly), 1.0)
            long_side = _long_side(poly)
            rectish = poly.area >= 0.85 * poly.minimum_rotated_rectangle.area
            if (
                o.get("category") == "table"
                and around < 2
                and rectish
                and 1850.0 <= long_side <= 2250.0
                and 850.0 <= width <= 2000.0
            ):
                # a bed drawn as linework (a rectangle and its blanket), not a table
                o.update(name="MOBILIARIO_CAMA", category="bed", height=500.0, material="MAT_mobiliario")
                n_bed += 1
                continue
            if around == 0 and o.get("category") in ("table", "counter") and any(poly.intersects(c) for c in cols):
                # built around or through a column, with nobody sitting at it: a bench around the column
                o.update(name="MOBILIARIO_BANCO", category="bench", height=450.0, material="MAT_madera")
                continue
            if o.get("category") == "table" and around == 0 and width < FIXED_BENCH_WIDTH and long_side >= 1500.0:
                # long, narrow and nobody sitting at it: a bench, not a table
                o.update(name="MOBILIARIO_BANCO", category="bench", height=450.0, material="MAT_madera")
                continue
            if around >= 2 and width >= 450.0:
                o.update(name="MOBILIARIO_MESA", category="table", height=750.0, material="MAT_madera")
                n_table += 1
            elif (
                o.get("category") == "bench" and width >= 500.0 and walls is not None and poly.distance(walls) <= 150.0
            ):
                # 50 cm or deeper against a wall: a counter (kitchen and vanity tops are 60 deep), not a bench
                o.update(name="MOBILIARIO_FIJO_MESADA", category="counter", height=900.0, material="MAT_mobiliario")
                n_counter += 1
            elif o.get("category") == "counter":
                holds = any(k.intersects(poly.buffer(100)) for k in kitchen)
                against = walls is not None and poly.distance(walls) <= 150.0
                if holds or against:
                    n_counter += 1
                else:
                    o.update(name="MOBILIARIO_MESA", category="table", height=750.0, material="MAT_madera")
                    n_table += 1
        self.out.objects = [o for o in self.out.objects if o["id"] not in drop]
        # a piece with a plant standing in it is a planter, PLANTER_MM high, the plant set into it
        plants = [o for o in self.out.objects if o.get("category") == "plant"]
        n_planter = 0
        for o in self.out.objects:
            if not o["id"].startswith("F") or o.get("category") in ("stool", "door"):
                continue
            poly = Polygon(o["outline"])
            inside = [p for p in plants if poly.contains(Polygon(p["outline"]).centroid)]
            if inside:
                o.update(name="JARDINERA", category="planter", height=PLANTER_MM, material="MAT_madera")
                for p in inside:
                    p["z"] = max(0.0, PLANTER_MM - 350.0)
                n_planter += 1
        # a basin, a sink or a hob standing on a counter sits in its top; one with no counter under it keeps its
        # wall-hung height
        tops = [(Polygon(o["outline"]), o) for o in self.out.objects if o.get("category") in ("counter", "table")]
        for o in self.out.objects:
            if o.get("category") not in ("basin", "kitchen"):
                continue
            c = Polygon(o["outline"]).centroid
            under = next((t for poly, t in tops if poly.contains(c)), None)
            if under is not None:
                if under.get("category") == "table":  # a table holding a basin is a vanity counter
                    under.update(name="MOBILIARIO_FIJO_MESADA", category="counter", height=900.0)
                o["z"] = max(0.0, under["height"] - (180.0 if o["category"] == "basin" else 0.0))
            elif o["category"] == "basin":
                o["z"] = 400.0  # wall-hung: its rim near 850 mm
            else:
                poly = Polygon(o["outline"])
                minx, miny, maxx, maxy = poly.bounds
                if max(maxx - minx, maxy - miny) < 700.0:  # a hob or a sink on a counter the drawing leaves out
                    o["z"] = 900.0
        self.out.report["furniture_linework"] = {
            "stools": n_stool,
            "tables": n_table,
            "counters": n_counter,
            "beds": n_bed,
            "planters": n_planter,
        }

    def _local_box(self, e: Any) -> list[float] | None:
        """The block's footprint in its own axes (scaled by the insert's x/y scale, mm): [xmin, ymin, xmax, ymax]
        measured from the insert point before rotation."""
        try:
            blk = e.doc.blocks.get(e.dxf.name)
            b = ezbbox.extents(blk, fast=True)
        except Exception:
            return None
        if not b.has_data:
            return None
        sx, sy = float(e.dxf.xscale), float(e.dxf.yscale)
        base = e.doc.blocks.get(e.dxf.name).block.dxf.base_point
        xs = sorted(((b.extmin.x - base.x) * sx * self.k, (b.extmax.x - base.x) * sx * self.k))
        ys = sorted(((b.extmin.y - base.y) * sy * self.k, (b.extmax.y - base.y) * sy * self.k))
        if xs[1] - xs[0] <= 0 or ys[1] - ys[0] <= 0:
            return None
        return [_r(xs[0]), _r(ys[0]), _r(xs[1]), _r(ys[1])]

    # slab

    def slab(self) -> None:
        parts = []
        for w in self.walls:
            axis = [(v[0], v[1]) for v in w["axis"]]
            if w.get("closed"):
                axis.append(axis[0])
            if len(axis) >= 2:
                parts.append(LineString(axis).buffer(w["thickness"] / 2.0, cap_style=2, join_style=2))
        for c in self.out.columns:
            parts.append(Polygon(c["outline"]))
        for cw in self.out.curtain_walls:
            parts.append(LineString(cw["path"]).buffer(60.0, cap_style=2))
        if not parts:
            return
        u = unary_union(parts).buffer(SLAB_CLOSE_MM, join_style=2).buffer(-SLAB_CLOSE_MM, join_style=2)
        polys = sorted(_polys(u), key=lambda p: -p.area)
        if not polys:
            return
        main = Polygon(polys[0].exterior)
        ring = _ring(main, tol=25.0, max_verts=200)
        if ring and main.area > 4e6:
            self.out.slabs.append({"v": 1, "kind": "slab", "id": "LOSA", "outline": ring, "thickness": 150.0})
            self.out.report["slab"] = True
            self.out.report["assumptions"].append(
                f"floor slab: the outline around the walls, columns and glazing with gaps under "
                f"{SLAB_CLOSE_MM / 1000:g} m closed ({main.area / 1e6:.0f} m²); check it against the drawing"
            )


def extract_extras(entities: list[Any], k: float, opts: ExtrasOptions, walls: list[dict[str, Any]]) -> Extras:
    """Columns, curtain walls, objects and a slab from the top-level entities (drawing units, k to mm)."""
    return _Extractor(entities, k, opts, walls).run()


def underlay_segments(
    entities: list[Any], k: float, skip: list[str] | None = None, min_mm: float = 1.0
) -> tuple[list[list[float]], Counter[str]]:
    """The drawing flattened for add_underlay: [[x0, y0, x1, y1], ...] in mm, and the count per layer."""
    out: list[list[float]] = []
    per_layer: Counter[str] = Counter()
    seen: set[tuple[int, int, int, int]] = set()
    for e in entities:
        layer = e.dxf.get("layer", "0")
        if skip and _match(layer, skip):
            continue
        for a, b, lay in segments(e):
            if skip and _match(lay, skip):
                continue
            x0, y0, x1, y1 = a[0] * k, a[1] * k, b[0] * k, b[1] * k
            if math.hypot(x1 - x0, y1 - y0) < min_mm:
                continue
            key = (round(x0), round(y0), round(x1), round(y1))
            if key in seen or (key[2], key[3], key[0], key[1]) in seen:
                continue
            seen.add(key)
            out.append([_r(x0), _r(y0), _r(x1), _r(y1)])
            per_layer[lay] += 1
    return out, per_layer


# --- helpers --------------------------------------------------------------------------------


def _organic(segs: list[tuple[Vec, Vec, str]], size: float) -> bool:
    """A block drawn as vegetation: many segments, most of them short against its size (leaves, a canopy)."""
    if len(segs) < 80 or size <= 0:
        return False
    lengths = sorted(math.dist(a, b) for a, b, _ in segs)
    return lengths[len(lengths) // 2] <= 0.03 * size


def _closed_leaf(e: Any) -> tuple[Vec, Vec] | None:
    """(hinge, closed end) of a door INSERT in drawing units: the largest swing arc in the block, its end away
    from the drawn leaf. None when the block has no arc."""
    arcs, lines = [], []
    try:
        for v in e.virtual_entities():
            t = v.dxftype()
            if t == "ARC":
                arcs.append(v)
            elif t == "LINE":
                lines.append(((v.dxf.start.x, v.dxf.start.y), (v.dxf.end.x, v.dxf.end.y)))
            elif t in ("LWPOLYLINE", "POLYLINE"):
                for sub in v.virtual_entities():
                    if sub.dxftype() == "LINE":
                        lines.append(((sub.dxf.start.x, sub.dxf.start.y), (sub.dxf.end.x, sub.dxf.end.y)))
                    elif sub.dxftype() == "ARC":
                        arcs.append(sub)
    except Exception:
        return None
    if not arcs:
        return None
    arc = max(arcs, key=lambda a: a.dxf.radius)
    r = arc.dxf.radius
    # in world coordinates: a mirrored insert gives arcs whose extrusion points down (OCS x mirrored)
    centre = arc.ocs().to_wcs(arc.dxf.center)
    c = (centre.x, centre.y)
    ends = [(p.x, p.y) for p in (arc.start_point, arc.end_point)]

    def lines_at(p: Vec) -> int:
        reach = 0.08 * r
        return sum(1 for a, b in lines if min(math.dist(p, a), math.dist(p, b)) <= reach)

    # the open leaf is a thin rectangle drawn out to one arc end (two or three lines meet there); a threshold or a
    # jamb line reaching the other end is a single line: the closed position is the end with fewer lines
    counts = [lines_at(p) for p in ends]
    open_end = 0 if counts[0] >= counts[1] else 1
    return c, ends[1 - open_end]


def _size(o: dict[str, Any]) -> float:
    xs = [p[0] for p in o["outline"]]
    ys = [p[1] for p in o["outline"]]
    return max(max(xs) - min(xs), max(ys) - min(ys))


def _long_side(poly: Polygon) -> float:
    xy = list(poly.minimum_rotated_rectangle.exterior.coords)
    return max(math.dist(xy[0], xy[1]), math.dist(xy[1], xy[2]))


def _category(name: str, layer: str) -> tuple[str, float, float]:
    for pat, cat, h, z in CATEGORIES:
        if pat.search(name):
            return cat, h, z
    for pat, cat, h, z in LAYER_DEFAULTS:
        if pat.search(layer):
            return cat, h, z
    return GENERIC


def _outline(lines: list[LineString]) -> list[list[float]] | None:
    merged = unary_union(lines)
    polys = list(polygonize(merged))
    if polys:
        g = unary_union(polys)
        hull = merged.convex_hull
        # a shape whose closed faces cover little of its hull (an open drawing) reads as its hull
        g = hull if g.area < 0.5 * hull.area else g
    else:
        g = merged.convex_hull
    polys = sorted(_polys(g), key=lambda p: -p.area)
    if not polys:
        return None
    return _ring(Polygon(polys[0].exterior), tol=8.0, max_verts=OUTLINE_MAX_VERTS)


def _polys(g: Any) -> list[Polygon]:
    if g.is_empty:
        return []
    if isinstance(g, Polygon):
        return [g]
    if isinstance(g, MultiPolygon):
        return list(g.geoms)
    if hasattr(g, "geoms"):
        return [p for x in g.geoms for p in _polys(x)]
    return []


def _ring(poly: Polygon, tol: float = 2.0, max_verts: int = 200) -> list[list[float]] | None:
    p = poly
    t = tol
    while True:
        s = p.simplify(t, preserve_topology=True)
        coords = list(s.exterior.coords)[:-1]
        if len(coords) <= max_verts or t > 500:
            break
        t *= 2
    if len(coords) < 3 or s.area < 1.0:
        return None
    # one vertex per point, no two closer than 1 mm
    out: list[list[float]] = []
    for x, y in coords:
        if out and math.dist(out[-1], (x, y)) < 1.0:
            continue
        out.append([_r(x), _r(y)])
    if len(out) >= 2 and math.dist(out[0], out[-1]) < 1.0:
        out.pop()
    return out if len(out) >= 3 else None


def _merge_groups(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    changed = True
    while changed:
        changed = False
        out: list[dict[str, Any]] = []
        for g in groups:
            for h in out:
                if abs(_ang_diff(g["ang"], h["ang"])) > GLASS_ANGLE:
                    continue
                sign = 1 if _dot(g["n"], h["n"]) > 0 else -1
                goff = [o * sign for o in g["offs"]]
                if abs(sum(goff) / len(goff) - sum(h["offs"]) / len(h["offs"])) > GLASS_BAND_MM:
                    continue
                gs = sorted((_proj(g, h, g["s"][0]), _proj(g, h, g["s"][1])))
                if gs[0] <= h["s"][1] + GLASS_JOIN_MM and gs[1] >= h["s"][0] - GLASS_JOIN_MM:
                    h["s"] = (min(h["s"][0], gs[0]), max(h["s"][1], gs[1]))
                    h["offs"].extend(goff)
                    changed = True
                    break
            else:
                out.append(g)
        groups = out
    return groups


def _proj(g: dict[str, Any], h: dict[str, Any], s: float) -> float:
    """Station s along g's line, expressed along h's direction."""
    p = (g["d"][0] * s, g["d"][1] * s)
    return p[0] * h["d"][0] + p[1] * h["d"][1]


def _ang_diff(a: float, b: float) -> float:
    d = (a - b) % math.pi
    return min(d, math.pi - d)


def _dot(a: Vec, b: Vec) -> float:
    return a[0] * b[0] + a[1] * b[1]


def _r(v: float) -> float:
    return round(float(v), 1)


__all__ = ["Extras", "ExtrasOptions", "Point", "check_region", "extract_extras", "in_region", "underlay_segments"]
