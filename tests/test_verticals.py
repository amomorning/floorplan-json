"""Per-kind vertical-circulation drawing + multi-file position matching.

Written BEFORE the implementation (TDD). The expected numbers mirror the
editor's own `VerticalGeometryService` + `StairCalculator` (model space, mm,
local origin at the bbox centre): step counts from the target riser 165 /
min tread 260 / min landing 1200, break line at 55% of the run, elevator car
gap 100 / counterweight `min(200, 10% depth)`, escalator at 30°.
"""

import math
from pathlib import Path

import pytest

from floorplan_io import load_floorplan
from floorplan_verticals import (calc_straight_stair, calc_steps, calc_u_stair,
                                 generate_vertical_geometry, match_groups,
                                 place_vertical, vertical_rows)

ASSETS = Path(__file__).resolve().parent.parent / "assets"
STAIRWELL_ONLY = ASSETS / "stairwell-only.json"

pytestmark = pytest.mark.skipif(not STAIRWELL_ONLY.exists(),
                                reason="stairwell-only sample not available")


def straight(**over):
    rec = {"kind": "stair_straight", "stairwellWidth": 1500, "stairwellLength": 4800,
           "floorHeight": 3000, "direction": 1, "floorType": "mid"}
    rec.update(over)
    return generate_vertical_geometry(rec)


# ── StairCalculator (bidirectional derivation) ─────────────────────────────

def test_straight_stair_calc_matches_ts_source():
    # Real export 2: override 12 steps in a 4560 stairwell → exact tread fill.
    c = calc_straight_stair(1200, 4560, 3000, 12)
    assert (c.total_steps, c.steps_per_flight) == (12, 12)
    assert c.flight_width == 1200 and c.landing_depth == 1200
    assert c.tread_depth == pytest.approx(280.0)
    assert c.riser_height == pytest.approx(250.0)

    # Stairwell-only export: 3000/165 → 18 risers, tread clamped at 260.
    c = calc_straight_stair(1500, 4800, 3000, None)
    assert c.total_steps == 18
    assert c.landing_depth == 1500                    # = flight width, not leftover
    assert c.tread_depth == pytest.approx(260.0)      # (4800-1500)/18=183 → clamped


def test_u_stair_calc_matches_ts_source():
    c = calc_u_stair(2400, 4800, 3000, 100, None)
    assert c.flight_width == pytest.approx(1150)      # (2400-100)/2
    assert (c.total_steps, c.steps_per_flight) == (18, 9)   # evened
    assert c.landing_depth == 1200                    # max(flightWidth, MIN_LANDING)
    assert c.tread_depth == pytest.approx(400.0)      # (4800-1200)/9


def test_steps_calc_has_no_landing():
    c = calc_steps(1200, 1200, 600, None)
    assert c.flight_width == 1200 and c.landing_depth == 0
    assert c.total_steps == 4                         # round(600/165)
    assert c.tread_depth == pytest.approx(300.0)


# ── per-kind local primitives ──────────────────────────────────────────────

def test_straight_stair_floor_types_change_the_drawing():
    n, td = 18, 260.0
    mid, bottom, top = straight(), straight(floorType="bottom"), straight(floorType="top")

    assert mid.bbox == (td * n, 1500.0)
    assert len(mid.rects) == 1                        # full outline on mid/top
    assert len(mid.polylines) == 2                    # double break line at ±150
    assert [t.text for t in mid.texts] == ["上", "下"]
    assert len(mid.arrows) == 2
    # 18 treads minus the one hidden under the break line
    assert len(mid.lines) == 2 + 2 + 17

    # 首层: open outline (first riser line instead of a rect), treads stop at
    # the cut (9*260=2340 → risers 9..18 are void), one break line, 「上」 only.
    assert bottom.rects == []
    assert len(bottom.lines) == 1 + 2 + 2 + 8
    assert len(bottom.polylines) == 1
    assert [t.text for t in bottom.texts] == ["上"]

    # 顶层: full flight, no cut, 「下」 the whole way.
    assert len(top.polylines) == 0
    assert [t.text for t in top.texts] == ["下"]
    arrow = top.arrows[0]
    assert arrow.x1 > 0 and arrow.x2 < 0              # high end → low end


def test_straight_stair_direction_points_to_the_high_end():
    up, down = straight(direction=1), straight(direction=-1)
    first_up = up.lines[0]                            # first riser at the LOW end
    assert first_up.x1 == pytest.approx(-up.bbox[0] / 2)
    assert down.arrows[0].x1 > 0                      # ascent starts from +w/2


