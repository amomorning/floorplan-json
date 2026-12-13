"""FloorPlan JSON WRITER — a generated layout -> a file the floorplan-konva
editor imports (新建图纸 → 导入 JSON).

The reader (`floorplan_io.py`) rebuilds geometry from the export; this module
is the inverse. The export is parametric and the editor enforces rules ON LOAD
that a generator cannot discover from the field list alone, so every rule here
was read off the editor source and is pinned by `tests/test_floorplan_write.py`
(rationale: `references/protocol.md` §6, 写入协议).

Two layers — use whichever your generator has:

    rooms_to_plan(polys, labels=..., doors=[...])            # tiled rooms
    build_document(segments, openings=[...], rooms=[...])    # bare wall segments

and a verdict to run before handing a file over:

    check_importable(doc) -> .ok / .warnings / .report()

Coordinates
-----------
Positions are written in WORLD UNITS. A vector-only import lands on a BLANK
canvas: identity transform, 1 world unit = 1 mm, y DOWN (canvas frame),
`metadata` all zero. That is the only frame in which the editor's own area
formula (`face.area * scale**2 / 1e6`) yields m2 from the raw node numbers, so
the writer never invents a scale. `units="m"` only scales the INPUT.

Handedness
----------
`openings[].direction` (+1 / -1) is a canvas-frame side flag. The writer works
IN the canvas frame, so the editor's own formula applies verbatim: for a wall
running start -> end, `wallNormal = (-dy, dx)` and `direction = +1` puts the
leaf on the wallNormal side. Give `swing_into` (a room label) or `direction`.
"""

from __future__ import annotations

import json
import math
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import shapely
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from floorplan_io import (DEFAULT_SEGMENTS, DEFAULT_TENSION, OPENING_TYPES, ROOM_PRESETS,
                          catmull_rom, load_floorplan, polyline_length,
                          polyline_point_at_arc)

__all__ = [
    "ARC_MIN_CHORD", "ARC_STEP_DEG", "BLANK_METADATA", "DEFAULT_THICKNESS", "FaceInfo",
    "FloorplanDoc", "IDENTITY", "ImportCheck", "LABEL_COLOURS", "MAX_TENSION",
    "MIN_SEGMENTS", "MAX_SEGMENTS", "VERSION", "WALL_TYPES", "WallCurve", "WallLine",
    "arc", "build_document", "check_importable", "colour_for_label", "curve", "line",
    "label_for_colour", "rooms_to_plan", "save_floorplan",
]

Point2 = tuple[float, float]

VERSION = "1.0.0"
IDENTITY: dict[str, float] = {"a": 1.0, "b": 0.0, "c": 0.0, "d": 1.0, "e": 0.0, "f": 0.0}
BLANK_METADATA: dict[str, int] = {"imageWidth": 0, "imageHeight": 0}
NINE_TABLES = ("nodes", "walls", "openings", "columns", "rooms", "verticals",
               "furniture", "texts", "axisGrids")

WALL_TYPES = frozenset({"exterior", "interior", "curtain_wall", "railing",
                        "brick_wall", "level_change"})
# useCanvasStore.DEFAULT_*_WALL_THICKNESS (mm)
DEFAULT_THICKNESS: dict[str, float] = {"exterior": 300, "interior": 200,
                                       "curtain_wall": 100, "railing": 80,
                                       "brick_wall": 240, "level_change": 0}

# The colour IS the room class (RoomService presets). Keyword -> colour for
# generators that only know a label; colour -> label for the reverse.
LABEL_COLOURS: dict[str, str] = {v: k for k, v in ROOM_PRESETS.items()}
_LABEL_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("#8DCBEB", ("卧室", "主卧", "次卧", "卧")),
    ("#E085F2", ("客厅", "起居")),
    ("#3D58B3", ("卫生间", "浴室", "洗手间", "卫", "厕", "wc")),
    ("#46A770", ("厨房", "厨")),
    ("#D9414E", ("走廊", "过道", "玄关", "门厅", "入口", "廊")),
    ("#8585CC", ("功能房", "储藏", "杂物", "设备", "洗衣", "衣帽", "书房", "办公")),
    ("#D6FC9C", ("户外", "露台", "阳台", "庭院", "平台", "花园")),
    ("#F2DD72", ("窗户", "飘窗")),
)

# RoomService.nodeWalls keys a coordinate at round(x * 1000) / 1000: two nodes
# closer than half a key step collapse into one over there, so they must here.
_KEY_SCALE = 1000.0
_TOL = 0.0005
_MIN_LEN = 1e-3
_OPENING_HIT = 2.0        # mm: how far an opening centre may lie off its wall


def colour_for_label(label: str | None) -> str:
    """Preset colour for a room label (keyword match, else utility)."""
    text = (label or "").lower()
    for colour, keys in _LABEL_KEYWORDS:
        if any(k.lower() in text for k in keys):
            return colour
    return "#8585CC"


def label_for_colour(color: str | None) -> str:
    return ROOM_PRESETS.get(str(color or "").upper(), "房间")


def _key(x: float, y: float, k: float = 1.0) -> Point2:
    """Snap to the editor's node key (RoomService.coordKey: round(x·1000)/1000),
    scaling the input by `k` first (metres -> mm)."""
    return (round(float(x) * k * _KEY_SCALE) / _KEY_SCALE, round(float(y) * k * _KEY_SCALE) / _KEY_SCALE)


def _clean(p: Sequence[float]) -> Point2:
    x, y = float(p[0]), float(p[1])
    if not (math.isfinite(x) and math.isfinite(y)):
        raise ValueError(f"non-finite coordinate {p!r}")
    return x, y


def _uid() -> str:
    return str(uuid.uuid4())


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# ── result types ──────────────────────────────────────────────────────────

@dataclass
class FaceInfo:
    """One bounded face of the wall graph, as the editor will extract it."""
    wall_ids: frozenset[str]
    polygon: Polygon          # world units, canvas frame (y down)
    label: str | None = None  # label of the room bound to it, if any

    @property
    def area_m2(self) -> float:
        return self.polygon.area / 1e6

    def contains(self, p: Point2) -> bool:
        return self.polygon.buffer(_TOL).contains(Point(p))


@dataclass
class FloorplanDoc:
    """The nine tables + transform, plus what the editor will derive."""
    nodes: dict[str, dict] = field(default_factory=dict)
    walls: dict[str, dict] = field(default_factory=dict)
    openings: dict[str, dict] = field(default_factory=dict)
    rooms: dict[str, dict] = field(default_factory=dict)
    columns: dict[str, dict] = field(default_factory=dict)
    verticals: dict[str, dict] = field(default_factory=dict)
    furniture: dict[str, dict] = field(default_factory=dict)
    texts: dict[str, dict] = field(default_factory=dict)
    axisGrids: dict[str, dict] = field(default_factory=dict)
    faces: list[FaceInfo] = field(default_factory=list)
    exportedAt: str = ""

    def to_dict(self) -> dict[str, Any]:
        """ExportService.exportToJSON shape (key order included)."""
        out: dict[str, Any] = {"version": VERSION,
                               "exportedAt": self.exportedAt or _now()}
        for t in NINE_TABLES:
            out[t] = dict(getattr(self, t))
        out["imageTransform"] = dict(IDENTITY)
        out["metadata"] = dict(BLANK_METADATA)
        return out

    def check(self) -> "ImportCheck":
        return check_importable(self.to_dict())


@dataclass
class ImportCheck:
    """Verdict of `check_importable` — the editor's import, replicated."""
    ok: bool = True
    codes: list[str] = field(default_factory=list)        # blocking codes
    blocking: list[tuple[str, str]] = field(default_factory=list)   # (code, message)
    warnings: list[str] = field(default_factory=list)     # what the dialog would show
    # defects the editor tolerates on load but that LOSE geometry at runtime
    # (rooms that will not render, zero-length walls, coincident nodes)
    defects: list[tuple[str, str]] = field(default_factory=list)
    broken: dict[str, int] = field(default_factory=lambda: {"walls": 0, "openings": 0, "rooms": 0})
    backgroundMeta: dict[str, int] | None = None
    faces: int = 0
    face_list: list[dict] = field(default_factory=list)   # wall_ids, area_m2, label
    matched_rooms: int = 0
    unmatched_rooms: int = 0
    scale: float = 1.0

    @property
    def clean(self) -> bool:
        """Importable AND nothing the editor would silently drop or flag."""
        return self.ok and not self.defects and not self.warnings

    def report(self) -> str:
        lines = [f"import {'OK' if self.ok else 'REJECTED'}"
                 f"{'' if self.clean else ' (with issues)'}: {self.faces} faces, "
                 f"{self.matched_rooms} rooms matched, {self.unmatched_rooms} unmatched"]
        lines += [f"  [{c}] {m}" for c, m in self.blocking]
        lines += [f"  [defect] {c}: {m}" for c, m in self.defects]
        lines += [f"  [warn] {w}" for w in self.warnings]
        return "\n".join(lines)


def save_floorplan(doc: FloorplanDoc | Mapping[str, Any], path: str | Path) -> Path:
    """Write UTF-8 JSON (Chinese labels stay readable, as the editor writes)."""
    raw = doc.to_dict() if isinstance(doc, FloorplanDoc) else dict(doc)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


# ── wall primitives: straight runs and curve control polygons ──────────────
#
# The editor stores no curve geometry. A "curve wall" is an ordinary wall
# between two nodes carrying curveMode "curve"; the editor rebuilds the curve
# with a centripetal Catmull-Rom over the chain of such walls (utils/curve.ts),
# grouping walls of one (type, thickness, railingSide, curveMode) through nodes
# where exactly two of them meet, and taking tension / segments from the chain's
# first wall. So a generator's curve is written as a POLYGON OF CONTROL POINTS
# lying on the intended curve, and the writer's noding rules make every
# junction a shared node — on a curve by inserting a control point at the
# footpoint, exactly what the editor's SplitWallCommand does.

