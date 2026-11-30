"""Per-kind drawing + placement for vertical-circulation entities.

Python port of the editor's `VerticalGeometryService` + `StairCalculator`
(floorplan-konva), kept line-for-line against the TypeScript source: all six
kinds (`stair_straight`, `stair_u`, `elevator`, `escalator`, `steps`, `ramp`)
generate LOCAL primitives in model-space mm (origin at the bbox centre), and
`place_vertical` maps them into the plan's mm frame.

HANDING WARNING (same trap as the door-swing rule #10): the local frame is
authored on the y-down canvas and `rotation` is clockwise degrees on screen,
so local points must go local-mm -> canvas-px -> `Frame.pt`, never straight
into mm algebra. `place_vertical` routes every point through `frame.pt`, so
`y_up=True/False` both land correctly by construction.

The reader does not parse `verticals[]` (parameter-only entities); this module
consumes the raw records from `plan.raw["verticals"]`.
"""

from __future__ import annotations

import math
import sys
from collections import namedtuple
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

Point2 = tuple[float, float]

# Code constants (GB 50352), shared by every stair flavour.
TARGET_RISER = 165.0
MIN_TREAD = 260.0
MIN_LANDING = 1200.0

ARROW_HEAD = 200.0  # arrow head size, local mm

LineSeg = namedtuple("LineSeg", "x1 y1 x2 y2")
Arrow = namedtuple("Arrow", "x1 y1 x2 y2 head")
TextPrim = namedtuple("TextPrim", "x y text rotation")

STAIR_KINDS = ("stair_straight", "stair_u", "steps")


# ── StairCalculator (bidirectional derivation) ─────────────────────────────

@dataclass(frozen=True)
class StairCalc:
    flight_width: float
    stairwell_gap: float
    total_steps: int
    steps_per_flight: float
    tread_depth: float
    landing_depth: float
    riser_height: float


def _effective_steps(floor_height: float, override: float | None,
                     min_steps: int, force_even: bool) -> int:
    """Explicit override (clamped, evened) wins; else auto from 层高/165."""
    steps = int(override) if override else int(round(floor_height / TARGET_RISER))
    steps = max(steps, min_steps)
    if force_even and steps % 2 != 0:
        steps += 1
    return steps


def calc_u_stair(stairwell_width: float, stairwell_length: float,
                 floor_height: float, stairwell_gap: float,
                 step_count_override: float | None = None) -> StairCalc:
    flight_width = (stairwell_width - stairwell_gap) / 2
    total_steps = _effective_steps(floor_height, step_count_override, 4, True)
    steps_per_flight = total_steps / 2
    riser_height = floor_height / total_steps
    # Landing depth = flight width (转弯最小需求), NOT leftover space.
    landing_depth = max(flight_width, MIN_LANDING)
    # Tread FILLS the stairwell length; floored at MIN_TREAD.
    tread_depth = max((stairwell_length - landing_depth) / steps_per_flight, MIN_TREAD)
    return StairCalc(flight_width, stairwell_gap, total_steps, steps_per_flight,
                     tread_depth, landing_depth, riser_height)


def calc_straight_stair(stairwell_width: float, stairwell_length: float,
                        floor_height: float,
                        step_count_override: float | None = None) -> StairCalc:
    flight_width = stairwell_width
    total_steps = _effective_steps(floor_height, step_count_override, 3, False)
    riser_height = floor_height / total_steps
    landing_depth = max(flight_width, MIN_LANDING)
    tread_depth = max((stairwell_length - landing_depth) / total_steps, MIN_TREAD)
    return StairCalc(flight_width, 0.0, total_steps, total_steps,
                     tread_depth, landing_depth, riser_height)


def calc_steps(stairwell_width: float, stairwell_length: float, floor_height: float,
               step_count_override: float | None = None) -> StairCalc:
    flight_width = stairwell_width
    total_steps = _effective_steps(floor_height, step_count_override, 1, False)
    riser_height = floor_height / total_steps
    tread_depth = max(stairwell_length / total_steps, MIN_TREAD)   # no landing
    return StairCalc(flight_width, 0.0, total_steps, total_steps,
                     tread_depth, 0.0, riser_height)


