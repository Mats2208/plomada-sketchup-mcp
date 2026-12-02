"""The MCP server: tool definitions over the SketchUp connection.

Every length is millimetres. Read-only tools may be retried by the bridge on
a stale socket; mutating tools never are. Each mutating call is one undo step
in SketchUp.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field, ValidationError

from . import __version__
from .cadfile import TEMP_PREFIX, open_file, to_dwg
from .config import BridgeConfig, load_config
from .connection import SketchUpClient
from .dxf import DxfPlanError, load_drawing, read_plan
from .dxfwrite import build_doc, write_plan
from .errors import NOT_RESPONDING, BridgeError, NotResponding, describe
from .extras import check_region, in_region, underlay_segments
from .infer import UNIT_MM, InferError, InferOptions, LayerRoles, infer_plan
from .models import (
    ELEVATION_MAX_MM,
    ELEVATION_MIN_MM,
    SLAB_TOP_OFFSET_MAX_MM,
    Column,
    CurtainWall,
    DrawingSection,
    EdgeBand,
    Furniture,
    Object,
    Opening,
    Plan,
    Planter,
    Pool,
    Railing,
    Ramp,
    Room,
    Site,
    Slab,
    Stair,
    Vertex,
    Wall,
    describe_error,
)
from .preview import PreviewError, render, save
from .repair import MAX_REPAIRS, repair_overlap
from .revit_plan import HORIZUN_SCHEMA_VERSION, RevitStorey, plan_to_revit
from .skpversion import SkpVersionError, convert, target_build
from .stack import align_offset, centres

INSTRUCTIONS = """\
Plomada models architecture inside a running SketchUp (2025 on Windows, 2026 on macOS) from plans drawn in any CAD.
All lengths are millimetres in world coordinates; z is up, the floor is z 0.

Typical flow: status -> build_from_autocad(dxf_path) -> capture_view -> get_plan.
build_from_autocad turns a DXF or DWG into manifold walls with real openings, window and door
components, a floor slab, a roof, stairs and room labels, as ONE undo step. It reads AutoCAD MCP
Pro's ACADMCP_ARCH records, Plomada's PLOMADA records, or the PLOMADA-* layer standard any CAD or
AutoCAD MCP can draw (docs/drawing-standard.md): walls as lines, arcs or polylines on
PLOMADA-MURO-<thickness mm>, doors and windows as a line from jamb to jamb on the wall axis on
PLOMADA-PUERTA[-<height>] and PLOMADA-VENTANA[-<sill>-<height>], room names on PLOMADA-AMBIENTE,
stairs as a line up the run on PLOMADA-ESCALERA-<width>, blocks on PLOMADA-MUEBLE.
Several floors: one DXF per floor, built in order with storey="N00", "N01", ...; each new storey
is stacked on the one below, its slab gets the stair wells, the roof below is replaced.
Furniture blocks become real models from the component library where it maps them (furniture=
"library", the default) or simple boxes ("massing"). The ground-floor DXF can carry the site:
SITIO_<NAME> blocks (ARBOL, PALMERA, PINO, ARBUSTO, MACETA, AUTO, SUV, PICKUP, REPOSERA,
PARRILLA, MESA_JARDIN, PERSONA, FAROLA) and polylines on SITIO-PAVIMENTO, SITIO-DECK,
SITIO-PILETA (closed) and SITIO-CERCO; then add_terrain lays the lawn around it all.
For a drawing set (plans, elevations, sections, axonometrics) use export_drawings, never execute_ruby.
Edit afterwards with move_opening, set_wall_height, add_wall, add_opening, add_slab, set_slab,
add_roof, set_material; they read the plan back from the model, never from the DXF, and take storey
when the model has several.
Curves: any polyline vertex (wall axis, outline, hole, path) may be [x, y, bulge], bulge = tan(sweep / 4),
positive counter-clockwise, at most 1. Plans also hold slabs, columns, curtain_walls, railings, planters,
pools, ramps and arched openings; elevation puts a storey at any height (SS below 0), ground_level_mm sets
the ground. Route: author PlanInput JSON once -> build_plan -> write_plan_dxf (open=true lands it in
AutoCAD); preview_plan shows a plan or a DXF as a PNG without SketchUp.
An ordinary drawing (an architect's DXF or DWG: walls as parallel lines, doors as leaf and arc, rooms as
text) goes through plan_from_dxf, which returns a DRAFT plan and a report: review it, fix the plan, tell
the user what was assumed, then build_plan. plan_from_dxf, write_plan_dxf and preview_plan need no SketchUp.
For Revit, revit_batches compiles the plan (or one per storey) into ordered Horizun Revit MCP calls; it needs
neither SketchUp nor Revit.
If a mutating call times out or the connection drops, its outcome is unknown: call get_plan or
status before retrying. execute_ruby is off unless the user enables it in SketchUp.
"""

READ = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)


def _mut(destructive: bool, idempotent: bool) -> ToolAnnotations:
    return ToolAnnotations(
        read_only_hint=False, destructive_hint=destructive, idempotent_hint=idempotent, open_world_hint=False
    )


def exact_errors(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Returns refusals as an error result carrying exactly our sentence (the
    SDK would prefix a raised ToolError with "Error executing tool <name>:")."""

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await fn(*args, **kwargs)
        except ToolError as exc:
            return CallToolResult(content=[TextContent(type="text", text=str(exc))], is_error=True)

    return wrapper


Mm = float
DeadlineMs = Annotated[
    int, Field(ge=1_000, le=600_000, description="ms the job may run in SketchUp before it aborts and reverts")
]
STOREY_PATTERN = r"^[A-Za-z0-9_-]{1,16}$"
STYLE_HELP = (
    "shaded = materials and edges; hidden_line = visible edges only on white faces, the input for line or canny "
    "ControlNets; lines_only = wireframe, every edge including the hidden ones behind walls"
)
GroundLevel = Annotated[
    float | None,
    Field(
        ge=ELEVATION_MIN_MM,
        le=ELEVATION_MAX_MM,
        description="mm of the ground the site and terrain sit on (stored in the model); default 0",
    ),
]
Ring = list[Vertex]
TopOffset = Annotated[
    float | None,
    Field(
        ge=-SLAB_TOP_OFFSET_MAX_MM,
        le=SLAB_TOP_OFFSET_MAX_MM,
        description="mm of the slab top above the storey floor (a step down is negative)",
    ),
]
StoreyName = Annotated[
    str | None,
    Field(
        pattern=STOREY_PATTERN,
        description="storey: N00 ground, N01 first floor...; required when the model has several",
    ),
]


class PlanInput(BaseModel):
    """A plan in the AutoCAD MCP Pro record format (mm)."""

    walls: Annotated[list[Wall], Field(min_length=1, description="wall records")]
    openings: Annotated[list[Opening], Field(default_factory=list, description="door and window records")]
    rooms: Annotated[list[Room], Field(default_factory=list, description="room records")]
    stairs: Annotated[
        list[Stair], Field(default_factory=list, description="stair records: from this storey up to the next")
    ]
    furniture: Annotated[
        list[Furniture], Field(default_factory=list, description="catalogue pieces: item, back-left corner, rotation")
    ]
    site: Annotated[Site, Field(default_factory=Site, description="site objects, paving, decks, pools, fences")]
    slabs: Annotated[
        list[Slab], Field(default_factory=list, description="slabs with holes; any slab replaces the automatic one")
    ]
    columns: Annotated[list[Column], Field(default_factory=list, description="round (at + diameter) or outline")]
    curtain_walls: Annotated[list[CurtainWall], Field(default_factory=list, description="glazed walls on a path")]
    railings: Annotated[list[Railing], Field(default_factory=list, description="glass, bars or solid, on a slab")]
    planters: Annotated[list[Planter], Field(default_factory=list, description="curbed soil, planted from the library")]
    pools: Annotated[list[Pool], Field(default_factory=list, description="recessed or raised pools, any storey")]
    ramps: Annotated[list[Ramp], Field(default_factory=list, description="ramps from z_start to z_end, at most 20 %")]
    objects: Annotated[
        list[Object],
        Field(
            default_factory=list,
            description="0.7: drawing blocks where they are drawn (seats, desks, WCs...): library model by name, "
            "else the outline extruded",
        ),
    ]
    site_on_ground: Annotated[bool, Field(description="place this plan's site at ground_level_mm itself")] = False