# utils/curve.ts: DEFAULT_TENSION / DEFAULT_SEGMENTS / MAX_TENSION, slider range
MAX_TENSION = 1.5
MIN_SEGMENTS, MAX_SEGMENTS = 4, 64
# Measured on the editor's own spline: max radial deviation of a Catmull-Rom
# through points on a circle ≈ 2.3e-5 · r · step². At 6° that is 0.08% of r
# (2.5 mm on r = 3 m). Uniform stepping is used on purpose: splitting a
# uniformly stepped arc at a control point leaves the deviation unchanged.
ARC_STEP_DEG = 6.0
ARC_MIN_CHORD = 40.0        # mm: smaller steps on tiny radii make sliver walls
_CURVE_HIT_CHORD = 0.06     # a point within 6% of a control chord is "on" the curve


@dataclass
class WallLine:
    """A straight wall given as an object — only needed as an explicit ring
    edge (a bare (a, b) tuple in a ring is a vertex pair, not an edge)."""
    a: Point2
    b: Point2
    type: str | None = None
    thickness: float | None = None
    railing_side: int | None = None

    def _prim(self, k: float) -> "_Prim":
        return _Prim("straight", [_key(*_clean(self.a), k), _key(*_clean(self.b), k)],
                    self.type, self.thickness, self.railing_side, None, None)


@dataclass
class WallCurve:
    """A curve wall: the control polygon the editor will smooth. Consecutive
    points become curveMode "curve" walls; tension / segments are chain-level
    parameters written on every wall (the editor reads the chain's first)."""
    points: list[Point2]
    type: str | None = None
    thickness: float | None = None
    tension: float = DEFAULT_TENSION
    segments: int = DEFAULT_SEGMENTS
    railing_side: int | None = None

    @property
    def closed(self) -> bool:
        return len(self.points) >= 3 and _key(*self.points[0]) == _key(*self.points[-1])

    @property
    def a(self) -> Point2:
        return self.points[0]

    @property
    def b(self) -> Point2:
        return self.points[-1]

    def _prim(self, k: float) -> "_Prim":
        return _Prim("curve", [_key(q[0] * k, q[1] * k) for q in self.points],
                    self.type, self.thickness, self.railing_side, self.tension, self.segments)


def line(a, b, type=None, thickness=None, *, railing_side=None) -> WallLine:
    """Explicit straight edge for a ring (see rooms_to_plan)."""
    return WallLine(_clean(a), _clean(b), type, thickness, railing_side)


def curve(points, type, thickness=None, *, tension=DEFAULT_TENSION,
          segments=DEFAULT_SEGMENTS, railing_side=None) -> WallCurve:
    """A curve through the given control points (>= 2, no repeats).

    `tension` ∈ [0, 1.5] (0 = tight polyline, 1 = standard centripetal
    Catmull-Rom, > 1 = rounder with overshoot on sharp corners); `segments` =
    samples per control edge, an integer in [4, 64].
    """
    pts = [_clean(q) for q in points]
    if len(pts) < 2:
        raise ValueError("a curve needs at least 2 control points")
    for p, q in zip(pts, pts[1:]):
        if len(pts) > 2 and math.dist(p, q) < _MIN_LEN:
            raise ValueError("consecutive control points coincide")
    if not (0.0 <= float(tension) <= MAX_TENSION):
        raise ValueError(f"tension must be within [0, {MAX_TENSION}], got {tension}")
    if isinstance(segments, bool) or not isinstance(segments, int) \
            or not MIN_SEGMENTS <= segments <= MAX_SEGMENTS:
        raise ValueError(f"segments must be an integer within [{MIN_SEGMENTS}, "
                         f"{MAX_SEGMENTS}], got {segments!r}")
    if type is not None and type not in WALL_TYPES:
        raise ValueError(f"unknown wall type {type!r}")
    return WallCurve(pts, type, thickness, float(tension), int(segments), railing_side)


def arc(center, radius, start_deg, end_deg, type=None, thickness=None, *,
        step_deg=ARC_STEP_DEG, tension=DEFAULT_TENSION, segments=DEFAULT_SEGMENTS,
        railing_side=None) -> WallCurve:
    """A circular arc as control points ON the arc.

    Angles are degrees in the canvas frame measured from +x, CLOCKWISE on
    screen (y down) — the editor's own convention for `rotation`. So
    arc(c, r, 0, 90) starts at c + (r, 0) and ends at c + (0, r), i.e. below
    the centre. end < start sweeps the other way; |end − start| = 360 gives a
    closed ring.

    Control points are spaced `step_deg` apart (default 6°: ≈ 0.08% radial
    deviation), widened on small radii so an edge never gets shorter than
    ~40 mm. An open chain's end tangent is the chord to its second point, so
    where the arc joins a straight wall tangentially the centreline kinks by
    step / 2 — use a smaller `step_deg` for smoother joints.
    """
    cx, cy = _clean(center)
    radius = float(radius)
    if not (radius > 0 and math.isfinite(radius)):
        raise ValueError(f"radius must be a positive length, got {radius!r}")
    if type is not None and type not in WALL_TYPES:
        raise ValueError(f"unknown wall type {type!r}")
    step = float(step_deg)
    if not (0 < step <= 360):
        raise ValueError(f"step_deg must be within (0, 360], got {step_deg!r}")
    sweep = float(end_deg) - float(start_deg)
    if abs(sweep) >= 360.0:
        sweep = math.copysign(360.0, sweep or 1.0)
        step = min(step, 360.0)
    # never step finer than the minimum chord: chord = 2 r sin(step / 2).
    if radius < ARC_MIN_CHORD / 2:
        step = 360.0
    else:
        step = max(step, math.degrees(2 * math.asin(min(1.0, ARC_MIN_CHORD / (2 * radius)))))
    n = max(1, int(math.floor(abs(sweep) / step + 1e-9)))
    pts = []
    for i in range(n + 1):
        ang = math.radians(float(start_deg) + sweep * i / n)
        pts.append((cx + radius * math.cos(ang), cy + radius * math.sin(ang)))
    if abs(sweep) >= 360.0:
        pts[-1] = pts[0]
    return curve(pts, type, thickness, tension=tension, segments=segments,
                 railing_side=railing_side)


@dataclass
class _Prim:
    """One wall primitive during noding: `pts` is [a, b] for a straight run
    or the control polygon for a curve."""
    kind: str                         # 'straight' | 'curve'
    pts: list[Point2]
    type: str | None
    thickness: float | None
    railing_side: int | None
    tension: float | None
    segments: int | None

    def dense(self) -> LineString:
        if self.kind == "curve" and len(self.pts) >= 3:
            closed = _key(*self.pts[0]) == _key(*self.pts[-1])
            return LineString(catmull_rom(self.pts, self.tension or DEFAULT_TENSION,
                                          self.segments or DEFAULT_SEGMENTS, closed=closed))
        return LineString(self.pts)

    def hit(self) -> float:
        """Tolerance for "a point lies on this primitive"."""
        if self.kind != "curve":
            return _TOL
        chords = [math.dist(p, q) for p, q in zip(self.pts, self.pts[1:])]
        return min(40.0, max(1.0, _CURVE_HIT_CHORD * (sum(chords) / len(chords))))


def _parse_segments(segments: Sequence, k: float) -> list[_Prim]:
    """Accept (a, b, type[, thickness]) tuples, WallLine and WallCurve objects."""
    prims: list[_Prim] = []
    for seg in segments:
        if isinstance(seg, (WallLine, WallCurve)):
            prim = seg._prim(k)
        elif isinstance(seg, (tuple, list)) and 3 <= len(seg) <= 4 and not isinstance(seg[0], WallCurve):
            a, b = _key(*_clean(seg[0]), k), _key(*_clean(seg[1]), k)
            prim = _Prim("straight", [a, b], str(seg[2]),
                         None if len(seg) < 4 or seg[3] is None else float(seg[3]), None, None, None)
        else:
            raise TypeError("a segment is (a, b, type[, thickness]) or a curve()/arc() object")
        if prim.type is None:
            raise ValueError("a standalone segment needs its wall type (it may be "
                             "omitted only for ring edges passed to rooms_to_plan)")
        if prim.type not in WALL_TYPES:
            raise ValueError(f"unknown wall type {prim.type!r}")
        if prim.thickness is None:
            prim.thickness = DEFAULT_THICKNESS[prim.type]
        if prim.railing_side is not None:
            prim.railing_side = 1 if prim.railing_side >= 0 else -1
        if prim.kind == "curve":
            if not 0.0 <= (prim.tension or DEFAULT_TENSION) <= MAX_TENSION:
                raise ValueError("curve tension out of range")
            prim.tension = prim.tension if prim.tension is not None else DEFAULT_TENSION
            prim.segments = int(prim.segments) if prim.segments else DEFAULT_SEGMENTS
            prim.pts = [_key(q[0], q[1]) for q in prim.pts]
        else:
            if prim.pts[0] == prim.pts[1] or math.dist(*prim.pts) < _MIN_LEN:
                continue                       # zero-length: the editor drops it too
        prims.append(prim)
    return prims


@dataclass
class _Run:
    """A maximal straight run of same-(type, thickness) wall between junctions."""
    pts: list[Point2]
    type: str
    thickness: float
    railing_side: int | None = None


def _project_t(a: Point2, b: Point2, p: Point2) -> float | None:
    dx, dy = b[0] - a[0], b[1] - a[1]
    l2 = dx * dx + dy * dy
    if l2 < 1e-18:
        return None
    return ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / l2