# ── local primitives (model space, mm, origin at bbox centre) ──────────────

@dataclass
class VerticalGeometry:
    bbox: tuple[float, float] = (0.0, 0.0)
    lines: list[LineSeg] = field(default_factory=list)
    rects: list[tuple[float, float, float, float]] = field(default_factory=list)  # x, y, w, h
    arrows: list[Arrow] = field(default_factory=list)
    circles: list[tuple[float, float, float]] = field(default_factory=list)
    texts: list[TextPrim] = field(default_factory=list)
    dashed_lines: list[LineSeg] = field(default_factory=list)
    polylines: list[list[float]] = field(default_factory=list)      # flat x,y pairs
    path_arrows: list[list[float]] = field(default_factory=list)    # arrowhead at the end


def _break_line(x_start: float, x_end: float, y_center: float) -> list[float]:
    """Standard CAD break line (折断线): Z-shaped kinks along X."""
    slope_y, kink_x, kink_y = 300.0, 100.0, 250.0
    mid_x = (x_start + x_end) / 2
    return [x_start, y_center - slope_y,
            mid_x - kink_x, y_center,
            mid_x - kink_x, y_center + kink_y,
            mid_x + kink_x, y_center - kink_y,
            mid_x + kink_x, y_center,
            x_end, y_center + slope_y]


def _break_line_vertical(y_start: float, y_end: float, x_center: float) -> list[float]:
    """Same Z-shape rotated 90°, running along Y at X=x_center."""
    slope_x, kink_y, kink_x = 300.0, 100.0, 250.0
    mid_y = (y_start + y_end) / 2
    return [x_center - slope_x, y_start,
            x_center, mid_y - kink_y,
            x_center + kink_x, mid_y - kink_y,
            x_center - kink_x, mid_y + kink_y,
            x_center, mid_y + kink_y,
            x_center + slope_x, y_end]