def test_u_stair_layout():
    rec = {"kind": "stair_u", "stairwellWidth": 2400, "stairwellLength": 4800,
           "floorHeight": 3000, "stairwellGap": 100, "floorType": "mid"}
    g = generate_vertical_geometry(rec)
    assert g.bbox == (2400.0, 4800.0)                 # 2*1150+100 x 9*400+1200
    assert len(g.rects) == 1                          # outer boundary
    assert len(g.lines) == 2 + 8 + 9                  # well sides + 8 left + 9 right
    assert len(g.polylines) == 2                      # double break on the left flight
    assert len(g.path_arrows) == 2                    # 上 and 下 paths
    assert sorted(t.text for t in g.texts) == ["上", "下"]

    top = generate_vertical_geometry({**rec, "floorType": "top"})
    assert len(top.lines) == 2 + 9 + 9                # no step hidden by the cut
    assert len(top.polylines) == 0 and len(top.path_arrows) == 1


def test_elevator_car_and_counterweight():
    rec = {"kind": "elevator", "shaftWidth": 1600, "shaftDepth": 1500}
    g = generate_vertical_geometry(rec)
    assert g.bbox == (1600.0, 1500.0)
    assert len(g.dashed_lines) == 4                   # shaft outline is dashed
    assert len(g.rects) == 2                          # car + counterweight
    assert len(g.lines) == 2                          # car crossed diagonals
    car_x, car_y, car_w, car_h = g.rects[0]
    assert (car_x, car_y, car_w, car_h) == (-700.0, -650.0, 1400.0, 1050.0)
    cw_x, cw_y, cw_w, cw_h = g.rects[1]
    assert (cw_y, cw_w, cw_h) == (500.0, 960.0, 150.0)  # behind the car at +Y


def test_escalator_arrow_follows_direction():
    rec = {"kind": "escalator", "width": 1000, "floorHeight": 3000, "direction": 1}
    incline = 3000 / math.tan(math.pi / 6)
    g = generate_vertical_geometry(rec)
    assert g.bbox[0] == pytest.approx(5000 + incline)
    assert g.bbox[1] == pytest.approx(1000.0)
    assert len(g.rects) == 3                          # outer + 2 handrail belts
    assert len(g.lines) == 2 + 11 + 2                 # combs + steps + cover plates
    assert g.arrows[0].x1 < g.arrows[0].x2            # direction=1: up at +x
    rev = generate_vertical_geometry({**rec, "direction": -1})
    assert rev.arrows[0].x1 > rev.arrows[0].x2


def test_steps_draw_arrow_only_above_three_risers():
    rec = {"kind": "steps", "stairwellWidth": 1200, "stairwellLength": 1200,
           "floorHeight": 600, "direction": 1}
    g = generate_vertical_geometry(rec)
    assert len(g.lines) == 4                          # 4 tread lines
    assert len(g.arrows) == 1 and [t.text for t in g.texts] == ["上"]

    small = generate_vertical_geometry({**rec, "stepCountOverride": 2})
    assert len(small.lines) == 2 and small.arrows == [] and small.texts == []


def test_ramp_annotates_slope_not_treads():
    rec = {"kind": "ramp", "rampLength": 3000, "rampWidth": 1200,
           "slopePercent": 8.33, "direction": 1}
    g = generate_vertical_geometry(rec)
    assert g.bbox == (3000.0, 1200.0)
    assert len(g.lines) == 2                          # edge guide rails, no treads
    assert [t.text for t in g.texts] == ["i=8.3%"]
    assert g.arrows[0].x1 < g.arrows[0].x2
    rev = generate_vertical_geometry({**rec, "direction": -1})
    assert rev.arrows[0].x1 > rev.arrows[0].x2


# ── placement: local canvas frame -> plan mm frame ─────────────────────────