def _cross_t(a: Point2, b: Point2, c: Point2, d: Point2) -> float | None:
    """t along a->b of the proper crossing with c->d (None if parallel)."""
    d1x, d1y = b[0] - a[0], b[1] - a[1]
    d2x, d2y = d[0] - c[0], d[1] - c[1]
    den = d1x * d2y - d1y * d2x
    if abs(den) < 1e-12:
        return None
    sx, sy = c[0] - a[0], c[1] - a[1]
    t = (sx * d2y - sy * d2x) / den
    s = (sx * d1y - sy * d1x) / den
    if -1e-9 <= t <= 1 + 1e-9 and -1e-9 <= s <= 1 + 1e-9:
        return min(max(t, 0.0), 1.0)
    return None


def _collinear(a: Point2, b: Point2, c: Point2) -> bool:
    return abs((b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])) <= \
        1e-6 * max(1.0, math.dist(a, b) * math.dist(b, c))


def _node(prims: list[_Prim]) -> list[_Prim]:
    """Node every primitive against all others so that EVERY junction is a
    shared node — the editor's own structure (WallTool splits a wall another
    wall lands on; SplitWallCommand: "a split on a curve wall inserts a
    control point ON the sampled curve, and the chain keeps its curvature").

    1. a straight–straight meeting is exact (points must lie on the line to
       0.0005 mm); anything touching a CURVE uses the curve's hit tolerance,
       because the editor's sampled polyline sits a few mm off the ideal arc;
    2. an endpoint of one primitive landing in the interior of another is
       moved onto the footpoint and the other is split there;
    3. proper crossings split both;
    4. duplicates (same kind / type / thickness / side, same geometry) fuse;
    5. straight pieces re-glue through collinear degree-2 nodes (`_glue`).
    """
    prims = [p for p in prims
             if not (len(p.pts) == 2 and math.dist(*p.pts) < _MIN_LEN)]
    prims = _fuse_duplicates(prims)   # two copies of one wall must not chop each other
    prims = _absorb_sub_curves(prims)  # ... and a sub-arc must not chop its own super-arc
    if not prims:
        return []
    dense = [p.dense() for p in prims]
    ends = [(p.pts[0], p.pts[-1]) if not _is_closed(p) else (None, None) for p in prims]

    # ---- collect cut points (arc position along each primitive) ------------
    cuts: list[list[tuple[float, Point2]]] = [[] for _ in prims]
    moves: dict[tuple[int, int], Point2] = {}          # (prim, end 0|1) -> footpoint
    for i, pi in enumerate(prims):
        li, closed = dense[i], _is_closed(pi)
        my_ends = [] if closed else [li.coords[0], li.coords[-1]]
        for j, pj in enumerate(prims):
            if i == j:
                continue
            hit = max(pi.hit(), pj.hit())
            # endpoints of j lying in the interior of i
            for ej, end in enumerate(ends[j]):
                if end is None or _near_any(end, my_ends, max(hit, _TOL)):
                    continue
                if li.distance(Point(end)) <= hit:
                    s_arc = li.project(Point(end))
                    if closed or _TOL < s_arc < li.length - _TOL:
                        foot = li.interpolate(s_arc)
                        foot_xy = _key(foot.x, foot.y)   # nodes live on the editor's key grid
                        cuts[i].append((s_arc, foot_xy))
                        if not _same(end, foot_xy):
                            moves[(j, ej)] = foot_xy
            # proper crossings (interior to both)
            try:
                inter = li.intersection(dense[j])
            except shapely.errors.GEOSException:
                continue
            for g in _point_geoms(inter):
                gp = (g.x, g.y)
                s_arc, u_arc = li.project(g), dense[j].project(g)
                if _TOL < s_arc < li.length - _TOL and _TOL < u_arc < dense[j].length - _TOL:
                    if _near_any(gp, my_ends, _TOL):
                        continue
                    cuts[i].append((s_arc, gp))

    # ---- apply endpoint moves, then split ------------------------------------
    for (j, ej), foot in moves.items():
        prims[j].pts[0 if ej == 0 else -1] = foot
    out: list[_Prim] = []
    for i, p in enumerate(prims):
        cs = _dedupe_cuts(cuts[i], dense[i].length, _is_closed(p))
        out.extend(_split_prim(p, cs))
    out = _fuse_duplicates(out)
    straight = [r for r in out if r.kind == "straight"]
    curved = [r for r in out if r.kind == "curve"]
    return _glue_runs(straight, curved) + curved


def _is_closed(p: _Prim) -> bool:
    return p.kind == "curve" and len(p.pts) >= 3 and _key(*p.pts[0]) == _key(*p.pts[-1])


def _same(a: Point2, b: Point2) -> bool:
    return _key(*a) == _key(*b)


def _near_any(p: Point2, pts: Sequence[Point2], tol: float) -> bool:
    return any(math.dist(p, q) <= tol for q in pts)


def _point_geoms(g: Any) -> list[Point]:
    if g.is_empty:
        return []
    if g.geom_type == "Point":
        return [g]
    if g.geom_type in ("MultiPoint", "GeometryCollection"):
        return [x for x in g.geoms if x.geom_type == "Point"]
    return []                      # overlapping collinear runs: nothing to node


def _dedupe_cuts(cuts: list[tuple[float, Point2]], length: float, closed: bool
                 ) -> list[tuple[float, Point2]]:
    """Sort by arc, drop repeats; on an open primitive ignore cuts at its ends."""
    cuts = sorted(cuts, key=lambda c: c[0])
    out: list[tuple[float, Point2]] = []
    for s, p in cuts:
        if not closed and (s <= _TOL or s >= length - _TOL):
            continue
        if out and s - out[-1][0] <= _TOL:
            continue
        out.append((s, _key(*p)))
    if closed and len(out) == 1:
        return []                 # one cut on a closed loop does not open it
    return out


def _split_prim(p: _Prim, cuts: list[tuple[float, Point2]]) -> list[_Prim]:
    """Split one primitive at its (arc, point) cuts.

    Straight: by parameter. Curve: every cut becomes a NEW CONTROL POINT at
    the footpoint — the interpolated spline passes through it, so whatever
    lands there shares a node that lies exactly on the drawn curve (this is
    the editor's SplitWallCommand on a curve wall). On an open chain the
    chain is cut at those points; a closed ring keeps its closure and just
    gains the control points."""
    if not cuts:
        return [p]

    def copy(pts: list[Point2]) -> _Prim:
        return _Prim(p.kind, pts, p.type, p.thickness, p.railing_side, p.tension, p.segments)

    if p.kind == "straight":
        a, b = p.pts
        chain = [a] + [c[1] for c in cuts] + [b]
        return [copy([q, r]) for q, r in zip(chain, chain[1:]) if math.dist(q, r) >= _MIN_LEN]

    ctrl = _insert_control_points(p, cuts)             # cuts are inside as points
    cut_keys = {_key(*c[1]) for c in cuts}
    if _is_closed(p):
        # a ring cut at n >= 2 points opens into n arcs, each running from
        # one cut to the next (around the ring); one cut leaves it closed
        idx = [i for i, q in enumerate(ctrl[:-1]) if _key(*q) in cut_keys]
        if len(idx) < 2:
            return [copy(ctrl[:-1] + [ctrl[0]])]
        ring = ctrl[:-1]
        pieces = []
        for a, b in zip(idx, idx[1:] + [idx[0] + len(ring)]):
            seq = [ring[i % len(ring)] for i in range(a, b + 1)]
            pieces.append(copy(seq))
        return pieces
    # open chain: pieces between consecutive cut points
    pieces: list[_Prim] = []
    start = 0
    for i in range(1, len(ctrl) - 1):
        if _key(*ctrl[i]) in cut_keys:
            pieces.append(copy(ctrl[start:i + 1]))
            start = i
    pieces.append(copy(ctrl[start:]))
    return [q for q in pieces if len(q.pts) >= 2]


def _insert_control_points(p: _Prim, cuts: list[tuple[float, Point2]]) -> list[Point2]:
    """Control polygon with each cut inserted right after the last control
    point that precedes it along the drawn curve. On the editor's sampling,
    control point k sits at sample index k · segments, so its arc position is
    the polyline length up to that sample."""
    segments = p.segments or DEFAULT_SEGMENTS
    samples = list(p.dense().coords)
    node_keys = {_key(*q) for q in p.pts}
    node_arc = [polyline_length(samples[:k * segments + 1]) for k in range(len(p.pts))]
    out = list(p.pts)
    offset = 0
    for s, pt in sorted(cuts, key=lambda c: c[0]):
        if _key(*pt) in node_keys:
            continue                      # lands on a control point: nothing to insert
        k = max(i for i, a in enumerate(node_arc) if a <= s + _TOL)
        out.insert(k + 1 + offset, pt)
        offset += 1
    return out


def _fuse_duplicates(prims: list[_Prim]) -> list[_Prim]:
    """Two generators emitting the same wall: one survives.

    Straight pieces fuse on identical end points. Curves fuse when they draw
    the same line: every control point of one lies on the other's sampled
    polyline within the hit tolerance (and vice versa), either way round —
    so the same arc given at two step sizes is still one wall (the finer
    control polygon is kept)."""
    out: list[_Prim] = []
    for p in prims:
        hit_idx = None
        for idx, q in enumerate(out):
            if (p.kind, p.type, p.thickness, p.railing_side) != (
                    q.kind, q.type, q.thickness, q.railing_side):
                continue
            if p.kind == "straight":
                same = {_key(*p.pts[0]), _key(*p.pts[1])} == {_key(*q.pts[0]), _key(*q.pts[1])}
            else:
                dq, dp = q.dense(), p.dense()
                tol = max(p.hit(), q.hit())
                same = (all(dq.distance(Point(x)) <= tol for x in p.pts)
                        and all(dp.distance(Point(x)) <= tol for x in q.pts))
            if same:
                hit_idx = idx
                break
        if hit_idx is None:
            out.append(p)
        elif p.kind == "curve" and len(p.pts) > len(out[hit_idx].pts):
            out[hit_idx] = p
    return out