def _gen_straight_stair(v: Mapping[str, Any]) -> VerticalGeometry:
    """直跑楼梯. Per-floor convention: 首层 open outline past the break line,
    标准层 double break with facing 上/下, 顶层 full flight with 下 only."""
    g = VerticalGeometry()
    direction, floor_type = float(v.get("direction") or 1), v.get("floorType") or "mid"
    calc = calc_straight_stair(v["stairwellWidth"], v["stairwellLength"],
                               v["floorHeight"], v.get("stepCountOverride"))
    fw, n, td = calc.flight_width, calc.total_steps, calc.tread_depth

    total_run = td * n
    w, h = total_run, fw
    g.bbox = (w, h)

    low_x = -w / 2 if direction > 0 else w / 2       # ascent starts at the LOW end
    high_x = -low_x

    # Cut ~1 m above the floor: break line at 55% of the run FROM THE START,
    # never before the 2nd riser.
    cut_step = max(2, math.floor(n * 0.55))
    cut_dist = cut_step * td
    cut_x = low_x + direction * cut_dist
    break_gap = min(150.0, cut_dist * 0.25, (total_run - cut_dist) * 0.25)

    far_x = cut_x if floor_type == "bottom" else high_x
    rail_inset = 60.0
    if floor_type == "bottom":
        g.lines.append(LineSeg(low_x, -h / 2, low_x, h / 2))       # first riser
    else:
        g.rects.append((-w / 2, -h / 2, w, h))
    g.lines.append(LineSeg(low_x, -h / 2, far_x, -h / 2))
    g.lines.append(LineSeg(low_x, h / 2, far_x, h / 2))
    g.lines.append(LineSeg(low_x, -h / 2 + rail_inset, far_x, -h / 2 + rail_inset))
    g.lines.append(LineSeg(low_x, h / 2 - rail_inset, far_x, h / 2 - rail_inset))

    for i in range(1, n + 1):
        x = -w / 2 + i * td
        dist = i * td if direction > 0 else (n - i) * td
        if floor_type == "bottom" and dist >= cut_dist:
            continue                       # above the section plane: void
        if floor_type == "bottom" and dist == 0:
            continue                       # first riser is the outline edge
        if floor_type == "mid" and abs(dist - cut_dist) < td * 0.5:
            continue                       # hidden under the break line
        g.lines.append(LineSeg(x, -h / 2, x, h / 2))

    if floor_type == "bottom":
        g.polylines.append(_break_line_vertical(-h / 2 - 200, h / 2 + 200, cut_x))
    elif floor_type == "mid":
        g.polylines.append(_break_line_vertical(-h / 2 - 200, h / 2 + 200, cut_x - break_gap))
        g.polylines.append(_break_line_vertical(-h / 2 - 200, h / 2 + 200, cut_x + break_gap))

    label_offset = 200.0
    if floor_type == "bottom":
        tail_x = low_x + direction * min(td, cut_dist * 0.4)
        g.arrows.append(Arrow(tail_x, 0, cut_x, 0, ARROW_HEAD))
        g.texts.append(TextPrim(low_x - direction * label_offset, 0, "上", None))
    elif floor_type == "mid":
        up_tail = low_x + direction * min(td, (cut_dist - break_gap) * 0.4)
        g.arrows.append(Arrow(up_tail, 0, cut_x - direction * break_gap, 0, ARROW_HEAD))
        g.texts.append(TextPrim(low_x - direction * label_offset, 0, "上", None))
        g.arrows.append(Arrow(high_x - direction * td, 0,
                              cut_x + direction * break_gap, 0, ARROW_HEAD))
        g.texts.append(TextPrim(high_x + direction * label_offset, 0, "下", None))
    else:
        # 顶层: no cut — 「下」 runs the whole way down.
        g.arrows.append(Arrow(high_x - direction * td, 0,
                              low_x + direction * td, 0, ARROW_HEAD))
        g.texts.append(TextPrim(high_x + direction * label_offset, 0, "下", None))
    return g


def _gen_u_stair(v: Mapping[str, Any]) -> VerticalGeometry:
    """双跑楼梯. Local frame: X across flights (left | 梯井 | right), Y along
    travel — steps at -Y, landing at +Y (canvas semantics, ported verbatim)."""
    g = VerticalGeometry()
    floor_type = v.get("floorType") or "mid"
    calc = calc_u_stair(v["stairwellWidth"], v["stairwellLength"], v["floorHeight"],
                        v.get("stairwellGap", 100), v.get("stepCountOverride"))
    fw, sw, n, td, ld = (calc.flight_width, calc.stairwell_gap,
                         int(calc.steps_per_flight), calc.tread_depth, calc.landing_depth)

    total_width = fw * 2 + sw
    flight_length = n * td
    total_length = flight_length + ld
    g.bbox = (total_width, total_length)

    left_left = -total_width / 2
    left_right = left_left + fw
    well_left, well_right = left_right, left_right + sw
    right_left, right_right = well_right, total_width / 2

    y_bottom = -total_length / 2
    steps_top = y_bottom + flight_length
    landing_center_y = steps_top + ld / 2
    path_left_x = (left_left + left_right) / 2
    path_right_x = (right_left + right_right) / 2

    g.rects.append((left_left, y_bottom, total_width, total_length))
    g.lines.append(LineSeg(well_left, y_bottom, well_left, steps_top))
    g.lines.append(LineSeg(well_right, y_bottom, well_right, steps_top))

    cut_step = math.floor(n * 0.55)
    cut_y_center = y_bottom + cut_step * td

    for i in range(1, n + 1):
        y = y_bottom + i * td
        if floor_type == "bottom" and y < cut_y_center:
            pass                            # 首层: left steps below the cut are void
        elif floor_type == "mid" and abs(y - cut_y_center) < td * 0.5:
            pass                            # 标准层: step under the break line gap
        else:
            g.lines.append(LineSeg(left_left, y, left_right, y))
        g.lines.append(LineSeg(right_left, y, right_right, y))   # always drawn

    if floor_type == "bottom":
        g.polylines.append(_break_line(left_left - 200, left_right + 200, cut_y_center))
    elif floor_type == "mid":
        g.polylines.append(_break_line(left_left - 200, left_right + 200, cut_y_center - 150))
        g.polylines.append(_break_line(left_left - 200, left_right + 200, cut_y_center + 150))

    if floor_type == "bottom":
        g.path_arrows.append([path_right_x, y_bottom,
                              path_right_x, landing_center_y,
                              path_left_x, landing_center_y,
                              path_left_x, cut_y_center])
        g.texts.append(TextPrim(path_right_x, y_bottom - 200, "上", None))
    elif floor_type == "mid":
        g.path_arrows.append([path_right_x, y_bottom,
                              path_right_x, landing_center_y,
                              path_left_x, landing_center_y,
                              path_left_x, cut_y_center + 150])
        g.texts.append(TextPrim(path_right_x, y_bottom - 200, "上", None))
        g.path_arrows.append([path_left_x, y_bottom, path_left_x, cut_y_center - 150])
        g.texts.append(TextPrim(path_left_x, y_bottom - 400, "下", None))
    else:
        g.path_arrows.append([path_left_x, y_bottom,
                              path_left_x, landing_center_y,
                              path_right_x, landing_center_y,
                              path_right_x, y_bottom])
        g.texts.append(TextPrim(path_left_x, y_bottom - 200, "下", None))
    return g