def test_placement_mirrors_canvas_local_y_into_mm():
    """The local frame is authored on the y-down canvas: local +y must land on
    mm -y (the same handedness trap as the door-swing rule)."""
    plan = load_floorplan(STAIRWELL_ONLY)
    rec = plan.raw["verticals"]["dad02fb0-183d-4f49-b093-e3f6c4ab99bf"]
    placed = place_vertical(plan, rec)

    assert placed.kind == "stair_straight"
    assert placed.center_mm == (0.0, 0.0)             # rec at px (0,0), scale 1
    (x0, y0), (x1, y1) = placed.bbox_pts[0], placed.bbox_pts[2]
    assert (x0, x1) == pytest.approx((-2340.0, 2340.0))
    assert (y0, y1) == pytest.approx((750.0, -750.0))  # local -750 (canvas top) → mm top

    # the same plan kept in the canvas frame agrees in x, mirrors in y
    down = load_floorplan(STAIRWELL_ONLY, y_up=False)
    placed_down = place_vertical(down, rec)
    assert placed_down.bbox_pts[0] == pytest.approx((-2340.0, -750.0))


def test_placement_rotation_follows_the_editor():
    """Konva rotation is clockwise degrees on the y-down canvas: rotation=-90
    sends local +x to canvas up, which is mm +y after the flip."""
    plan = load_floorplan(STAIRWELL_ONLY)
    rec = {"kind": "ramp", "x": 0, "y": 0, "rotation": -90,
           "rampLength": 3000, "rampWidth": 1200, "slopePercent": 8.0, "direction": 1}
    placed = place_vertical(plan, rec)
    assert placed.center_mm == (0.0, 0.0)
    (x0, y0), (x1, y1) = placed.bbox_pts[0], placed.bbox_pts[2]
    assert (x0, y0) == pytest.approx((-600.0, -1500.0))   # local (-1500,-600)... rotated
    assert (x1, y1) == pytest.approx((600.0, 1500.0))
    # arrow ran along local x → now runs along mm y
    tail, head, _ = placed.arrows[0]
    assert (tail[0], head[0]) == pytest.approx((0.0, 0.0))
    assert abs(head[1] - tail[1]) > 1000


def test_placement_uses_plan_frame_scale():
    from test_floorplan_io import apartment
    plan = load_floorplan(apartment())
    rec = plan.raw["verticals"]["v1"]                 # elevator at px (200,120), S=25
    placed = place_vertical(plan, rec)
    assert placed.center_mm == (5000.0, 4500.0)       # frame.pt(200, 120)


# ── multi-file position matching ────────────────────────────────────────────

def test_vertical_rows_report_position_and_rooms():
    plan = load_floorplan(STAIRWELL_ONLY)
    rows = vertical_rows(plan)
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "stair_straight" and row["floor_type"] == "mid"
    assert row["center_mm"] == (0.0, 0.0)
    assert (row["bbox_w_mm"], row["bbox_h_mm"]) == (4680.0, 1500.0)
    assert row["rooms"] == []                         # stairwell-only: face, no room records


def test_match_groups_pair_same_stair_across_files():
    a = load_floorplan(STAIRWELL_ONLY)
    b = load_floorplan(STAIRWELL_ONLY)
    groups = match_groups([("a.json", a), ("b.json", b)])
    assert len(groups) == 1
    files = [item["file"] for item in groups[0]["items"]]
    assert files == ["a.json", "b.json"]
    assert groups[0]["kind"] == "stair_straight"


def test_match_groups_separate_different_stairs():
    from test_floorplan_io import apartment
    data = apartment()
    data["verticals"]["v2"]["stepCountOverride"] = 14  # different run → different stair
    a = load_floorplan(STAIRWELL_ONLY)
    b = load_floorplan(data)
    groups = match_groups([("a.json", a), ("b.json", b)])
    assert all(len(g["items"]) == 1 for g in groups)   # nothing pairs up
    assert {g["kind"] for g in groups} == {"stair_straight", "elevator"}


# ── report hooks ─────────────────────────────────────────────────────────────

def test_svg_draws_verticals_layer():
    from floorplan_report import write_svg
    import tempfile, os
    plan = load_floorplan(STAIRWELL_ONLY)
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "v.svg")
        write_svg(plan, out)
        svg = Path(out).read_text(encoding="utf-8")
    assert '<g id="verticals"' in svg
    assert "上" in svg or "下" in svg                 # stair labels rendered


def test_svg_skips_layer_when_no_verticals():
    from floorplan_report import write_svg
    from test_floorplan_io import apartment
    import tempfile, os
    data = apartment()
    data.pop("verticals")
    plan = load_floorplan(data)
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "v.svg")
        write_svg(plan, out)
        svg = Path(out).read_text(encoding="utf-8")
    assert '<g id="verticals">' not in svg