def _absorb_sub_curves(prims: list[_Prim]) -> list[_Prim]:
    """Cut every curve at the ends of shorter curves it fully contains.

    A ring may give a circle as one 360° arc while its neighbours give the
    same circle as two 180° arcs (or four 90° ones). Left alone, noding would
    treat every control point of the short arcs as a cut in the long one and
    both would come out shredded. Instead the long arc is split exactly at
    the short arc's ends, and the piece that coincides with the short arc is
    dropped in its favour (the short arc is what its ring needs).
    Repeats until stable, so 360 → 2 × 180 → 4 × 90 all resolve."""
    for _ in range(len(prims) + 1):
        changed = False
        out: list[_Prim] = []
        skip: set[int] = set()
        for i, q in enumerate(prims):
            if i in skip or q.kind != "curve":
                out.append(q)
                continue
            pieces = [q]
            for j, p in enumerate(prims):
                if j == i or j in skip or p.kind != "curve":
                    continue
                if (p.type, p.thickness, p.railing_side) != (q.type, q.thickness, q.railing_side):
                    continue
                if len(p.pts) >= len(q.pts):
                    continue
                dq, dp = q.dense(), p.dense()
                tol = max(p.hit(), q.hit())
                if not all(dq.distance(Point(x)) <= tol for x in p.pts):
                    continue                      # p is not (entirely) on q
                if all(dp.distance(Point(x)) <= tol for x in q.pts):
                    continue                      # same curve: _fuse_duplicates' job
                # q contains p: cut q at p's two ends (both lie on q's polyline)
                nxt = []
                for piece in pieces:
                    ends = []
                    for end in (p.pts[0], p.pts[-1]):
                        if piece.dense().distance(Point(end)) <= tol:
                            s_arc = piece.dense().project(Point(end))
                            L = piece.dense().length
                            if not (_is_closed(piece) or _TOL < s_arc < L - _TOL):
                                ends = None
                                break
                            ends.append((s_arc, end))
                    if ends is None or len(ends) != 2:
                        nxt.append(piece)          # p does not span this piece: keep
                        continue
                    if _is_closed(piece):
                        parts = _split_prim(piece, _dedupe_cuts(ends, piece.dense().length, True))
                    else:
                        parts = _split_prim(piece, _dedupe_cuts(ends, piece.dense().length, False))
                    for part in parts:
                        pd = part.dense()
                        on_p = all(pd.distance(Point(x)) <= tol for x in p.pts)
                        in_p = all(dp.distance(Point(x)) <= tol for x in part.pts)
                        if on_p and in_p:
                            changed = True        # coincides with p: drop it
                        else:
                            nxt.append(part)
                pieces = nxt
            out.extend(pieces)
        prims = _fuse_duplicates(out)     # a piece cut off q may now coincide with p
        if not changed:
            break
    return prims


def _glue_runs(straight: list[_Prim], curved: list[_Prim]) -> list[_Run]:
    """`_glue` over the straight pieces, with every curve end counted in the
    node degrees: a curve attaching at a straight run's interior node makes
    that node degree 3, so the straight pieces must NOT re-merge there."""
    pieces = [_Run(list(p.pts), p.type, p.thickness or 0.0, p.railing_side)
              for p in straight]
    if not curved:
        return _glue(pieces)
    anchors: dict[Point2, int] = {}
    for c in curved:
        for q in (c.pts[0], c.pts[-1]):
            anchors[_key(*q)] = anchors.get(_key(*q), 0) + 1
    return _glue(pieces, extra_degree=anchors)


def _glue(pieces: list[_Run], extra_degree: Mapping[Point2, int] | None = None) -> list[_Run]:
    """Merge collinear same-(type, thickness) runs through degree-2 nodes.
    `extra_degree` adds walls that are not in `pieces` (curve ends) to the
    degree of a node, so a curve attaching there blocks the re-merge."""
    degree: dict[Point2, int] = defaultdict(int, extra_degree or {})
    at: dict[Point2, list[int]] = defaultdict(list)
    for i, pc in enumerate(pieces):
        for p in (pc.pts[0], pc.pts[-1]):
            degree[p] += 1
            at[p].append(i)
    used = [False] * len(pieces)
    out: list[_Run] = []
    for start in range(len(pieces)):
        if used[start]:
            continue
        used[start] = True
        run = pieces[start]
        pts, wtype, thick = list(run.pts), run.type, run.thickness
        rside = run.railing_side
        for front in (False, True):
            while True:
                tip = pts[0] if front else pts[-1]
                if degree[tip] != 2:
                    break
                nxt_i = next((i for i in at[tip] if not used[i]), None)
                if nxt_i is None:
                    break
                nxt = pieces[nxt_i]
                if (nxt.type, nxt.thickness, nxt.railing_side) != (wtype, thick, rside):
                    break
                far = nxt.pts[0] if nxt.pts[-1] == tip else nxt.pts[-1]
                inner = pts[1] if front else pts[-2]
                if not _collinear(inner, tip, far):
                    break
                used[nxt_i] = True
                if front:
                    pts.insert(0, far)
                else:
                    pts.append(far)
        out.append(_Run(pts, wtype, thick, rside))
    return out


def _emit_walls(items: Sequence, doc: FloorplanDoc) -> None:
    """Create nodes + walls from straight `_Run`s and curve `_Prim`s."""
    node_of: dict[Point2, str] = {}

    def node(p: Point2) -> str:
        if p not in node_of:
            nid = _uid()
            node_of[p] = nid
            doc.nodes[nid] = {"id": nid, "x": p[0], "y": p[1], "connectedWallIds": []}
        return node_of[p]

    def wall(a: Point2, b: Point2, wtype: str, thick: float, extra: Mapping[str, Any]) -> str:
        wid = _uid()
        rec: dict[str, Any] = {"id": wid, "startNodeId": node(a), "endNodeId": node(b),
                               "thickness": thick, "type": wtype}
        rec.update(extra)
        doc.walls[wid] = rec
        return wid

    for run in items:
        if isinstance(run, _Run):
            # a run is straight between its end nodes; intermediate vertices are
            # kept as nodes only where something else joins (degree > 2) — which
            # the glue step already guaranteed, so a run has exactly 2 points.
            a, b = run.pts[0], run.pts[-1]
            # Canonical storage direction (lower-left -> upper-right). A straight
            # wall is symmetric, and with every wall stored this way a straight
            # line of walls always reads "previous end == next start", which is
            # what makes a cross-node opening (spanWallIds) representable.
            if (a[1], a[0]) > (b[1], b[0]):
                a, b = b, a
            extra: dict[str, Any] = {}
            if run.type == "railing":
                extra["railingSide"] = run.railing_side or 1
            wall(a, b, run.type, run.thickness, extra)
        else:
            prim = run
            extra = {"curveMode": "curve", "curveTension": prim.tension,
                     "curveSegments": prim.segments}
            if prim.railing_side is not None or prim.type == "railing":
                extra["railingSide"] = prim.railing_side or 1
            for q, r in zip(prim.pts, prim.pts[1:]):
                wall(q, r, prim.type, prim.thickness or DEFAULT_THICKNESS[prim.type], extra)
    for wid, w in doc.walls.items():
        doc.nodes[w["startNodeId"]]["connectedWallIds"].append(wid)
        doc.nodes[w["endNodeId"]]["connectedWallIds"].append(wid)


# ── faces ─────────────────────────────────────────────────────────────────

def _extract_faces(doc: FloorplanDoc) -> list[FaceInfo]:
    """Reuse the reader: both sides must extract the SAME faces."""
    if not doc.walls:
        return []
    plan = load_floorplan(doc.to_dict(), y_up=False)   # canvas frame, no flip
    return [FaceInfo(wall_ids=frozenset(f.wall_ids), polygon=f.polygon) for f in plan.faces]


# ── openings ──────────────────────────────────────────────────────────────

def _sampled(doc: FloorplanDoc) -> dict[str, LineString]:
    """Sampled wall centrelines in the canvas frame, exactly as the editor
    derives them for openings, faces and snapping (WallGeometryService.
    buildWallSpans, read back through the reader with y_up=False): the chord
    for a straight wall, the chain's Catmull-Rom slice for a curve wall."""
    plan = load_floorplan(doc.to_dict(), y_up=False)
    return {wid: LineString(plan.wall_span(wid)) for wid in doc.walls
            if len(plan.wall_span(wid)) >= 2}


def _wall_key(w: Mapping[str, Any]) -> tuple:
    """The editor's curve-chain key: type | thickness | railingSide | curveMode."""
    return (w["type"], w["thickness"], w.get("railingSide", 1), w.get("curveMode", "straight"))


def _is_curve(w: Mapping[str, Any]) -> bool:
    return w.get("curveMode") == "curve"


def _node_pt(doc: FloorplanDoc, nid: str) -> Point2:
    n = doc.nodes[nid]
    return (n["x"], n["y"])


def _walls_at(doc: FloorplanDoc, host: Mapping[str, Any]) -> dict[str, list[str]]:
    """node -> walls of the host's kind (same chain key) touching it."""
    key = _wall_key(host)
    walls_at: dict[str, list[str]] = defaultdict(list)
    for wid, w in doc.walls.items():
        if _wall_key(w) == key:
            walls_at[w["startNodeId"]].append(wid)
            walls_at[w["endNodeId"]].append(wid)
    return walls_at