def _gen_elevator(v: Mapping[str, Any]) -> VerticalGeometry:
    """电梯: dashed shaft; car near the door (-Y side) with crossed diagonals;
    counterweight behind the car at +Y."""
    g = VerticalGeometry()
    sw, sd = float(v["shaftWidth"]), float(v["shaftDepth"])
    gap = 100.0
    cw_depth = min(200.0, sd * 0.1)
    cw_width = sw * 0.6
    car_width = sw - 2 * gap
    car_depth = sd - 3 * gap - cw_depth
    g.bbox = (sw, sd)

    x0, x1 = -sw / 2, sw / 2
    y0, y1 = -sd / 2, sd / 2
    for a, b, c, d in ((x0, y0, x1, y0), (x1, y0, x1, y1),
                       (x1, y1, x0, y1), (x0, y1, x0, y0)):
        g.dashed_lines.append(LineSeg(a, b, c, d))

    car_x_min, car_x_max = -car_width / 2, car_width / 2
    car_y_min = y0 + gap
    g.rects.append((car_x_min, car_y_min, car_width, car_depth))
    g.lines.append(LineSeg(car_x_min, car_y_min, car_x_max, car_y_min + car_depth))
    g.lines.append(LineSeg(car_x_min, car_y_min + car_depth, car_x_max, car_y_min))

    cw_x_min = -cw_width / 2
    cw_y_min = car_y_min + car_depth + gap
    g.rects.append((cw_x_min, cw_y_min, cw_width, cw_depth))
    return g