class StackCopy(BaseModel):
    """A copy of a typical floor, as a storey of its own."""

    name: Annotated[str, Field(pattern=STOREY_PATTERN)]
    elevation: Annotated[float, Field(ge=ELEVATION_MIN_MM, le=ELEVATION_MAX_MM, description="mm of its floor")]


class StackStorey(BaseModel):
    """One floor for stack_storeys."""

    name: Annotated[str, Field(pattern=STOREY_PATTERN)]
    elevation: Annotated[float, Field(ge=ELEVATION_MIN_MM, le=ELEVATION_MAX_MM, description="mm of its floor")]
    copies: list[StackCopy] = Field(default_factory=list)


class RevitStoreyInput(BaseModel):
    """One storey for revit_batches: a plan or a DXF, plus its name, height and elevation."""

    plan: Annotated[PlanInput | None, Field(description="the storey's plan, mm")] = None
    dxf_path: Annotated[str | None, Field(min_length=1, description="or a .dxf / .dwg build_from_autocad reads")] = None
    name: Annotated[
        str | None, Field(pattern=STOREY_PATTERN, description="N00, N01...; default the file's storey or by order")
    ] = None
    height: Annotated[float | None, Field(gt=0, le=10_000, description="storey and wall height, mm")] = None
    elevation: Annotated[
        float | None,
        Field(
            ge=ELEVATION_MIN_MM, le=ELEVATION_MAX_MM, description="mm of the floor; default stacked on the one below"
        ),
    ] = None


UnitsChoice = Annotated[
    Literal["auto", "mm", "cm", "m", "in", "ft"],
    Field(description="drawing unit; auto follows $INSUNITS (records are always mm; inches and feet must be given)"),
]


class Bridge:
    """Holds the one SketchUp connection the tools share."""

    def __init__(self, config: BridgeConfig | None = None) -> None:
        self.config = config or load_config()
        self.client = SketchUpClient(self.config)

    async def read(
        self, tool: str, method: str, params: dict[str, Any] | None = None, timeout: float | None = None
    ) -> Any:
        try:
            return await self.client.call(method, params or {}, read_only=True, timeout=timeout)
        except BridgeError as err:
            raise ToolError(describe(err, tool)) from None

    async def mutate(
        self,
        tool: str,
        method: str,
        params: dict[str, Any],
        ctx: Context | None,
        deadline_ms: int | None = None,
    ) -> Any:
        async def progress(done: float, total: float | None, message: str | None) -> None:
            if ctx is not None:
                await ctx.report_progress(done, total, message)

        try:
            return await self.client.call(
                method,
                params,
                read_only=False,
                deadline_ms=deadline_ms or self.config.default_deadline_ms,
                on_progress=progress,
            )
        except BridgeError as err:
            raise ToolError(describe(err, tool)) from None


def build_options(
    storey_height: float,
    slab: bool,
    roof: str,
    overhang: float,
    replace: bool,
    storey: str = "N00",
    elevation: float | None = None,
    library: str | None = None,
    furniture: str = "library",
    ground_level_mm: float | None = None,
) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "furniture": furniture,
        "storey_height": storey_height,
        "slab": slab,
        "roof": roof,
        "overhang": overhang,
        "replace": replace,
        "storey": storey,
    }
    if elevation is not None:
        opts["elevation"] = elevation
    if library is not None:
        opts["library"] = library
    if ground_level_mm is not None:
        opts["ground_level_mm"] = ground_level_mm
    return opts


def slab_fields(**fields: Any) -> dict[str, Any]:
    """The slab fields given (not None), as the extension takes them: rings as lists, edge_band false as null."""
    out: dict[str, Any] = {}
    for key, value in fields.items():
        if value is None:
            continue
        if key == "outline":
            value = [list(p) for p in value]
        elif key == "holes":
            value = [[list(p) for p in ring] for ring in value]
        elif key == "edge_band":
            value = value.model_dump() if value is not False else None
        out[key] = value
    return out


async def build_repaired(
    b: Bridge, wire: dict[str, Any], opts: dict[str, Any], ctx: Context | None, deadline_ms: int | None
) -> dict[str, Any]:
    """build_plan, fixing each junction SketchUp refuses (repair.py) and trying again. A refusal leaves the model
    untouched (the plan is solved before anything is built), so a retry is safe."""
    repairs: list[str] = []
    for _ in range(MAX_REPAIRS + 1):
        try:
            result = await b.mutate("build_plan", "build_plan", {"plan": wire, "options": opts}, ctx, deadline_ms)
        except ToolError as exc:
            fixed = repair_overlap(wire, str(exc)) if "-32004" in str(exc) else None
            if fixed is None:
                if repairs:
                    raise ToolError(f"{exc} (after {len(repairs)} repairs: {'; '.join(repairs)})") from None
                raise
            wire, how = fixed
            repairs.append(how)
            continue
        if isinstance(result, dict):
            result["repairs"] = repairs
            if repairs:
                result["plan_repaired"] = wire
        return result
    raise ToolError(
        f"build_plan refused its input (-32004): still refused after {MAX_REPAIRS} repairs: {'; '.join(repairs)}"
    )


def with_storey(params: dict[str, Any], storey: str | None) -> dict[str, Any]:
    if storey is not None:
        params["storey"] = storey
    return params