def _span_line(doc: FloorplanDoc, span: Sequence[str], geo: Mapping[str, LineString]
               ) -> LineString | None:
    """`buildOpeningSpan`: sampled spans joined node-by-node into one polyline;
    None when the chain is not continuous."""
    pts: list[Point2] = []
    cursor: str | None = None
    for i, wid in enumerate(span):
        w = doc.walls.get(wid)
        if w is None or wid not in geo:
            return None
        seg = list(geo[wid].coords)                 # oriented start -> end
        if i == 0:
            pts.extend(seg)
            cursor = w["endNodeId"]
        elif w["startNodeId"] == cursor:
            pts.extend(seg[1:])
            cursor = w["endNodeId"]
        elif w["endNodeId"] == cursor:
            pts.extend(seg[::-1][1:])
            cursor = w["startNodeId"]
        else:
            return None
    return LineString(pts) if len(pts) >= 2 else None


def _next_through(doc: FloorplanDoc, walls_at: Mapping[str, list[str]], node_id: str,
                  span: Sequence[str], from_pt: Point2) -> str | None:
    """The wall of the host's kind at `node_id` that continues the span.

    Straight host: the ONE collinear continuation (the writer's rule so a
    span never turns a corner). Curve host: the editor continues a curve
    chain only through a node where exactly two same-kind walls meet — any
    such continuation is accepted (the chain is smooth by construction)."""
    here = [wid for wid in walls_at.get(node_id, []) if wid not in span]
    if not here:
        return None
    if _is_curve(doc.walls[span[0]]):
        if len(walls_at.get(node_id, [])) != 2 or len(here) != 1:
            return None
        return here[0]
    tip = _node_pt(doc, node_id)
    for wid in here:
        w = doc.walls[wid]
        other = w["endNodeId"] if w["startNodeId"] == node_id else w["startNodeId"]
        if _collinear(from_pt, tip, _node_pt(doc, other)):
            return wid
    return None


def _chain_through(doc: FloorplanDoc, host: Mapping[str, Any]) -> list[str]:
    """The host's whole chain of same-kind walls, in chain order (walked both
    ways through nodes where exactly two such walls meet)."""
    at = _walls_at(doc, host)
    chain = [host["id"]]
    for side in ("endNodeId", "startNodeId"):
        last, frontier = host["id"], host[side]
        while len(at.get(frontier, ())) == 2:
            nxt = next(w for w in at[frontier] if w != last)
            if nxt in chain:
                break
            nw = doc.walls[nxt]
            if side == "endNodeId":
                chain.append(nxt)
            else:
                chain.insert(0, nxt)
            last = nxt
            frontier = nw["endNodeId"] if nw["startNodeId"] == frontier else nw["startNodeId"]
    return chain


def _straight_run_length(doc: FloorplanDoc, host: Mapping[str, Any], center: Point) -> float:
    """Length of the straight line of same-(type, thickness) walls through
    `center` that `host` belongs to — the most a span there can cover."""
    line = LineString([_node_pt(doc, host["startNodeId"]), _node_pt(doc, host["endNodeId"])])
    (x0, y0), (x1, y1) = line.coords[0], line.coords[-1]
    dx, dy = x1 - x0, y1 - y0
    L = math.hypot(dx, dy)
    if L < 1e-12:
        return 0.0
    ux, uy = dx / L, dy / L
    ts = []
    for w in doc.walls.values():
        if _wall_key(w) != _wall_key(host):
            continue
        for nid in (w["startNodeId"], w["endNodeId"]):
            p = _node_pt(doc, nid)
            vx, vy = p[0] - center.x, p[1] - center.y
            along = vx * ux + vy * uy
            off = abs(-vx * uy + vy * ux)
            if off <= _OPENING_HIT:
                ts.append(along)
    return (max(ts) - min(ts)) if len(ts) >= 2 else L


def _place_opening(op: Mapping[str, Any], doc: FloorplanDoc,
                   geo: Mapping[str, LineString]) -> dict[str, Any]:
    allowed = {"wall", "type", "center", "width", "swing_into", "direction", "hingeSide"}
    if set(op) - allowed:
        raise ValueError(f"unknown opening key(s): {sorted(set(op) - allowed)}")
    otype = str(op.get("type", "door"))
    if otype not in OPENING_TYPES:
        raise ValueError(f"unknown opening type {otype!r}")
    width = float(op.get("width", 900))
    if width <= 0:
        raise ValueError("opening width must be positive")
    if "direction" in op and "swing_into" in op:
        raise ValueError("give either `direction` or `swing_into`, not both")
    if "center" not in op:
        raise ValueError("an opening needs a `center` (and optionally `wall`)")

    # ---- host: the wall whose SAMPLED centreline runs under the centre ----
    center = Point(_clean(op["center"]))
    wall_ref = op.get("wall")
    if isinstance(wall_ref, WallCurve):
        keys = {_key(*q) for q in wall_ref.points}
        cands = [w for w in doc.walls.values() if w["id"] in geo and _is_curve(w)
                 and _key(*_node_pt(doc, w["startNodeId"])) in keys
                 and _key(*_node_pt(doc, w["endNodeId"])) in keys]
    elif isinstance(wall_ref, (tuple, list)):
        ref = LineString([_key(*_clean(wall_ref[0])), _key(*_clean(wall_ref[1]))])
        cands = [w for w in doc.walls.values() if w["id"] in geo
                 and ref.buffer(_OPENING_HIT).covers(geo[w["id"]])]
    else:
        cands = [w for w in doc.walls.values() if w["id"] in geo]
    if not cands:
        raise ValueError(f"no wall under opening centre {tuple(center.coords[0])}")
    host = min(cands, key=lambda w: geo[w["id"]].distance(center))
    host_line = geo[host["id"]]
    # a centre given on the IDEAL arc sits a fraction of a percent of the
    # control chord off the editor's sampled polyline
    hit = max(_OPENING_HIT, 0.05 * host_line.length) if _is_curve(host) else _OPENING_HIT
    if host_line.distance(center) > hit:
        raise ValueError(f"no wall under opening centre {tuple(center.coords[0])}")

    # ---- width limit BEFORE chaining -------------------------------------
    if _is_curve(host):
        run_len = sum(geo[wid].length for wid in _chain_through(doc, host))
    else:
        run_len = _straight_run_length(doc, host, center)
    if width >= run_len - 1e-6:
        raise ValueError(f"opening is wider than the wall it sits on "
                         f"({width:g} >= {run_len:g})")

    walls_at = _walls_at(doc, host)

    def grow(span: list[str]):
        """Extend the chain from its anchor until the opening fits. Returns
        (span, joined, near, far) or None when the chain cannot cover it."""
        for _ in range(len(doc.walls) + 1):
            joined = _span_line(doc, span, geo)
            if joined is None:
                return None
            c_arc = joined.project(center)
            near, far = c_arc - width / 2, c_arc + width / 2
            if near >= -1e-6 and far <= joined.length + 1e-6:
                return span, joined, near, far
            if far > joined.length + 1e-6:          # overrun past the far end
                end_wall = doc.walls[span[-1]]
                tip_pt = _key(*joined.coords[-1])
                inside = _key(*joined.interpolate(max(joined.length - 1.0, 0.0)).coords[0])
                add = lambda nid: span + [nid]
            else:                                   # overrun before the anchor
                end_wall = doc.walls[span[0]]
                tip_pt = _key(*joined.coords[0])
                inside = _key(*joined.interpolate(min(1.0, joined.length)).coords[0])
                add = lambda nid: [nid] + span
            tip = next((n for n in (end_wall["startNodeId"], end_wall["endNodeId"])
                        if _key(*_node_pt(doc, n)) == tip_pt), None)
            if tip is None:
                return None
            nxt = _next_through(doc, walls_at, tip, span, inside)
            if nxt is None:
                return None
            span = add(nxt)
        return None

    # The anchor is the wall the chain is WALKED FROM (anchor start -> end ->
    # next wall ...), so when the walls are stored towards the opening from
    # both sides the anchor is the one on the far side of the centre. Try the
    # nearest wall first, then the other candidates.
    grown = grow([host["id"]])
    if grown is None:
        for other in sorted((w for w in cands if w["id"] != host["id"]),
                            key=lambda w: geo[w["id"]].distance(center)):
            grown = grow([other["id"]])
            if grown is not None:
                break
    if grown is None:
        raise ValueError("opening runs past the end of its wall chain "
                         "(a cross-node opening needs a continuous chain of "
                         "same-type walls)")
    span, joined, near, far = grown

    # `position` is a fraction of the ANCHOR wall's arc measured from the
    # anchor's OWN start node (editor: s_start = position * anchorLength).
    anchor_line = geo[span[0]]
    pos = anchor_line.project(joined.interpolate(near)) / anchor_line.length
    pos = min(max(pos, 0.0), 1.0)

    # ---- direction: the editor's own formula on the local tangent ---------
    # wallDir = tangent of the sampled span at the opening's START point;
    # wallNormal = (-dy, dx); direction = +1 puts the leaf on the normal side.
    start_pt, tangent = polyline_point_at_arc(list(joined.coords), near)
    direction = op.get("direction")
    if "swing_into" in op:
        room = next((r for r in doc.rooms.values() if r.get("label") == op["swing_into"]), None)
        if room is None:
            raise ValueError(f"swing_into room {op['swing_into']!r} is not among the rooms")
        direction = _direction_towards(tangent, start_pt, _face_centroid(doc, room))
    rec: dict[str, Any] = {"id": _uid(), "wallId": span[0], "type": otype,
                           "position": round(float(pos), 6), "width": round(width, 1),
                           "direction": int(1 if direction is None else direction)}
    if rec["direction"] not in (1, -1):
        raise ValueError(f"direction must be +1 or -1, got {rec['direction']}")
    if otype == "door":
        rec["hingeSide"] = op.get("hingeSide") or "end"
    if len(span) > 1:
        rec["spanWallIds"] = list(span)
    return rec