def _gen_escalator(v: Mapping[str, Any]) -> VerticalGeometry:
    """自动扶梯: length derived from floor height via the standard 30° angle."""
    g = VerticalGeometry()
    fw, fh = float(v["width"]), float(v["floorHeight"])
    direction = float(v.get("direction") or 1)
    angle = math.pi / 6
    step_depth, handrail_w, landing_len = 400.0, 200.0, 2500.0

    incline_len = fh / math.tan(angle)
    total_len = landing_len * 2 + incline_len
    step_width = fw - handrail_w * 2
    g.bbox = (total_len, fw)

    x0 = -total_len / 2
    x1 = x0 + landing_len                       # left comb-plate boundary
    x2 = x0 + landing_len + incline_len         # right comb-plate boundary
    x3 = x0 + total_len
    y0 = -fw / 2
    y_step_min = y0 + handrail_w
    y_step_max = y_step_min + step_width

    g.rects.append((x0, y0, total_len, fw))
    margin = 500.0
    g.rects.append((x0 + margin, y0, total_len - 2 * margin, handrail_w))
    g.rects.append((x0 + margin, y0 + fw - handrail_w, total_len - 2 * margin, handrail_w))
    g.lines.append(LineSeg(x1, y_step_min, x1, y_step_max))
    g.lines.append(LineSeg(x2, y_step_min, x2, y_step_max))
    num_steps = math.floor(incline_len / step_depth)
    if num_steps > 0:
        actual = incline_len / num_steps
        for i in range(1, num_steps):
            x = x1 + i * actual
            g.lines.append(LineSeg(x, y_step_min, x, y_step_max))
    g.lines.append(LineSeg(x0 + landing_len / 2, y_step_min, x0 + landing_len / 2, y_step_max))
    g.lines.append(LineSeg(x3 - landing_len / 2, y_step_min, x3 - landing_len / 2, y_step_max))

    start_x, end_x = (x1, x2) if direction > 0 else (x2, x1)
    g.arrows.append(Arrow(start_x, (y_step_min + y_step_max) / 2,
                          end_x, (y_step_min + y_step_max) / 2, ARROW_HEAD))
    return g


def _gen_steps(v: Mapping[str, Any]) -> VerticalGeometry:
    """台阶: parallel treads + boundary; direction arrow only above 3 risers."""
    g = VerticalGeometry()
    direction = float(v.get("direction") or 1)
    calc = calc_steps(v["stairwellWidth"], v["stairwellLength"],
                      v["floorHeight"], v.get("stepCountOverride"))
    fw, n, td = calc.flight_width, calc.total_steps, calc.tread_depth
    w, h = td * n, fw
    g.bbox = (w, h)
    g.rects.append((-w / 2, -h / 2, w, h))
    for i in range(1, n + 1):
        x = -w / 2 + i * td
        g.lines.append(LineSeg(x, -h / 2, x, h / 2))
    if n > 3:
        start_x = -w / 2 + td if direction > 0 else w / 2 - td
        end_x = w / 2 - td if direction > 0 else -w / 2 + td
        g.arrows.append(Arrow(start_x, 0, end_x, 0, ARROW_HEAD))
        g.texts.append(TextPrim((start_x + end_x) / 2, -120, "上", None))
    return g


def _gen_ramp(v: Mapping[str, Any]) -> VerticalGeometry:
    """坡道: boundary + edge rails + ascent arrow annotated with the slope."""
    g = VerticalGeometry()
    direction = float(v.get("direction") or 1)
    w, h = float(v["rampLength"]), float(v["rampWidth"])
    g.bbox = (w, h)
    g.rects.append((-w / 2, -h / 2, w, h))
    rail_inset = 60.0
    g.lines.append(LineSeg(-w / 2, -h / 2 + rail_inset, w / 2, -h / 2 + rail_inset))
    g.lines.append(LineSeg(-w / 2, h / 2 - rail_inset, w / 2, h / 2 - rail_inset))
    margin = min(w * 0.15, 600.0)
    start_x = -w / 2 + margin if direction > 0 else w / 2 - margin
    end_x = w / 2 - margin if direction > 0 else -w / 2 + margin
    g.arrows.append(Arrow(start_x, 0, end_x, 0, ARROW_HEAD))
    pct = round(float(v.get("slopePercent") or 0) * 10) / 10
    g.texts.append(TextPrim((start_x + end_x) / 2, -h / 2 - 120, f"i={pct}%", None))
    return g


_GENERATORS = {
    "stair_straight": _gen_straight_stair,
    "stair_u": _gen_u_stair,
    "elevator": _gen_elevator,
    "escalator": _gen_escalator,
    "steps": _gen_steps,
    "ramp": _gen_ramp,
}