def create_server(bridge: Bridge | None = None) -> MCPServer:
    b = bridge or Bridge()
    cfg = b.config
    mcp = MCPServer("plomada", instructions=INSTRUCTIONS, version=__version__)
    library_path = str(cfg.library_dir) if cfg.library_dir else None

    # --- read-only ----------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    @exact_errors
    async def status(
        reset_max_tick: Annotated[
            bool, Field(description="start measuring max_tick_ms afresh after this answer (for benchmarks)")
        ] = False,
    ) -> dict[str, Any]:
        """Connection to SketchUp, versions, capabilities (pro, entities_build, pbr, fbx_export), queue
        length, the running job with its progress, and the longest pump tick (max_tick_ms)."""
        params = {"reset_max_tick": True} if reset_max_tick else {}
        try:
            st = await b.client.call("status", params, read_only=True, timeout=cfg.status_timeout_s)
        except NotResponding:
            raise ToolError(NOT_RESPONDING) from None
        except BridgeError as err:
            raise ToolError(describe(err, "status")) from None
        st["bridge_version"] = __version__
        return st

    @mcp.tool(annotations=READ)
    @exact_errors
    async def model_info(
        detail: Annotated[
            bool, Field(description="also check the house: manifold walls, internal faces, doors, windows, glass panes")
        ] = False,
    ) -> dict[str, Any]:
        """Model path, units, top-level entity counts per tag and type, Plomada objects, and the bounding
        box in mm."""
        return await b.read("model_info", "model_info", {"detail": True} if detail else {})

    @mcp.tool(annotations=READ)
    @exact_errors
    async def list_entities(
        tag: Annotated[str | None, Field(description="only entities on this tag, e.g. Muros")] = None,
        cursor: Annotated[int | None, Field(description="next_cursor from the previous page (persistent_id)")] = None,
        limit: Annotated[int, Field(ge=1, le=200, description="entities per page")] = 200,
    ) -> dict[str, Any]:
        """Top-level entities ordered by persistent_id, a page at a time; bounds in mm."""
        params: dict[str, Any] = {"limit": limit}
        if tag is not None:
            params["tag"] = tag
        if cursor is not None:
            params["cursor"] = cursor
        return await b.read("list_entities", "list_entities", params)

    @mcp.tool(annotations=READ)
    @exact_errors
    async def list_tags() -> dict[str, Any]:
        """Tags (layers) with visibility, colour and top-level entity count."""
        return await b.read("list_tags", "list_tags")

    @mcp.tool(annotations=READ)
    @exact_errors
    async def list_materials() -> dict[str, Any]:
        """Materials with RGB, alpha, texture flag and PBR factors when set."""
        return await b.read("list_materials", "list_materials")

    @mcp.tool(annotations=READ)
    @exact_errors
    async def get_plan(
        storey: Annotated[str | None, Field(pattern=STOREY_PATTERN, description="storey; default the lowest")] = None,
    ) -> dict[str, Any]:
        """The plan of one storey read back from the model's plomada attributes: walls, openings, rooms,
        stairs and storey settings (name, height, elevation) in the AutoCAD MCP Pro record format (mm),
        plus every storey in the model."""
        return await b.read("get_plan", "get_plan", with_storey({}, storey))

    @mcp.tool(annotations=READ, structured_output=False)
    @exact_errors
    async def capture_view(
        width: Annotated[int, Field(ge=64, le=8192, description="image width, px")] = cfg.capture_width,
        height: Annotated[int, Field(ge=64, le=8192, description="image height, px")] = cfg.capture_height,
        style: Annotated[
            Literal["shaded", "hidden_line", "lines_only"], Field(description="this image only; " + STYLE_HELP)
        ] = "shaded",
        view: Annotated[
            Literal["current", "fit"], Field(description="current camera, or a south-west view framing the house")
        ] = "current",
    ) -> list[Any]:
        """A JPEG of the SketchUp viewport (quality 0.7, shrunk until under 350 KB). The camera and render
        mode are restored afterwards. Returns the image and its file path in %TEMP%."""
        res = await b.read(
            "capture_view", "capture_view", {"width": width, "height": height, "style": style, "view": view}
        )
        data = base64.b64decode(res.pop("data_base64"))
        return [Image(data=data, format="jpeg"), res]

    @mcp.tool(annotations=READ)
    @exact_errors
    async def job_status() -> dict[str, Any]:
        """The running job (id, method, progress), queued jobs, and the last finished jobs."""
        return await b.read("job_status", "job_status")

    @mcp.tool(annotations=READ)
    @exact_errors
    async def plan_from_dxf(
        path: Annotated[str, Field(min_length=1, description="an ordinary DXF or DWG: linework, no records")],
        layers: Annotated[
            LayerRoles | None,
            Field(
                description="layers per role, case-insensitive, * wildcards: walls, doors, windows, rooms, ignore; "
                "a role left out is found by layer name (MURO, WALL, PUERTA, DOOR, VENTANA, WINDOW, TEXTO, ROOM...)"
            ),
        ] = None,
        units: Annotated[
            Literal["auto", "mm", "cm", "dm", "m", "in", "ft"],
            Field(
                description="drawing units; auto reads $INSUNITS and overrules it when the walls only pair in another"
            ),
        ] = "auto",
        thickness_min: Annotated[float, Field(ge=10, le=1_000, description="thinnest wall, mm")] = 60.0,
        thickness_max: Annotated[float, Field(ge=20, le=2_000, description="thickest wall, mm")] = 600.0,
        default_opening: Annotated[
            Literal["door", "window", "skip"],
            Field(description="what an empty gap in a wall (nothing drawn in it) becomes; skip leaves the gap open"),
        ] = "skip",
        door_height: Annotated[float, Field(gt=0, le=10_000, description="mm, every inferred door")] = 2100.0,
        window_sill: Annotated[float, Field(ge=0, le=10_000, description="mm, every inferred window")] = 900.0,
        window_height: Annotated[float, Field(gt=0, le=10_000, description="mm, every inferred window")] = 1200.0,
        region: Annotated[
            tuple[float, float, float, float] | None,
            Field(
                description="[xmin, ymin, xmax, ymax] in DRAWING units: read only the entities whose centre is inside, "
                "for a sheet that holds several plans side by side; coordinates stay those of the drawing"
            ),
        ] = None,
        extras: Annotated[
            bool,
            Field(
                description="0.7: also infer columns (column layers or blocks), glazing outside the walls as curtain "
                "walls, every furniture/sanitary/equipment block as an object where it is drawn, and the floor slab"
            ),
        ] = True,
    ) -> dict[str, Any]:
        """Infers a DRAFT plan from an ordinary architectural DXF (an architect's drawing or any AutoCAD
        linework: walls as parallel lines, outlines or hatches, doors as leaf and swing arc or blocks, windows
        as lines across a gap or blocks, room names as text). Returns {"plan": the PlanInput build_plan takes,
        "report": layers used, units, per-wall paired_pct, unclassified_gaps, dropped pieces, unpaired lines,
        issues, assumptions and a verdict}. Read the report, fix the plan (heights, sills, materials and every
        listed gap or issue), then call build_plan; never build a plan with unresolved report items without
        telling the user. A DXF with ACADMCP_ARCH or PLOMADA records goes to build_from_autocad instead. Reads
        the file only; SketchUp is not involved."""
        try:
            region = check_region(region)
        except ValueError as exc:
            raise ToolError(f"plan_from_dxf refused its input (-32004): {exc}. Fix it and call again.") from None
        if thickness_min >= thickness_max:
            raise ToolError(
                f"plan_from_dxf refused its input (-32004): thickness_min {thickness_min:g} must be below "
                f"thickness_max {thickness_max:g}. Fix it and call again."
            )
        opts = InferOptions(
            units=units,
            layers=layers,
            thickness_min=thickness_min,
            thickness_max=thickness_max,
            default_opening=default_opening,
            door_height=door_height,
            window_sill=window_sill,
            window_height=window_height,
            region=region,
            extras=extras,
        )
        try:
            result = await asyncio.to_thread(infer_plan, path, opts)
        except InferError as exc:
            raise ToolError(
                f"plan_from_dxf refused its input (-32004): {exc}. Fix the DXF or the call and try again."
            ) from None
        return result.wire()

    # --- the flagship -----------------------------------------------------------------------

    @mcp.tool(annotations=_mut(destructive=True, idempotent=False))
    @exact_errors
    async def build_from_autocad(
        dxf_path: Annotated[
            str,
            Field(
                min_length=1,
                description="a .dxf or .dwg (a DWG needs the ODA File Converter or LibreDWG) holding AutoCAD MCP "
                "Pro records, PLOMADA records or the PLOMADA-* layer standard",
            ),
        ],
        ctx: Context,
        storey_height: Annotated[
            float, Field(gt=0, le=10_000, description="storey and wall height, mm")
        ] = cfg.storey_height_mm,
        slab: Annotated[bool, Field(description="build the 150 mm floor slab under the exterior wall")] = True,
        roof: Annotated[
            Literal["flat", "gable", "hip", "none"],
            Field(description="gable needs a rectangular footprint; hip takes any outline (L, T, U...)"),
        ] = "flat",
        overhang: Annotated[
            float, Field(ge=0, le=3_000, description="roof overhang past the outer face, mm")
        ] = cfg.overhang_mm,
        replace: Annotated[
            bool, Field(description="first erase the groups and components Plomada built before on this storey")
        ] = True,
        storey: Annotated[
            str,
            Field(
                pattern=STOREY_PATTERN, description="N00 ground, N01 first floor...; replace erases only this storey"
            ),
        ] = "N00",
        elevation: Annotated[
            float | None,
            Field(
                ge=-100_000, le=1_000_000, description="mm of this storey's floor; default stacked on the storey below"
            ),
        ] = None,
        furniture: Annotated[
            Literal["library", "massing"],
            Field(description="library: real 3D models from the component library where mapped; massing: simple boxes"),
        ] = "library",
        ground_level_mm: GroundLevel = None,
        deadline_ms: DeadlineMs = cfg.default_deadline_ms,
        units: UnitsChoice = "auto",
    ) -> dict[str, Any]:
        """Builds the exact 3D house of a CAD plan in one call and one undo step: manifold walls with real
        openings (jambs, sills, soffits), window and door components with glass and leaves, floor slab, roof
        and room labels. The plan comes from AutoCAD MCP Pro records, PLOMADA records or the PLOMADA-* layer
        standard of any CAD; the bridge reads the file, SketchUp only gets the plan."""
        try:
            parsed = await asyncio.to_thread(read_plan, dxf_path, storey_height, units)
        except DxfPlanError as exc:
            raise ToolError(
                f"build_from_autocad refused its input (-32004): {exc}. Fix the DXF or the path and call it again."
            ) from None
        params = {
            "plan": parsed.plan.to_wire(),
            "options": build_options(
                storey_height,
                slab,
                roof,
                overhang,
                replace,
                storey,
                elevation,
                library_path,
                furniture,
                ground_level_mm,
            ),
            "label": f"build from AutoCAD ({parsed.path.name})",
        }
        res = await b.mutate("build_from_autocad", "build_plan", params, ctx, deadline_ms)
        res["dxf"] = str(parsed.path)
        res["records"] = parsed.records
        res["units"] = parsed.units
        if parsed.units_note:
            res["units_note"] = parsed.units_note
        res["warnings"] = list(res.get("warnings", [])) + parsed.warnings
        return res

    @mcp.tool(annotations=_mut(destructive=True, idempotent=False))
    @exact_errors
    async def build_plan(
        plan: Annotated[PlanInput, Field(description="walls, openings, rooms and the 0.5 records, in mm")],
        ctx: Context,
        storey_height: Annotated[
            float, Field(gt=0, le=10_000, description="storey and wall height, mm")
        ] = cfg.storey_height_mm,
        slab: Annotated[bool, Field(description="build the floor slab under the exterior wall")] = True,
        roof: Annotated[
            Literal["flat", "gable", "hip", "none"],
            Field(description="gable needs a rectangular footprint; hip takes any outline (L, T, U...)"),
        ] = "flat",
        overhang: Annotated[float, Field(ge=0, le=3_000, description="roof overhang, mm")] = cfg.overhang_mm,
        replace: Annotated[bool, Field(description="first erase what Plomada built before on this storey")] = True,
        storey: Annotated[
            str,
            Field(
                pattern=STOREY_PATTERN, description="N00 ground, N01 first floor...; replace erases only this storey"
            ),
        ] = "N00",
        elevation: Annotated[
            float | None,
            Field(
                ge=-100_000, le=1_000_000, description="mm of this storey's floor; default stacked on the storey below"
            ),
        ] = None,
        furniture: Annotated[
            Literal["library", "massing"],
            Field(description="library: real 3D models from the component library where mapped; massing: simple boxes"),
        ] = "library",
        ground_level_mm: GroundLevel = None,
        deadline_ms: DeadlineMs = cfg.default_deadline_ms,
        repair: Annotated[
            bool,
            Field(
                description="0.7: when SketchUp refuses an ambiguous junction (two walls overlapping, a stub too short "
                "for its joints), move the wall end onto the other's axis (or drop the stub) and retry; every fix is "
                "listed in the result's repairs. For plans inferred from real drawings"
            ),
        ] = False,
    ) -> dict[str, Any]:
        """Builds a house from plan JSON (the same records build_from_autocad reads from a DXF), as one undo step."""
        try:
            checked = Plan.model_validate(plan.model_dump())
        except ValidationError as exc:
            raise ToolError(
                f"build_plan refused its input (-32004): {describe_error(exc, 'plan')}. Fix it and call again."
            ) from None
        wire = checked.to_wire()
        opts = build_options(
            storey_height, slab, roof, overhang, replace, storey, elevation, library_path, furniture, ground_level_mm
        )
        if repair:
            return await build_repaired(b, wire, opts, ctx, deadline_ms)
        params = {
            "plan": wire,
            "options": build_options(
                storey_height,
                slab,
                roof,
                overhang,
                replace,
                storey,
                elevation,
                library_path,
                furniture,
                ground_level_mm,
            ),
        }
        return await b.mutate("build_plan", "build_plan", params, ctx, deadline_ms)

    # --- edits ------------------------------------------------------------------------------

    @mcp.tool(annotations=_mut(destructive=False, idempotent=False))
    @exact_errors
    async def add_wall(
        id: Annotated[str, Field(min_length=1, description="new wall id, unique")],
        axis: Annotated[list[tuple[Mm, Mm]], Field(min_length=2, description="axis polyline [[x, y], ...], mm")],
        thickness: Annotated[float, Field(gt=0, le=2_000, description="mm")],
        ctx: Context,
        justification: Annotated[
            Literal["center", "left", "right"],
            Field(description="side of the axis the wall lies on, from its first point"),
        ] = "center",
        material: Annotated[str, Field(description="record material, e.g. brick, gypsum_board")] = "brick",
        closed: Annotated[bool, Field(description="close the axis into a loop")] = False,
        height: Annotated[float | None, Field(gt=0, le=10_000, description="mm; default the storey height")] = None,
        storey: StoreyName = None,
    ) -> dict[str, Any]:
        """Adds a wall to the house and rebuilds the walls (T junctions and mitres resolved), one undo step."""
        params: dict[str, Any] = {
            "id": id,
            "axis": [list(p) for p in axis],
            "thickness": thickness,
            "justification": justification,
            "material": material,
            "closed": closed,
        }
        if height is not None:
            params["height"] = height
        return await b.mutate("add_wall", "add_wall", with_storey(params, storey), ctx)

    @mcp.tool(annotations=_mut(destructive=False, idempotent=False))
    @exact_errors
    async def add_opening(
        id: Annotated[str, Field(min_length=1, description="new opening id, unique")],
        wall: Annotated[str, Field(min_length=1, description="host wall id")],
        opening_kind: Annotated[Literal["door", "window"], Field(description="door or window")],
        offset: Annotated[
            float, Field(ge=0, description="mm along the host axis from its first point to the near jamb")
        ],
        width: Annotated[float, Field(gt=0, description="mm")],
        ctx: Context,
        sill: Annotated[
            float | None, Field(ge=0, description="mm above the floor; null is 0 for doors, 900 for windows")
        ] = None,
        height: Annotated[float | None, Field(gt=0, description="mm; null is 2100 for doors, 1200 for windows")] = None,
        swing: Annotated[Literal["in", "out"], Field(description="in opens to the left of the host axis")] = "in",
        hand: Annotated[Literal["left", "right"], Field(description="hinge jamb seen from the swing side")] = "left",
        tag: Annotated[str | None, Field(description="component name, default the id")] = None,
        storey: StoreyName = None,
    ) -> dict[str, Any]:
        """Cuts a new door or window into a wall and places its component, one undo step."""
        params = {
            "id": id,
            "wall": wall,
            "opening_kind": opening_kind,
            "offset": offset,
            "width": width,
            "sill": sill,
            "height": height,
            "swing": swing,
            "hand": hand,
            "tag": tag,
        }
        return await b.mutate("add_opening", "add_opening", with_storey(params, storey), ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def move_opening(
        id: Annotated[str, Field(min_length=1, description="opening id, e.g. W2")],
        offset: Annotated[float, Field(ge=0, description="new mm along the host axis to the near jamb")],
        ctx: Context,
        storey: StoreyName = None,
    ) -> dict[str, Any]:
        """Moves a door or window along its wall: the hole is rebuilt and the component follows."""
        return await b.mutate("move_opening", "move_opening", with_storey({"id": id, "offset": offset}, storey), ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def set_wall_height(
        id: Annotated[str, Field(min_length=1, description="wall id")],
        height: Annotated[float, Field(gt=0, le=10_000, description="new wall height, mm")],
        ctx: Context,
        storey: StoreyName = None,
    ) -> dict[str, Any]:
        """Changes one wall's height and rebuilds the walls; openings must still fit under it."""
        return await b.mutate(
            "set_wall_height", "set_wall_height", with_storey({"id": id, "height": height}, storey), ctx
        )

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def add_slab(
        ctx: Context,
        thickness: Annotated[
            float, Field(gt=0, le=2_000, description="mm; the top stays at z 0")
        ] = cfg.slab_thickness_mm,
        outline: Annotated[
            Ring | None,
            Field(description="[[x, y] or [x, y, bulge], ...] mm; default the exterior wall's outer face"),
        ] = None,
        storey: StoreyName = None,
        id: Annotated[str | None, Field(min_length=1, description="slab id: a slab record next to the others")] = None,
        holes: Annotated[list[Ring] | None, Field(description="rings cut through the slab, mm")] = None,
        top_offset: TopOffset = None,
        material: Annotated[str | None, Field(min_length=1, description="default MAT_piso_porcelanato")] = None,
        edge_band: Annotated[EdgeBand | None, Field(description="downstand band on the outer edge, mm")] = None,
    ) -> dict[str, Any]:
        """Builds (or replaces) a storey's floor slab (N00_losa, N01_losa...) on tag Losas, with the wells of
        the stairs that come up from the storey below. With an id it adds (or replaces) that slab record."""
        fields = slab_fields(
            outline=outline, id=id, holes=holes, top_offset=top_offset, material=material, edge_band=edge_band
        )
        return await b.mutate("add_slab", "add_slab", with_storey({"thickness": thickness, **fields}, storey), ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def set_slab(
        id: Annotated[str, Field(min_length=1, description="slab id")],
        ctx: Context,
        outline: Annotated[Ring | None, Field(description="new outline [[x, y] or [x, y, bulge], ...], mm")] = None,
        holes: Annotated[list[Ring] | None, Field(description="new holes (replace the old ones); [] for none")] = None,
        thickness: Annotated[float | None, Field(gt=0, le=2_000, description="mm")] = None,
        top_offset: TopOffset = None,
        material: Annotated[str | None, Field(min_length=1, description="a Plomada material")] = None,
        edge_band: Annotated[
            EdgeBand | Literal[False] | None, Field(description="downstand band on the outer edge; false removes it")
        ] = None,
        storey: StoreyName = None,
    ) -> dict[str, Any]:
        """Changes one slab record (only the fields given) and rebuilds it, one undo step."""
        fields = slab_fields(
            outline=outline,
            holes=holes,
            thickness=thickness,
            top_offset=top_offset,
            material=material,
            edge_band=edge_band,
        )
        params = {"id": id, **fields}
        return await b.mutate("set_slab", "set_slab", with_storey(params, storey), ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def add_roof(
        ctx: Context,
        kind: Annotated[
            Literal["flat", "gable", "hip"],
            Field(description="gable needs a rectangular footprint; hip takes any outline (L, T, U...)"),
        ] = "flat",
        overhang: Annotated[float, Field(ge=0, le=3_000, description="mm past the outer face")] = cfg.overhang_mm,
        thickness: Annotated[float, Field(gt=0, le=2_000, description="mm")] = cfg.roof_thickness_mm,
        pitch: Annotated[float, Field(gt=0, lt=75, description="gable or hip slope, degrees")] = cfg.gable_pitch_deg,
        storey: StoreyName = None,
    ) -> dict[str, Any]:
        """Builds (or replaces) a storey's roof (N00_techo...): a flat slab on the wall tops, a gable with its
        ridge along the longer side, or a hip roof with one slope per eave (ridges, hips and valleys)."""
        params = {"kind": kind, "overhang": overhang, "thickness": thickness, "pitch": pitch}
        return await b.mutate("add_roof", "add_roof", with_storey(params, storey), ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def add_terrain(
        ctx: Context,
        margin: Annotated[float, Field(gt=0, le=200_000, description="mm of ground around the buildings")] = 6000.0,
        thickness: Annotated[float, Field(gt=0, le=5_000, description="mm, terrain slab")] = 200.0,
        material: Annotated[str, Field(min_length=1, description="a Plomada material")] = "MAT_cesped",
    ) -> dict[str, Any]:
        """Builds (or replaces) the ground, Terreno on tag Entorno: a lawn slab around everything Plomada
        built, its top at the underside of the ground-floor slab, with a hole under each building."""
        params = {"margin": margin, "thickness": thickness, "material": material}
        return await b.mutate("add_terrain", "add_terrain", params, ctx)

    @mcp.tool(annotations=_mut(destructive=False, idempotent=True))
    @exact_errors
    async def convert_version(
        path: Annotated[str, Field(min_length=1, description="the .skp to convert (it is not modified)")],
        version: Annotated[str, Field(description="target: a year 2021..2026 or a build like 23.0.419")],
        out_path: Annotated[
            str | None, Field(description="where to write; default <name>_<year>.skp beside it")
        ] = None,
    ) -> dict[str, Any]:
        """0.7: stamps a .skp as saved by another SketchUp of the 2021+ family, so an older 2021+ SketchUp opens
        it as its own: the header and meta.dat version, and for a target before 2025 the 2025 PBR material data
        removed. 2020 and older use another format and are refused. Works with SketchUp closed. Also in
        SketchUp: Extensions > Plomada > Convert file version..."""
        try:
            build = target_build(version)
            dst = out_path or str(Path(path).with_name(f"{Path(path).stem}_{2000 + int(build.split('.')[0])}.skp"))
            return await asyncio.to_thread(convert, path, dst, version)
        except (SkpVersionError, OSError) as exc:
            raise ToolError(f"convert_version refused its input (-32004): {exc}. Fix it and call again.") from None

    @mcp.tool(annotations=_mut(destructive=True, idempotent=False))
    @exact_errors
    async def stack_storeys(
        ctx: Context,
        storeys: Annotated[
            list[StackStorey],
            Field(min_length=1, description="every floor to stack: its name, the elevation of its floor (mm), copies"),
        ],
        reference: Annotated[
            str, Field(pattern=STOREY_PATTERN, description="the floor the others are aligned to (its plan stays put)")
        ],
        align: Annotated[
            Literal["columns", "none"],
            Field(description="columns: each floor moved in plan so its column centres land on the reference's"),
        ] = "columns",
        site_storey: Annotated[
            str | None,
            Field(description="the ground floor: the only one that keeps the site's trees, palms and shrubs"),
        ] = None,
        hide_underlays: Annotated[bool, Field(description="hide tag Referencia_CAD afterwards")] = True,
    ) -> dict[str, Any]:
        """0.7: floors built side by side (each where an architect's sheet draws it, at elevation 0) become one
        building: each floor moves in plan so its columns land on the reference floor's columns, and up to its
        elevation; `copies` repeat a typical floor (N09-13 -> N10..N13). The site's trees and shrubs stay only on
        site_storey. Work on a copy of the side-by-side model (save_model(path=...) first)."""
        offsets: dict[str, dict[str, Any]] = {}
        if align == "columns":
            ref = await b.read("stack_storeys", "get_plan", {"storey": reference})
            ref_c = centres(ref.get("columns", []))
            if not ref_c:
                raise ToolError(f"stack_storeys refused its input (-32004): reference {reference} has no columns")
            for s in storeys:
                plan = ref if s.name == reference else await b.read("stack_storeys", "get_plan", {"storey": s.name})
                (dx, dy), n = align_offset(centres(plan.get("columns", [])), ref_c)
                offsets[s.name] = {"dx": dx, "dy": dy, "matched_columns": n}
        moves = []
        for s in storeys:
            o = offsets.get(s.name, {"dx": 0.0, "dy": 0.0})
            moves.append(
                {
                    "storey": s.name,
                    "dx": o["dx"],
                    "dy": o["dy"],
                    "elevation": s.elevation,
                    "copies": [c.model_dump() for c in s.copies],
                }
            )
        params = {"moves": moves, "site_storey": site_storey, "hide_underlays": hide_underlays}
        result = await b.mutate("stack_storeys", "stack_storeys", params, ctx, deadline_ms=600_000)
        if isinstance(result, dict):
            result["offsets"] = offsets
        return result

    @mcp.tool(annotations=_mut(destructive=False, idempotent=True))
    @exact_errors
    async def save_model(
        path: Annotated[
            str | None, Field(description="a .skp path to save as; default the model's own file (it must have one)")
        ] = None,
        purge: Annotated[bool, Field(description="purge unused components, materials, styles and tags first")] = True,
    ) -> dict[str, Any]:
        """0.7: saves the model without any dialog: purges what is unused first (SketchUp 2025 otherwise asks
        "Purge Unused?" and the modal blocks Plomada), and saves outside any undo operation. Use it instead of
        execute_ruby; File > Save dialogs freeze the bridge."""
        params: dict[str, Any] = {"purge": purge}
        if path is not None:
            params["path"] = path
        await b.read("save_model", "save_model", params)
        for _ in range(60):  # the save runs on SketchUp's next idle tick
            await asyncio.sleep(0.5)
            info = await b.read("save_model", "model_info", {})
            if isinstance(info, dict) and not info.get("modified", True):
                return {"saved": True, "path": info.get("path"), "purged": purge}
        raise ToolError("save_model: SketchUp did not finish saving in 30 s; check for a dialog in SketchUp")

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def add_underlay(
        ctx: Context,
        dxf_path: Annotated[str, Field(min_length=1, description="the DXF or DWG to lay flat under the model")],
        name: Annotated[
            str, Field(pattern=STOREY_PATTERN, description="the underlay's name; the group is <name>_calco")
        ] = "N00",
        region: Annotated[
            tuple[float, float, float, float] | None,
            Field(description="[xmin, ymin, xmax, ymax] in drawing units: only the entities whose centre is inside"),
        ] = None,
        units: Annotated[
            Literal["auto", "mm", "cm", "dm", "m", "in", "ft"],
            Field(description="drawing units; auto reads $INSUNITS (mm when it is missing)"),
        ] = "auto",
        skip_layers: Annotated[
            list[str] | None,
            Field(description="layers left out, case-insensitive, * wildcards (e.g. ['*EJES*', '*COTA*'])"),
        ] = None,
        z: Annotated[float, Field(ge=-100_000, le=100_000, description="mm: height of the lines")] = 5.0,
        offset: Annotated[tuple[float, float] | None, Field(description="[dx, dy] mm added to every point")] = None,
    ) -> dict[str, Any]:
        """0.7: lays the CAD drawing itself flat in the model, as edges in group <name>_calco on tag
        Referencia_CAD (blocks exploded, curves flattened, hatches as their boundaries), so the 3D stands on its
        2D plan the way an architect works. Replaces an underlay of the same name. Hide it with the tag."""
        try:
            region = check_region(region)
        except ValueError as exc:
            raise ToolError(f"add_underlay refused its input (-32004): {exc}. Fix it and call again.") from None

        def read() -> tuple[list[list[float]], dict[str, int], float]:
            doc = load_drawing(Path(dxf_path))
            if units == "auto":
                from .infer import INSUNITS

                unit = INSUNITS.get(int(doc.header.get("$INSUNITS", 0) or 0), "mm")
            else:
                unit = units
            k = UNIT_MM[unit]
            ents = [e for e in doc.modelspace() if in_region(e, region)]
            segs, per_layer = underlay_segments(ents, k, skip_layers)
            if offset is not None:
                segs = [[a + offset[0], b + offset[1], c + offset[0], d + offset[1]] for a, b, c, d in segs]
            return segs, dict(per_layer.most_common()), k

        try:
            segs, per_layer, k = await asyncio.to_thread(read)
        except (DxfPlanError, OSError) as exc:
            raise ToolError(f"add_underlay refused its input (-32004): {exc}. Fix it and call again.") from None
        if not segs:
            raise ToolError(
                "add_underlay refused its input (-32004): no linework in the drawing (or in the region, or every "
                "layer skipped). Fix it and call again."
            )
        params = {"name": name, "z": z, "segments": segs}
        result = await b.mutate("add_underlay", "add_underlay", params, ctx, deadline_ms=300_000)
        if isinstance(result, dict):
            result["layers"] = per_layer
            result["scale_to_mm"] = k
        return result

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def set_material(
        target: Annotated[str, Field(min_length=1, description="wall id, opening id, group name or tag name")],
        material: Annotated[str, Field(min_length=1, description="e.g. MAT_ladrillo, MAT_hormigon, MAT_madera")],
        ctx: Context,
        storey: StoreyName = None,
    ) -> dict[str, Any]:
        """Paints a wall (kept across rebuilds), an opening, a group, or everything on a tag."""
        params = with_storey({"target": target, "material": material}, storey)
        return await b.mutate("set_material", "set_material", params, ctx)

    # --- scenes and exports -----------------------------------------------------------------

    @mcp.tool(annotations=_mut(destructive=True, idempotent=False))  # open=true launches the app on every call
    @exact_errors
    async def write_plan_dxf(
        plan: Annotated[PlanInput, Field(description="the plan build_plan takes, in mm")],
        path: Annotated[
            str,
            Field(
                min_length=5, pattern=r"(?i)\.(dxf|dwg)$", description="output .dxf or .dwg file; its folder is created"
            ),
        ],
        storey: Annotated[str, Field(pattern=STOREY_PATTERN, description="storey name, e.g. N00, N01, SS")] = "N00",
        storey_height: Annotated[float, Field(gt=0, le=10_000, description="storey height, mm")] = cfg.storey_height_mm,
        elevation: Annotated[
            float | None,
            Field(ge=ELEVATION_MIN_MM, le=ELEVATION_MAX_MM, description="mm of this storey's floor; default stacked"),
        ] = None,
        style: Annotated[
            Literal["drawing", "records", "layers"],
            Field(
                description="drawing: an architectural drawing (faces cut at openings, poché, door swings, window "
                "lines, room areas, stairs) over the data; records: the 0.5 output; layers: the PLOMADA-* layer "
                "standard with no XDATA, returning lost: what it cannot carry"
            ),
        ] = "drawing",
        format: Annotated[
            Literal["dxf", "dwg"], Field(description="dwg converts through the ODA File Converter or LibreDWG")
        ] = "dxf",
        open: Annotated[bool, Field(description="open the written file with the OS default app (AutoCAD)")] = False,
    ) -> dict[str, Any]:
        """Writes the plan as a millimetre DXF or DWG for AutoCAD: wall axes with real arcs, slabs, columns,
        railings and the other records on PLOMADA-* layers, openings, rooms and stairs as AutoCAD MCP Pro
        records, furniture and site blocks, and (style drawing) the architectural documentation on A-* layers.
        build_from_autocad reads it back exactly. With open it lands in AutoCAD without any AutoCAD MCP.
        Writes the file only; SketchUp is not involved."""
        target = Path(path)
        if target.suffix.lower() != f".{format}":
            raise ToolError(
                f"write_plan_dxf refused its input (-32004): path ends in {target.suffix} but format is {format}. "
                "Fix it and call again."
            )
        raw = {**plan.model_dump(), "storey": {"name": storey, "height": storey_height, "elevation": elevation}}
        try:
            checked = Plan.model_validate(raw)
        except ValidationError as exc:
            raise ToolError(
                f"write_plan_dxf refused its input (-32004): {describe_error(exc, 'plan')}. Fix it and call again."
            ) from None

        def write() -> dict[str, Any]:
            if format == "dxf":
                return write_plan(checked, target, style)
            tmp = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))
            try:
                out = write_plan(checked, tmp / (target.stem + ".dxf"), style)
                out["path"] = str(to_dwg(Path(out["path"]), target))
                return out
            finally:
                shutil.rmtree(tmp, ignore_errors=True)

        try:
            out = await asyncio.to_thread(write)
        except OSError as exc:
            raise ToolError(f"write_plan_dxf could not write {path}: {exc.strerror or exc}") from None
        except DxfPlanError as exc:
            raise ToolError(f"write_plan_dxf could not write {path}: {exc}") from None
        out["format"] = format
        if open:
            try:
                open_file(Path(out["path"]))
            except OSError as exc:
                raise ToolError(f"write_plan_dxf wrote {out['path']} but could not open it: {exc}") from None
            out["opened"] = True
        return out

    @mcp.tool(annotations=READ, structured_output=False)
    @exact_errors
    async def preview_plan(
        plan: Annotated[PlanInput | None, Field(description="a plan to draw, as write_plan_dxf draws it")] = None,
        dxf_path: Annotated[str | None, Field(min_length=1, description="or a .dxf / .dwg to draw as it plots")] = None,
        width: Annotated[int, Field(ge=320, le=4096, description="image width, px")] = 1600,
    ) -> list[Any]:
        """A PNG of a plan or a drawing without SketchUp or AutoCAD: a plan is drawn as write_plan_dxf's drawing
        style draws it (wall faces and poché, doors, windows, rooms, stairs), a DXF or DWG as it plots (layers
        that do not plot, are off or frozen are left out). Black on white, shrunk until under 350 KB. Returns
        the image and its file path in %TEMP%."""
        if (plan is None) == (dxf_path is None):
            raise ToolError("preview_plan refused its input (-32004): give plan or dxf_path, one of them. Fix it.")
        checked: Plan | None = None
        if plan is not None:
            try:
                checked = Plan.model_validate(plan.model_dump())
            except ValidationError as exc:
                raise ToolError(
                    f"preview_plan refused its input (-32004): {describe_error(exc, 'plan')}. Fix it and call again."
                ) from None

        def draw() -> tuple[bytes, int, int, str]:
            if checked is not None:
                return (*render(build_doc(checked, "drawing")[0], width), "plan")
            src = Path(dxf_path or "")
            if not src.is_file():
                raise DxfPlanError(f"dxf_path {str(src)!r} is not a file")
            return (*render(load_drawing(src), width), src.stem)

        try:
            png, w, h, stem = await asyncio.to_thread(draw)
        except (DxfPlanError, PreviewError) as exc:
            raise ToolError(f"preview_plan refused its input (-32004): {exc}. Fix it and call again.") from None
        path = save(png, stem)
        return [Image(data=png, format="png"), {"path": str(path), "width": w, "height": h, "bytes": len(png)}]

    @mcp.tool(annotations=READ)
    @exact_errors
    async def revit_batches(
        plan: Annotated[PlanInput | None, Field(description="one storey's plan, mm")] = None,
        dxf_path: Annotated[str | None, Field(min_length=1, description="or one storey's .dxf / .dwg")] = None,
        storeys: Annotated[
            list[RevitStoreyInput] | None,
            Field(min_length=1, description="or several storeys in build order, each a plan or a dxf_path"),
        ] = None,
        storey: Annotated[
            str | None, Field(pattern=STOREY_PATTERN, description="name of the single storey; default its own or N00")
        ] = None,
        storey_height: Annotated[
            float | None, Field(gt=0, le=10_000, description="storey and wall height, mm; default the plan's or 2800")
        ] = None,
        elevation: Annotated[
            float | None,
            Field(ge=ELEVATION_MIN_MM, le=ELEVATION_MAX_MM, description="mm of the single storey's floor; default 0"),
        ] = None,
        roof: Annotated[
            Literal["flat", "gable", "hip", "none"],
            Field(description="roof of the top storey; gable needs a rectangular footprint"),
        ] = "flat",
        overhang: Annotated[float, Field(ge=0, le=3_000, description="roof overhang past the outer face, mm")] = (
            cfg.overhang_mm
        ),
        pitch: Annotated[float, Field(gt=0, lt=75, description="gable or hip slope, degrees")] = cfg.gable_pitch_deg,
        slab: Annotated[bool, Field(description="a floor under each exterior wall where the plan has no slabs")] = True,
        units: UnitsChoice = "auto",
        template: Annotated[
            str, Field(min_length=1, description="the .rte; a bare name is looked up in Revit's Templates folder")
        ] = "Default_M_ESP.rte",
        revit_year: Annotated[int, Field(ge=2023, le=2027, description="the Revit the project is made in")] = 2027,
        rvt_path: Annotated[
            str | None, Field(min_length=1, description="absolute path of the new .rvt; default an $input placeholder")
        ] = None,
        export_dir: Annotated[
            str | None,
            Field(min_length=1, description="absolute folder for the exports; default an $input placeholder"),
        ] = None,
        exports: Annotated[
            list[Literal["dwg", "ifc", "fbx"]], Field(description="files the last stage exports; [] for none")
        ] = ["dwg", "ifc", "fbx"],  # noqa: B006 - pydantic copies defaults
        stair_railings: Annotated[bool, Field(description="a railing on each stair, both sides")] = True,
        family_paths: Annotated[
            dict[Literal["door", "window", "column_round", "column_rect"], str] | None,
            Field(description="absolute .rfa loaded when the template has no family of that kind"),
        ] = None,
    ) -> dict[str, Any]:
        """Compiles a plan (one storey) or storeys into the ordered calls that rebuild it natively in Revit with
        the Horizun Revit MCP (schemas of Horizun 3.0.6): document, levels, wall and floor types, walls (one per
        segment, arcs as curved walls), door and window types, openings, floors, roof, rooms, stairs, railings,
        columns, curtain walls, verification and DWG / IFC / FBX exports. Ids made by an earlier call appear as
        {"$ref": name}, bound by that call's binds. Also returns not_mapped (what has no native Revit element and
        how to resolve it), assumptions to confirm in Revit and warnings. Reads the files only; neither SketchUp
        nor Revit is involved, and nothing is sent to Horizun."""
        given = sum(x is not None for x in (plan, dxf_path, storeys))
        if given != 1:
            raise ToolError(
                "revit_batches refused its input (-32004): give plan, dxf_path or storeys, one of them. Fix it."
            )
        items = storeys or [RevitStoreyInput(plan=plan, dxf_path=dxf_path, name=storey, elevation=elevation)]

        def load() -> list[RevitStorey]:
            out: list[RevitStorey] = []
            for i, item in enumerate(items):
                where = "plan" if storeys is None else f"storeys[{i}]"
                height = item.height or storey_height
                if (item.plan is None) == (item.dxf_path is None):
                    raise DxfPlanError(f"{where} takes plan or dxf_path, one of them")
                if item.plan is not None:
                    try:
                        checked = Plan.model_validate(item.plan.model_dump())
                    except ValidationError as exc:
                        root = where if storeys is None else f"{where}.plan"
                        raise DxfPlanError(describe_error(exc, root)) from None
                else:
                    checked = read_plan(item.dxf_path or "", height, units).plan
                out.append(RevitStorey(checked, item.name, height, item.elevation))
            return out

        try:
            specs = await asyncio.to_thread(load)
            return plan_to_revit(
                specs,
                template=template,
                horizun_version=HORIZUN_SCHEMA_VERSION,
                revit_year=revit_year,
                roof=roof,
                overhang=overhang,
                pitch=pitch,
                slab=slab,
                rvt_path=rvt_path,
                export_dir=export_dir,
                exports=exports,
                stair_railings=stair_railings,
                family_paths=family_paths,
            )
        except (DxfPlanError, ValueError) as exc:
            raise ToolError(f"revit_batches refused its input (-32004): {exc}. Fix it and call again.") from None

    @mcp.tool(annotations=_mut(destructive=False, idempotent=True))
    @exact_errors
    async def create_scene(
        name: Annotated[str, Field(min_length=1, description="scene name")],
        eye: Annotated[tuple[Mm, Mm], Field(description="[x, y] of the camera, mm")],
        target: Annotated[tuple[Mm, Mm, Mm], Field(description="[x, y, z] the camera looks at, mm")],
        ctx: Context,
        eye_height: Annotated[
            float, Field(ge=-10_000, le=100_000, description="camera height, mm")
        ] = cfg.eye_height_mm,
        fov: Annotated[float, Field(gt=0, lt=180, description="field of view, degrees")] = cfg.fov_deg,
        two_point: Annotated[bool, Field(description="keep the camera level so verticals stay vertical")] = True,
        style: Annotated[Literal["shaded", "hidden_line", "lines_only"], Field(description=STYLE_HELP)] = "shaded",
    ) -> dict[str, Any]:
        """Creates (or updates) a scene with an eye-height camera; with two_point the target is levelled to
        the eye so verticals stay vertical."""
        params = {
            "name": name,
            "eye": list(eye),
            "target": list(target),
            "eye_height": eye_height,
            "fov": fov,
            "two_point": two_point,
            "style": style,
        }
        return await b.mutate("create_scene", "create_scene", params, ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def auto_scenes(
        ctx: Context,
        interior: Annotated[bool, Field(description="one scene per room, from a corner at eye height")] = True,
        exterior: Annotated[bool, Field(description="four eye-level corner views and one aerial")] = True,
        storey: Annotated[
            str | None, Field(pattern=STOREY_PATTERN, description="rooms of this storey only; default every storey")
        ] = None,
        style: Annotated[Literal["shaded", "hidden_line", "lines_only"], Field(description=STYLE_HELP)] = "shaded",
        interior_fov: Annotated[float, Field(gt=0, le=120, description="room cameras, vertical degrees")] = 60.0,
        exterior_fov: Annotated[float, Field(gt=0, le=120, description="exterior cameras, vertical degrees")] = 40.0,
        replace: Annotated[bool, Field(description="first erase the scenes an earlier auto_scenes made")] = True,
    ) -> dict[str, Any]:
        """Creates the scenes for rendering without coordinates: I_<storey>_<room> inside every room
        (two-point, from the corner with the longest view across), E1_suroeste..E4_noroeste at eye level
        around the building, and A_aerea. Then export_scene_images renders them all."""
        params: dict[str, Any] = {
            "interior": interior,
            "exterior": exterior,
            "style": style,
            "interior_fov": interior_fov,
            "exterior_fov": exterior_fov,
            "replace": replace,
        }
        return await b.mutate("auto_scenes", "auto_scenes", with_storey(params, storey), ctx)

    @mcp.tool(annotations=_mut(destructive=False, idempotent=True))
    @exact_errors
    async def axonometric_scenes(
        ctx: Context,
        cut_height: Annotated[
            float, Field(gt=0, le=10_000, description="mm above each floor where its scene is cut")
        ] = 1200.0,
        style: Annotated[Literal["shaded", "hidden_line", "lines_only"], Field(description=STYLE_HELP)] = "shaded",
    ) -> dict[str, Any]:
        """Creates parallel 45-degree scenes framed on the building: AX_general, and AX_<storey> cut
        cut_height above each floor with its own section plane, roof and storeys above removed. They render
        with export_scene_images like any scene (for AI images too); recreating them replaces their cuts."""
        params = {"cut_height": cut_height, "style": style}
        return await b.mutate("axonometric_scenes", "axonometric_scenes", params, ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def export_scene_images(
        dir: Annotated[str, Field(min_length=1, description="folder for the images (created if missing)")],
        ctx: Context,
        width: Annotated[int, Field(ge=64, le=8192, description="px")] = cfg.export_width,
        height: Annotated[int, Field(ge=64, le=8192, description="px")] = cfg.export_height,
        style: Annotated[
            Literal["shaded", "hidden_line", "lines_only"] | None,
            Field(description="override every scene's style; " + STYLE_HELP),
        ] = None,
        format: Annotated[Literal["png", "jpg"], Field(description="image format")] = "png",
        soft_objects: Annotated[
            Literal["keep", "hide", "massing"],
            Field(
                description="library cars, trees and plants: keep; hide them; or massing, a box (an ellipsoid for "
                "plants) in their place, so an AI pass keeps where they stand but draws them real instead of "
                "copying the low-poly models"
            ),
        ] = "keep",
    ) -> dict[str, Any]:
        """Writes one image per scene (antialiased) and restores the camera afterwards."""
        params: dict[str, Any] = {"dir": dir, "width": width, "height": height, "format": format}
        if style is not None:
            params["style"] = style
        if soft_objects != "keep":
            params["soft_objects"] = soft_objects
        return await b.mutate("export_scene_images", "export_scene_images", params, ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def export_drawings(
        dir: Annotated[str, Field(min_length=1, description="folder for the images (created if missing)")],
        ctx: Context,
        views: Annotated[
            list[Literal["plans", "elevations", "sections", "axonometrics"]] | None,
            Field(description="which drawings; default all four kinds"),
        ] = None,
        styles: Annotated[
            list[Literal["render", "line"]] | None,
            Field(description="render: textured; line: black hidden-line drawing on white; default both"),
        ] = None,
        px_per_m: Annotated[
            float, Field(ge=20, le=400, description="pixels per metre, shared by every plan, elevation and section")
        ] = 110.0,
        cut_height: Annotated[
            float, Field(gt=0, le=10_000, description="mm above each floor where plans are cut")
        ] = 1200.0,
        sections: Annotated[
            list[DrawingSection] | None,
            Field(
                description="section cuts; default A-A across x and B-B across y through the middle of the buildings"
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Writes the 2D drawings of the model as PNG images, every orthographic one at the same scale:
        a plan cut per storey plus one of the whole plot (planta_N00, planta_lote), the four elevations with
        trees and cars hidden (elevacion_sur...), the sections (corte_AA...) and two axonometrics, one cut
        below the roof. Each comes as <name>_render.png and <name>_linea.png. Camera, render settings, hidden
        entities and section planes are restored afterwards; nothing in the model changes."""
        params: dict[str, Any] = {"dir": dir, "px_per_m": px_per_m, "cut_height": cut_height}
        if views is not None:
            params["views"] = views
        if styles is not None:
            params["styles"] = styles
        if sections is not None:
            params["sections"] = [s.model_dump() for s in sections]
        return await b.mutate("export_drawings", "export_drawings", params, ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def export_model(
        path: Annotated[str, Field(min_length=1, description="output file; the extension follows format")],
        format: Annotated[
            Literal["skp", "fbx", "obj"],
            Field(description="obj for Blender; skp needs a model saved at least once"),
        ],
        ctx: Context,
    ) -> dict[str, Any]:
        """Exports the model; a false return from SketchUp's exporter is reported as an error naming the format.
        For Blender use obj (one-sided, triangulated, materials by name): SketchUp writes FBX as ASCII, which
        Blender's FBX importer refuses."""
        return await b.mutate("export_model", "export_model", {"path": path, "format": format}, ctx)

    @mcp.tool(annotations=_mut(destructive=False, idempotent=True))
    @exact_errors
    async def library_prepare(
        ctx: Context,
        keys: Annotated[
            list[str] | None,
            Field(
                min_length=1, description="map keys to prepare, e.g. ['sofa_3_seat', 'car_sedan']; default every src"
            ),
        ] = None,
        force: Annotated[
            bool, Field(description="convert again even when the cached .skp is newer than the source")
        ] = False,
        library: Annotated[
            str | None, Field(min_length=1, description="folder holding mapa_componentes.json; default PLOMADA_LIBRARY")
        ] = None,
        deadline_ms: DeadlineMs = 600_000,
    ) -> dict[str, Any]:
        """Converts the library's non-SketchUp models to .skp: every map entry with "src" (.glb, .gltf, .dae,
        .stl; a .gltf is packed into a .glb first) is imported, normalised ("drop" leaves out named nodes such as
        a ground plane, "up" stands a model lying down, "src_scale" fixes the unit, "front" turns it to face -y,
        the centre of its bottom goes on the origin, materials are prefixed lib_<file>_) and saved as the cached
        .skp ("skp", default next to the source) that builds load. .obj and .fbx have no SketchUp importer:
        convert them to .glb. Leaves the open model as it was and adds no
        undo step. Returns per entry: status (converted, cached, failed, missing_src), faces, size_mm,
        materials, textures and any warning about its size."""
        lib = library or library_path
        if lib is None:
            raise ToolError(
                "library_prepare has no component library: set PLOMADA_LIBRARY or put mapa_componentes.json in "
                "C:\\mcp\\biblioteca, or pass library"
            )
        if not (Path(lib) / "mapa_componentes.json").is_file():
            raise ToolError(f"library_prepare refused its input (-32004): no mapa_componentes.json in {lib}")
        params: dict[str, Any] = {"library": str(lib), "force": force}
        if keys is not None:
            params["keys"] = keys
        return await b.mutate("library_prepare", "library_prepare", params, ctx, deadline_ms)

    # --- housekeeping -----------------------------------------------------------------------

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def reset_plomada(ctx: Context) -> dict[str, Any]:
        """Erases every group, component and scene Plomada made (those carrying a plomada attribute); leaves
        everything else. Never opens a new file."""
        return await b.mutate("reset_plomada", "reset_plomada", {}, ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=False))
    @exact_errors
    async def undo(
        ctx: Context,
        steps: Annotated[int, Field(ge=1, le=10, description="undo steps; each Plomada call is one step")] = 1,
    ) -> dict[str, Any]:
        """Undoes the last steps in SketchUp (Edit > Undo)."""
        return await b.mutate("undo", "undo", {"steps": steps}, ctx)

    @mcp.tool(annotations=_mut(destructive=True, idempotent=True))
    @exact_errors
    async def job_cancel(
        job_id: Annotated[str | None, Field(description="job id from job_status; default the running job")] = None,
    ) -> dict[str, Any]:
        """Cancels a queued job, or stops the running one after its current step and reverts it."""
        params = {"job_id": job_id} if job_id else {}
        try:
            return await b.client.call("cancel", params, read_only=False, deadline_ms=10_000)
        except BridgeError as err:
            raise ToolError(describe(err, "job_cancel")) from None

    @mcp.tool(annotations=_mut(destructive=True, idempotent=False))
    @exact_errors
    async def execute_ruby(
        code: Annotated[str, Field(min_length=1, max_length=200_000, description="Ruby source to run in SketchUp")],
        ctx: Context,
    ) -> dict[str, Any]:
        """Runs Ruby inside SketchUp as one undo step, with a 10 s soft deadline and 64 KiB of captured
        output. Off unless the user enabled it in Extensions > Plomada > Settings; refuses system, exec,
        spawn, fork, backticks, %x, Thread.new, exit and Sketchup.quit."""
        return await b.mutate("execute_ruby", "execute_ruby", {"code": code}, ctx)

    return mcp


def main() -> None:
    create_server().run()