def _face_centroid(doc: FloorplanDoc, room: Mapping[str, Any]) -> Point2:
    fid = frozenset(room["wallIds"])
    for f in doc.faces:
        if f.wall_ids == fid:
            return (f.polygon.centroid.x, f.polygon.centroid.y)
    raise ValueError("room has no face")


def _direction_towards(tangent: Point2, start_pt: Point2, c: Point2) -> int:
    """Sign that puts the leaf on the side of the wall where point `c` lies,
    given the wall's unit tangent there (canvas frame, editor formula:
    normal = (-dy, dx); +1 -> normal side)."""
    nx, ny = -tangent[1], tangent[0]
    side = (c[0] - start_pt[0]) * nx + (c[1] - start_pt[1]) * ny
    return 1 if side > 0 else -1


# ── rooms ─────────────────────────────────────────────────────────────────

def _bind_room(r: Mapping[str, Any], doc: FloorplanDoc) -> dict[str, Any]:
    allowed = {"label", "color", "point", "face", "wallIds"}
    if set(r) - allowed:
        raise ValueError(f"unknown room key(s): {sorted(set(r) - allowed)}")
    if "wallIds" in r:
        wall_ids = list(r["wallIds"])
    elif "face" in r:
        wall_ids = sorted(doc.faces[int(r["face"])].wall_ids)
    elif "point" in r:
        p = _clean(r["point"])
        hits = [f for f in doc.faces if f.contains(p)]
        if not hits:
            raise ValueError(f"room point {p} lies outside every face")
        f = min(hits, key=lambda f: f.polygon.area)     # smallest enclosing
        wall_ids = sorted(f.wall_ids)
    else:
        raise ValueError("a room needs one of `point` / `face` / `wallIds`")
    f = next((f for f in doc.faces if f.wall_ids == frozenset(wall_ids)), None)
    if f is None:
        raise ValueError("room wallIds do not equal any extracted face "
                         "(the editor matches by exact set equality)")
    rec: dict[str, Any] = {"id": _uid(), "wallIds": wall_ids}
    if r.get("label"):
        rec["label"] = str(r["label"])
    elif "color" in r:
        rec["label"] = label_for_colour(r.get("color"))
    if r.get("color"):
        rec["color"] = str(r["color"])
    elif rec.get("label"):
        rec["color"] = colour_for_label(rec["label"])
    f.label = rec.get("label")
    return rec


# ── entry 1: segments ─────────────────────────────────────────────────────

def build_document(segments: Sequence, *, openings: Sequence[Mapping] = (),
                   rooms: Sequence[Mapping] = (), units: str = "mm",
                   _prims: list[_Prim] | None = None) -> FloorplanDoc:
    """Wall primitives -> importable document.

    segments: per wall, in world units and the canvas frame (y down):
              (a, b, type[, thickness]) for a straight wall, or a `curve(...)`
              / `arc(...)` object whose control points are ON the intended
              curve. Thickness defaults to the editor's per-type value.
    openings:  {wall, center, type, width, swing_into | direction, hingeSide};
              `wall` = the straight edge (a, b) or the curve object the
              opening sits on (may be omitted when `center` is unambiguous);
              `center` is a point ON the wall. On a curve the opening follows
              the editor's sampled arc length and may span several control
              edges (`spanWallIds`).
    rooms:     {point | face | wallIds, label, color} — `point` is any interior
              point and binds the face containing it.
    units:     "mm" (default) or "m"; scales the INPUT only.
    """
    k = {"mm": 1.0, "m": 1000.0}.get(units)
    if k is None:
        raise ValueError("units must be 'mm' or 'm'")
    prims = _prims if _prims is not None else _parse_segments(segments, k)
    doc = FloorplanDoc()
    _emit_walls(_node(prims), doc)
    doc.faces = _extract_faces(doc)
    for r in rooms:
        rec = _bind_room(_scale_room(r, k), doc)
        doc.rooms[rec["id"]] = rec
    # openings last: `swing_into` resolves against bound rooms; all wall
    # geometry comes from the editor-equivalent sampled centrelines
    geo = _sampled(doc)
    for op in openings:
        rec = _place_opening(_scale_opening(op, k), doc, geo)
        doc.openings[rec["id"]] = rec
    return doc


def _scale_room(r: Mapping[str, Any], k: float) -> dict[str, Any]:
    if k == 1.0 or not r.get("point"):
        return dict(r)
    return dict(r, point=(r["point"][0] * k, r["point"][1] * k))


def _scale_opening(op: Mapping[str, Any], k: float) -> dict[str, Any]:
    """Openings carry their own centre / width (and optionally the curve
    object they sit on): scale the geometric parts only."""
    if k == 1.0:
        return dict(op)
    out = dict(op, center=tuple(c * k for c in op["center"]),
               width=float(op.get("width", 900)) * k)
    if isinstance(op.get("wall"), WallCurve):
        out["wall"] = WallCurve([(q[0] * k, q[1] * k) for q in op["wall"].points],
                                 op["wall"].type, op["wall"].thickness,
                                 op["wall"].tension, op["wall"].segments,
                                 op["wall"].railing_side)
    elif isinstance(op.get("wall"), (tuple, list)):
        out["wall"] = (tuple(c * k for c in op["wall"][0]), tuple(c * k for c in op["wall"][1]))
    return out


# ── entry 2: tiled rooms ──────────────────────────────────────────────────

def _as_rings(polys) -> list[tuple[str | None, list[Any]]]:
    """Normalise the input to (label, edges): a ring given as points becomes
    straight WallLine edges; a ring given as edge objects is kept as is."""
    from shapely.geometry import Polygon as _Poly
    items: list[tuple[str | None, Any]] = []
    if isinstance(polys, Mapping):
        items = list(polys.items())
    else:
        items = [(None, p) for p in polys]
    out: list[tuple[str | None, list[Any]]] = []
    for label, p in items:
        if isinstance(p, _Poly):
            pts = [(x, y) for x, y in p.exterior.coords[:-1]]
            edges = None
        elif p and all(isinstance(e, (WallLine, WallCurve)) for e in p):
            edges = list(p)
            pts = None
        elif p and all(_is_point(e) for e in p):
            pts = [_clean(e) for e in p]
            edges = None
        else:
            raise ValueError("a ring is a list of points, or a list of line()/arc()/curve() edges")
        if edges is None:
            if len(pts) >= 2 and _key(*pts[0]) == _key(*pts[-1]):
                pts = pts[:-1]
            edges = [line(pts[i], pts[(i + 1) % len(pts)]) for i in range(len(pts))]
        out.append((label, edges))
    return out


def _is_point(e: Any) -> bool:
    return (isinstance(e, (tuple, list)) and len(e) == 2
            and all(isinstance(v, (int, float)) for v in e))


def _edge_dense(e: Any) -> LineString:
    """An edge as drawn by the editor, in mm canvas coordinates (edges are
    scaled to mm before they get here)."""
    if isinstance(e, WallCurve):
        return e._prim(1.0).dense()
    return LineString([_key(*e.a), _key(*e.b)])