def generate_vertical_geometry(rec: Mapping[str, Any]) -> VerticalGeometry:
    kind = str(rec.get("kind") or "")
    gen = _GENERATORS.get(kind)
    if gen is None:
        raise ValueError(f"unknown vertical kind '{kind}' "
                         f"(expected one of {', '.join(_GENERATORS)})")
    return gen(rec)


def vertical_bbox_size(rec: Mapping[str, Any]) -> tuple[float, float]:
    """(width, length) of the local bbox in mm — mirrors verticalBBoxSize()."""
    return generate_vertical_geometry(rec).bbox


# ── placement: local mm -> canvas px -> plan mm frame ──────────────────────

@dataclass
class PlacedVertical:
    id: str
    kind: str
    floor_type: str
    center_mm: Point2
    rotation_deg: float
    bbox_pts: list[Point2]
    lines: list[tuple[Point2, Point2]]
    dashed: list[tuple[Point2, Point2]]
    rects: list[list[Point2]]
    arrows: list[tuple[Point2, Point2, float]]       # tail, head, head length (mm)
    polylines: list[list[Point2]]
    path_arrows: list[list[Point2]]                  # arrowhead at the last point
    texts: list[tuple[Point2, str]]


def _canvas_mapper(plan, rec: Mapping[str, Any]):
    """local (lx, ly) mm -> canvas px. Konva rotation: clockwise degrees on the
    y-down canvas; the group scale (mm -> px) cancels against frame.pt's scale,
    so only rotation survives here."""
    th = math.radians(float(rec.get("rotation") or 0))
    c, s = math.cos(th), math.sin(th)
    k = 1.0 / plan.frame.scale
    cx, cy = float(rec.get("x") or 0), float(rec.get("y") or 0)

    def to_mm(lx: float, ly: float) -> Point2:
        px = cx + (lx * c - ly * s) * k
        py = cy + (lx * s + ly * c) * k
        return plan.frame.pt(px, py)

    return to_mm