def rooms_to_plan(polys, *, labels=None, colors=None, doors=(), windows=(),
                  units: str = "mm", exterior: bool = True,
                  tol: float = 1.0, connected: bool = True,
                  allow_holes: bool = False) -> FloorplanDoc:
    """Tiled rooms -> document: shared edges become interior walls, edges on
    the outline of the union become exterior walls, each ring binds the face
    it carves out.

    polys:   list of rings. A ring is either a list of points [(x, y), ...]
             (closed or open; straight edges between consecutive points), a
             shapely Polygon, {label: ring}, or a list of EDGES — line(a, b),
             arc(...), curve([...]) — each with explicit ends that must meet
             the next edge. Edge types are optional here: every edge is
             classified (>= 2 rooms on it -> interior, else exterior).
    doors:   (room_a, room_b, t, width, swing_into) — t is the fraction along
             the shared run from a's side; swing_into names the leaf side.
    windows: (room, a, b, t, width) — a->b lies on ONE straight edge of `room`.
    tol:     snap tolerance for "the same vertex" (input units).
    connected: require the tiling to be one piece (a gap between rooms is an
             error); False allows separate blocks.
    allow_holes: allow enclosed courtyards with no room; False rejects them.
    """
    rings = _as_rings(polys)
    if labels is not None:
        if isinstance(polys, Mapping):
            raise ValueError("pass labels as the mapping keys, not `labels`")
        if len(labels) != len(rings):
            raise ValueError("labels length does not match polys")
        rings = [(lab, edges) for lab, (_, edges) in zip(labels, rings)]
    if colors is not None and len(colors) != len(rings):
        raise ValueError("colors length does not match polys")
    k = {"mm": 1.0, "m": 1000.0}[units]
    snap = tol * k

    # ---- scale + snap the vertices (edge ends); curve interiors are kept ----
    # Generators emit float noise (3000.0 vs 3000.4) that would otherwise
    # leave a slit no later step can close.
    reps: dict[Point2, Point2] = {}          # shared cluster reps (all rings)

    def snapped(p: Point2) -> Point2:
        q = _key(p[0] * k, p[1] * k)
        hit = next((r for r in reps if math.dist(q, r) <= snap), None)
        if hit is None:
            reps[q] = q
            return q
        return reps[hit]

    scaled: list[tuple[str | None, list[Any]]] = []
    for label, edges in rings:
        new_edges = []
        for e in edges:
            if isinstance(e, WallLine):
                a, b = snapped(e.a), snapped(e.b)
                if a != b:
                    new_edges.append(WallLine(a, b, e.type, e.thickness, e.railing_side))
            elif isinstance(e, WallCurve):
                pts = [_key(q[0] * k, q[1] * k) for q in e.points]
                pts[0], pts[-1] = snapped(pts[0]), snapped(pts[-1])
                new_edges.append(WallCurve(pts, e.type, e.thickness, e.tension, e.segments,
                                           e.railing_side))
            else:
                raise TypeError(f"unknown ring edge {e!r}")
        scaled.append((str(label) if label is not None else None, new_edges))
    rings = scaled

    # ---- node every edge against all others FIRST --------------------------
    # `_node` makes every junction a shared node (on a curve: a control point
    # at the footpoint), fuses edges two rings share, and re-glues straight
    # pieces through collinear degree-2 nodes. Doing it before the rings are
    # turned into polygons matters for curves: the SAME arc given open in one
    # ring and as part of a closed ring in another is sampled differently by
    # the editor, so the rings would not share a boundary. After noding both
    # refer to the one chain that will actually be drawn.
    all_prims = [e._prim(1.0) for _label, edges in rings for e in edges]
    noded = _node(all_prims)
    piece_geoms = [(LineString(p.pts) if isinstance(p, _Run) else p.dense()) for p in noded]

    # ---- per-ring boundary as it will be drawn, and the polygon it bounds --
    # Each input edge is redrawn from the noded pieces lying on it: a long
    # wall that re-glued from several edges serves each of them (clipped to
    # the edge), and a curve edge takes the one chain every ring shares.
    ring_lines: list[LineString] = []
    polys_shapely: list[Polygon] = []
    for label, edges in rings:
        coords: list[Point2] = []
        for e in edges:
            coords.extend(_edge_as_drawn(e, noded, piece_geoms)[:-1])
        if len(coords) < 3:
            raise ValueError(f"room {label or '?'}: a ring needs at least 3 vertices")
        coords.append(coords[0])
        line = LineString(coords)
        poly = Polygon(line.coords)
        if not poly.is_valid:
            poly = poly.buffer(0)
            if poly.geom_type != "Polygon" or poly.is_empty:
                raise ValueError(
                    f"room {label or '?'}: the ring does not close — do its edges meet "
                    "end to end, and does every curve start where the previous edge ends?")
        ring_lines.append(line)
        polys_shapely.append(poly)

    # ---- validate the tiling before deriving walls ------------------------
    total = sum(p.area for p in polys_shapely)
    union_area = unary_union(polys_shapely).area
    # Overlap: areas double-count. Gaps between rooms that do not touch leave
    # the areas equal, so they are caught topologically instead — the union
    # of a TILING is one connected piece with no hole.
    longest = max(p.length for p in polys_shapely) if polys_shapely else 1.0
    if abs(total - union_area) > max(tol * k * longest, 1e-5 * total):
        raise ValueError(
            f"rooms overlap or leave a gap: sum of areas {total:.0f} vs union "
            f"{union_area:.0f} (world units^2), beyond tolerance {tol * k:g}")
    if connected:
        merged = unary_union(polys_shapely)
        parts = [merged] if merged.geom_type == "Polygon" else list(merged.geoms)
        if len(parts) > 1:
            raise ValueError(
                f"rooms leave a gap: the tiling falls into {len(parts)} disconnected "
                f"pieces (pass connected=False for a layout of separate buildings)")
        holes = sum(len(getattr(pt, "interiors", ())) for pt in parts)
        if holes and not allow_holes:
            raise ValueError(
                f"the tiling encloses {holes} hole(s) — cover them with a room "
                "(courtyard / light well) or pass allow_holes=True")

    # ---- classify each noded piece: shared -> interior, else exterior ------

    def _probes(p: Any) -> list[Point]:
        """Ends and midpoints of a noded piece. The ring lines are rebuilt
        from the noded pieces themselves, so a shared piece lies on both of
        its rings point for point."""
        geom = LineString(p.pts) if isinstance(p, _Run) else p.dense()
        return [geom.interpolate(t, normalized=True) for t in (0.0, 0.25, 0.5, 0.75, 1.0)]


    curved = [p for p in noded if isinstance(p, _Prim)]
    owners: dict[int, set[int]] = {}            # id(piece) -> rings it lies on
    for p in noded:
        on = {i for i, line in enumerate(ring_lines)
              if all(line.buffer(max(snap, _TOL)).covers(q) for q in _probes(p))}
        owners[id(p)] = on
        p.type = "interior" if (len(on) >= 2 or not exterior) else "exterior"
    straight = [p for p in noded if isinstance(p, _Run)]
    curved = [p for p in noded if isinstance(p, _Prim)]
    segments: list[Any] = [(p.pts[0], p.pts[-1], p.type, p.thickness or None) for p in straight]
    for p in curved:
        segments.append(WallCurve(list(p.pts), p.type, p.thickness, p.tension, p.segments,
                                  p.railing_side))

    # ---- doors / windows: resolve the shared run, then place by centre ----
    openings: list[dict[str, Any]] = []
    index = {label: i for i, (label, _) in enumerate(rings) if label is not None}
    for door in doors:
        a, b, t, width, swing = door
        ia = index.get(a, a if isinstance(a, int) else None)
        ib = index.get(b, b if isinstance(b, int) else None)
        if ia is None or ib is None:
            raise ValueError(f"door names unknown rooms {a!r}, {b!r}")
        # the shared run = the longest chain of noded pieces both rings own
        run = _shared_chain(noded, owners, ia, ib, piece_geoms)
        if run is None:
            raise ValueError(f"rooms {a!r} and {b!r} share no edge for a door")
        c = run.interpolate(max(0.0, min(1.0, t)), normalized=True)
        wall = None
        if len(run.coords) == 2:
            wall = (run.coords[0], run.coords[-1])
        openings.append({"wall": wall, "center": (c.x, c.y), "type": "door",
                         "width": width * k, "swing_into": swing})
    for win in windows:
        a, p, q, t, width = win
        ia = index.get(a, a if isinstance(a, int) else None)
        if ia is None:
            raise ValueError(f"window names an unknown room {a!r}")
        p = _key(p[0] * k, p[1] * k)
        q = _key(q[0] * k, q[1] * k)
        openings.append({"wall": (p, q),
                         "center": (p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t),
                         "type": "window", "width": width})

    rooms = []
    for i, (label, _edges) in enumerate(rings):
        rp = polys_shapely[i].representative_point()
        room: dict[str, Any] = {"point": (rp.x, rp.y)}
        if label:
            room["label"] = str(label)
        if colors is not None:
            room["color"] = colors[i]
        rooms.append(room)
    return build_document(segments, openings=openings, rooms=rooms)


def _shared_chain(noded: list[Any], owners: Mapping[int, set[int]], ia: int, ib: int,
                  piece_geoms: list[LineString]) -> LineString | None:
    """The longest connected run of noded pieces that lie on both rings, as
    one polyline (either way round). Two rings share walls, not geometric
    intersections: a GEOS intersection of two long shared polylines comes
    back crushed into one piece per vertex."""
    shared = [g for p, g in zip(noded, piece_geoms) if owners.get(id(p), set()) >= {ia, ib}]
    if not shared:
        return None
    remaining = sorted(shared, key=lambda g: -g.length)
    best: list[Point2] = []
    while remaining:
        chain = [remaining.pop(0)]
        pts = list(chain[0].coords)
        grew = True
        while grew:
            grew = False
            head, tail = pts[0], pts[-1]
            for i, g in enumerate(remaining):
                c = list(g.coords)
                if _same(c[0], tail) or _same(c[-1], tail):
                    if _same(c[-1], tail):
                        c.reverse()
                    pts.extend(c[1:])
                elif _same(c[0], head) or _same(c[-1], head):
                    if _same(c[-1], head):
                        c.reverse()
                    pts = c[:-1] + pts
                else:
                    continue
                remaining.pop(i)
                grew = True
                break
        if len(pts) > len(best):
            best = pts
    return LineString(best)


def _edge_as_drawn(e: Any, noded: list[Any], piece_geoms: list[LineString]) -> list[Point2]:
    """One input edge as it will be drawn: the noded pieces lying on it,
    chained in the edge's direction. Returns the polyline points from the
    edge's start to its end.

    Straight edges are CLIPPED to the edge (a long wall that re-glued from
    several edges serves each of them). Curve edges take their pieces whole:
    after `_absorb_sub_curves` a curve's pieces are exactly the chains the
    editor will draw, and clipping them against the input's own sampling
    would re-introduce the open-vs-closed sampling difference the noding
    just removed."""
    own = _edge_dense(e)
    is_curve = isinstance(e, WallCurve)
    tol = max(_TOL, e._prim(1.0).hit()) if is_curve else _TOL
    parts: list[LineString] = []
    for q, g in zip(noded, piece_geoms):
        if own.distance(g) > tol:
            continue
        if is_curve:
            if own.buffer(tol).covers(g):
                parts.append(g)
            continue
        try:
            inter = own.intersection(g)
        except shapely.errors.GEOSException:
            continue
        for seg in _line_geoms(inter):
            if seg.length >= _MIN_LEN:
                parts.append(seg)
    if not parts:
        return list(own.coords)
    # chain the parts along the edge's own parameterisation
    parts.sort(key=lambda s: own.project(Point(s.coords[0])))
    pts: list[Point2] = []
    cursor = own.coords[0]
    for seg in parts:
        c = list(seg.coords)
        if math.dist(c[0], cursor) > math.dist(c[-1], cursor):
            c.reverse()
        pts.extend(c[:-1])
        cursor = c[-1]
    pts.append(cursor)
    return pts


def _line_geoms(g: Any) -> list[Any]:
    if g.is_empty:
        return []
    if g.geom_type == "LineString":
        return [g]
    if hasattr(g, "geoms"):
        return [x for x in g.geoms if x.geom_type == "LineString"]
    return []


def _edge_name(e: Any) -> str:
    return "arc" if isinstance(e, WallCurve) and len(e.points) > 2 else (
        "curve" if isinstance(e, WallCurve) else "line")


def _snap_ring(ring: list[Point2], snap: float, reps: dict[Point2, Point2]) -> list[Point2]:
    """Replace every vertex by its cluster representative (clusters of radius
    `snap`, seeded in first-seen order so all rings share the same reps)."""
    keys = list(reps.keys())
    out: list[Point2] = []
    for p in ring:
        hit = next((q for q in keys if math.dist(p, q) <= snap), None)
        if hit is None:
            reps[p] = p
            keys.append(p)
            out.append(p)
        else:
            out.append(reps[hit])
    # drop consecutive duplicates created by snapping
    dedup = [q for i, q in enumerate(out) if q != out[(i + 1) % len(out)]]
    return dedup if len(dedup) >= 3 else out


def _shared_run(a: Sequence[Point2], b: Sequence[Point2]) -> tuple[Point2, Point2] | None:
    """Longest edge of ring `a` that lies on ring `b` (the door host)."""
    other = [LineString([b[i], b[(i + 1) % len(b)]]) for i in range(len(b))]
    best, best_len = None, 0.0
    for i in range(len(a)):
        seg = LineString([a[i], a[(i + 1) % len(a)]])
        covered = unary_union([o.intersection(seg) for o in other if o.intersects(seg)])
        if covered.is_empty or covered.length <= best_len:
            continue
        parts = [covered] if covered.geom_type == "LineString" else list(covered.geoms)
        run = max(parts, key=lambda g: g.length)
        if run.length > best_len:
            best, best_len = (tuple(run.coords[0]), tuple(run.coords[-1])), run.length
    return best


# ── verdict: the editor's import, replicated ──────────────────────────────

def check_importable(doc: Mapping[str, Any] | FloorplanDoc) -> ImportCheck:
    """`parseFloorplanImport` + `extractRooms` + `findRoomFaceByWallIds`.

    Blocking (the editor would reject or silently lose geometry):
      missing_nodes            no `nodes` object -> the dialog refuses
      entity_map_not_object    a table is an array/null instead of an object
      units_transform_mismatch   calibrated transform but node positions do not
                               fit the recorded image (mm dressed up as px)
      broken_refs              wall/opening/room references a missing id
      zero_length_wall         a wall whose ends are the same point
      coincident_nodes         two nodes at one coordinate (merge residue)
      room_face_unmatched      room.wallIds is not exactly one face's wall set
    """
    raw = doc.to_dict() if isinstance(doc, FloorplanDoc) else doc
    res = ImportCheck(ok=True)

    def block(code: str, msg: str) -> None:
        res.ok = False
        res.codes.append(code)
        res.blocking.append((code, msg))

    if not isinstance(raw, Mapping) or not isinstance(raw.get("nodes"), Mapping):
        block("missing_nodes", "no `nodes` object — the import dialog refuses")
        return res
    for t in NINE_TABLES:
        v = raw.get(t)
        if v is not None and not isinstance(v, Mapping):
            block("entity_map_not_object", f"`{t}` is not an object")
            return res
    nodes, walls = raw["nodes"], raw.get("walls") or {}
    openings = raw.get("openings") or {}
    rooms = raw.get("rooms") or {}

    version = raw.get("version")
    if isinstance(version, str) and version != VERSION:
        res.warnings.append(f"JSON 版本 {version} 与当前 {VERSION} 不同，已尽力导入")

    # ---- transform / background (parseFloorplanImport) -------------------
    tf = raw.get("imageTransform")
    if isinstance(tf, Mapping) and all(isinstance(tf.get(k), (int, float)) for k in "abcdef"):
        matrix = {k: float(tf[k]) for k in "abcdef"}
    else:
        matrix = dict(IDENTITY)
    scale = (math.hypot(matrix["a"], matrix["b"]) + math.hypot(matrix["c"], matrix["d"])) / 2
    res.scale = scale
    meta = raw.get("metadata") or {}
    mw = _num(meta.get("imageWidth")) or 0
    mh = _num(meta.get("imageHeight")) or 0
    if mw > 0 and mh > 0:
        # Exactly the dialog's notice: the image is never in the file. On its
        # own this is a legitimate re-import of a real export.
        res.warnings.append("底图图片不随 JSON 导出，重新上传同一张底图即可还原标定")
        res.backgroundMeta = {"width": mw, "height": mh}
        # ... but a calibrated transform means "positions are image PIXELS".
        # If the nodes do not fit on that image, the positions are really mm
        # and the generator just dressed them up as a calibrated plan: the
        # editor would then show areas 100x off. rvd's first exporter did this.
        pts = [(_num(n.get("x")), _num(n.get("y"))) for n in nodes.values()]
        pts = [(x, y) for x, y in pts if x is not None and y is not None]
        if pts and scale != 1.0:
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            span_x, span_y = max(xs) - min(xs), max(ys) - min(ys)
            # a plan drawn on its image extends at most a little past the
            # border; mm-as-px overshoots by 10-100x (rvd: 6000 on a 1320 px image)
            slack = 0.5
            if (max(xs) > mw * (1 + slack) or max(ys) > mh * (1 + slack)
                    or min(xs) < -mw * slack or min(ys) < -mh * slack):
                block("units_transform_mismatch",
                      f"transform says {scale:g} mm/px over a {mw:g}x{mh:g} px image, "
                      f"but nodes span {span_x:g}x{span_y:g}: positions look like mm, "
                      "not image pixels — write mm world units with the identity "
                      "transform and zero metadata (blank-canvas import)")

    # ---- broken references (countBrokenRefs) ---------------------------
    for w in walls.values():
        if not (isinstance(w.get("startNodeId"), str) and isinstance(w.get("endNodeId"), str)
                and w["startNodeId"] in nodes and w["endNodeId"] in nodes):
            res.broken["walls"] += 1
    for o in openings.values():
        if not (isinstance(o.get("wallId"), str) and o["wallId"] in walls):
            res.broken["openings"] += 1
    for r in rooms.values():
        ids = r.get("wallIds")
        if isinstance(ids, list) and any(not isinstance(i, str) or i not in walls for i in ids):
            res.broken["rooms"] += 1
    # the dialog passes broken references through untouched and warns
    if res.broken["walls"]:
        res.warnings.append(f"{res.broken['walls']} 面墙引用的端点节点缺失")
    if res.broken["openings"]:
        res.warnings.append(f"{res.broken['openings']} 个门窗所在的墙体缺失")
    if res.broken["rooms"]:
        res.warnings.append(f"{res.broken['rooms']} 个房间引用的墙体缺失")

    # ---- graph sanity ---------------------------------------------------
    seen: dict[Point2, str] = {}
    for nid, n in nodes.items():
        p = _key(*_clean([n.get("x", 0), n.get("y", 0)]))
        if p in seen:
            res.defects.append(("coincident_nodes",
                                f"nodes {seen[p]} and {nid} share a coordinate"))
        seen.setdefault(p, nid)
    for wid, w in walls.items():
        if w.get("startNodeId") in nodes and w.get("endNodeId") in nodes:
            a, b = nodes[w["startNodeId"]], nodes[w["endNodeId"]]
            if _key(a["x"], a["y"]) == _key(b["x"], b["y"]):
                res.defects.append(("zero_length_wall", f"wall {wid} has zero length"))

    # ---- curve records (utils/curve.ts ranges; the editor does NOT validate
    #      these on load — it just draws with whatever is there) ----------
    for wid, w in walls.items():
        if w.get("curveMode") != "curve":
            continue
        tension = _num(w.get("curveTension", DEFAULT_TENSION))
        seg = w.get("curveSegments", DEFAULT_SEGMENTS)
        if (tension is None or not 0.0 <= tension <= MAX_TENSION
                or isinstance(seg, bool) or not isinstance(seg, int)
                or not MIN_SEGMENTS <= seg <= MAX_SEGMENTS):
            res.defects.append((
                "curve_params_out_of_range",
                f"wall {wid}: curveTension must be within [0, {MAX_TENSION}] and "
                f"curveSegments an integer within [{MIN_SEGMENTS}, {MAX_SEGMENTS}]"))

    # ---- the editor's own face extraction + exact-set room match -------
    probe = dict(raw)
    probe["imageTransform"] = dict(IDENTITY)
    probe["metadata"] = dict(BLANK_METADATA)
    try:
        plan = load_floorplan(probe)
    except Exception as e:                      # noqa: BLE001 — any parse failure rejects
        block("reader_failed", f"{type(e).__name__}: {e}")
        return res
    res.faces = len(plan.faces)
    # curveMode on a chain of ONE wall (two control points) draws straight
    for chain in plan.curve_chains():
        if len(chain) == 1:
            res.defects.append((
                "curve_chain_degenerate",
                f"curve wall {chain[0]} is a chain of one wall: with only two control "
                "points the editor draws it straight — join it to its neighbours "
                "(same type + thickness + railingSide, shared nodes) or add control points"))
    label_of = {}
    for f in plan.faces:
        label_of[f.id] = None
    for r in rooms.values():
        ids = {i for i in (r.get("wallIds") or []) if isinstance(i, str)}
        hit = next((f for f in plan.faces if set(f.wall_ids) == ids), None)
        if hit is None:
            res.unmatched_rooms += 1
        else:
            res.matched_rooms += 1
            label_of[hit.id] = r.get("label")
    for f in plan.faces:
        res.face_list.append({"wall_ids": sorted(f.wall_ids), "area_m2": f.area_m2,
                              "label": label_of.get(f.id)})
    if res.unmatched_rooms:
        # RoomLayer: no exact face -> `return null` (silently not drawn)
        res.defects.append((
            "room_face_unmatched",
            f"{res.unmatched_rooms} room(s) have wallIds that are not exactly one "
            "face's wall set — the editor would not render them"))
    return res


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else None