def place_vertical(plan, rec: Mapping[str, Any]) -> PlacedVertical:
    geo = generate_vertical_geometry(rec)
    to_mm = _canvas_mapper(plan, rec)
    bw, bh = geo.bbox
    placed = PlacedVertical(
        id=str(rec.get("id") or ""), kind=str(rec.get("kind") or ""),
        floor_type=str(rec.get("floorType") or ""),
        center_mm=to_mm(0.0, 0.0),
        rotation_deg=float(rec.get("rotation") or 0),
        bbox_pts=[to_mm(-bw / 2, -bh / 2), to_mm(bw / 2, -bh / 2),
                  to_mm(bw / 2, bh / 2), to_mm(-bw / 2, bh / 2)],
        lines=[(to_mm(l.x1, l.y1), to_mm(l.x2, l.y2)) for l in geo.lines],
        dashed=[(to_mm(l.x1, l.y1), to_mm(l.x2, l.y2)) for l in geo.dashed_lines],
        rects=[[to_mm(x, y), to_mm(x + w, y), to_mm(x + w, y + h), to_mm(x, y + h)]
               for x, y, w, h in geo.rects],
        arrows=[(to_mm(a.x1, a.y1), to_mm(a.x2, a.y2), a.head) for a in geo.arrows],
        polylines=[[to_mm(p[2 * i], p[2 * i + 1]) for i in range(len(p) // 2)]
                   for p in geo.polylines],
        path_arrows=[[to_mm(p[2 * i], p[2 * i + 1]) for i in range(len(p) // 2)]
                     for p in geo.path_arrows],
        texts=[(to_mm(t.x, t.y), t.text) for t in geo.texts],
    )
    return placed


def iter_verticals(plan) -> Iterable[tuple[str, Mapping[str, Any]]]:
    return (plan.raw.get("verticals") or {}).items()


# ── multi-file position matching ────────────────────────────────────────────

def vertical_rows(plan) -> list[dict[str, Any]]:
    """One digest row per vertical: placement + the rooms it lands in."""
    from shapely.geometry import Point

    from floorplan_verticals import vertical_bbox_size

    labels_by_face: dict[str, list[str]] = {}
    for room in plan.rooms.values():
        if room.face is not None:
            labels_by_face.setdefault(room.face.id, []).append(room.label_text or "")

    rows = []
    for vid, rec in iter_verticals(plan):
        placed = place_vertical(plan, rec)
        # footprint dims come from the LOCAL bbox: rotation-independent, so the
        # same stair rotated differently in two exports still matches
        bw, bh = vertical_bbox_size(rec)
        cx, cy = placed.center_mm
        containing = [face for face in plan.faces
                      if face.polygon.contains(Point(cx, cy))]
        rooms = sorted(dict.fromkeys(label for face in containing
                                     for label in labels_by_face.get(face.id, [])))
        rows.append({
            "id": vid, "kind": placed.kind, "floor_type": placed.floor_type,
            "center_mm": placed.center_mm, "rotation_deg": placed.rotation_deg,
            "bbox_w_mm": round(bw, 3), "bbox_h_mm": round(bh, 3),
            "area_m2": bw * bh / 1e6,
            "rooms": rooms,
            "in_face": bool(containing),      # inside a wall-bounded face, labeled or not
        })
    return rows


def match_groups(named_plans: Sequence[tuple[str, Any]]) -> list[dict[str, Any]]:
    """Group verticals across files by kind + derived footprint (bbox from
    StairCalculator). Deliberately NOT keyed on floorType: exports of the same
    stair on different storeys (首层/标准层/顶层) must pair up."""
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for name, plan in named_plans:
        for row in vertical_rows(plan):
            key = (row["kind"], round(row["bbox_w_mm"], 3), round(row["bbox_h_mm"], 3))
            entry = groups.setdefault(key, {"kind": row["kind"],
                                            "bbox_mm": (row["bbox_w_mm"], row["bbox_h_mm"]),
                                            "items": []})
            entry["items"].append({"file": name, **row})
    return list(groups.values())


# ── CLI: match vertical positions across several exports ───────────────────

def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page (GBK); our output mixes
    # CJK labels with °/²/× — force UTF-8 so printing never dies mid-table.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or any(a in ("-h", "--help") for a in argv):
        print("usage: python scripts/floorplan_verticals.py <plan.json> [more.json ...]\n"
              "prints each file's verticals (position, rooms) and pairs the same\n"
              "stair across files by kind + derived footprint")
        return 2 if not argv else 0

    from floorplan_io import load_floorplan

    named = []
    for path in argv:
        plan = load_floorplan(path)
        named.append((path, plan))
        print(f"== {path}")
        rows = vertical_rows(plan)
        if not rows:
            print("   no verticals")
        for r in rows:
            cx, cy = r["center_mm"]
            where = "/".join(r["rooms"]) or ("(inside a face, no labels)"
                                             if r["in_face"] else "—")
            print(f"   {r['id'][:8]} {r['kind']:<14} {r['floor_type'] or '—':<6} "
                  f"center ({cx:>9.1f}, {cy:>9.1f}) mm  rot {r['rotation_deg']:>6.1f}°  "
                  f"bbox {r['bbox_w_mm']:.0f}×{r['bbox_h_mm']:.0f}  "
                  f"{r['area_m2']:.2f} m²  rooms: {where}")
        print()

    print("== cross-file matches (same kind + derived footprint)")
    matched = 0
    for g in match_groups(named):
        if len(g["items"]) < 2:
            continue
        matched += 1
        files = ", ".join(it["file"] for it in g["items"])
        w, h = g["bbox_mm"]
        print(f"   {g['kind']} {w:.0f}×{h:.0f} mm → {files}")
    if not matched:
        print("   none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
