"""Handedness audit for every canvas-authored entity beyond door swings.

Rule #10 (`direction` is a y-down canvas side flag) is not door-specific: the
same mirror separates the editor's canvas frame from the reader's y-up mm
frame for `railingSide`, columns/furniture local frames + rotation, axis-grid
axes, and text rotation. These tests pin the corrected conventions.
"""

import math

import pytest
from shapely.geometry import Polygon

from floorplan_io import load_floorplan, local_points
from test_floorplan_io import S, _matrix, apartment


def railing_plan(side=1, y_up=True):
    """Blank-canvas plan with one straight railing along +x, scale 1."""
    data = {
        "version": "1.0.0", "exportedAt": "2026-01-01T00:00:00.000Z",
        "nodes": {"n1": {"id": "n1", "x": 0, "y": 0, "connectedWallIds": ["r1"]},
                  "n2": {"id": "n2", "x": 2500, "y": 0, "connectedWallIds": ["r1"]}},
        "walls": {"r1": {"id": "r1", "startNodeId": "n1", "endNodeId": "n2",
                         "thickness": 100, "type": "railing", "railingSide": side}},
        "openings": {}, "columns": {}, "rooms": {}, "verticals": {},
        "furniture": {}, "texts": {}, "axisGrids": {},
        "imageTransform": {"a": 1, "b": 0, "c": 0, "d": 1, "e": 0, "f": 0},
        "metadata": {},
    }
    return load_floorplan(data, y_up=y_up)


# ── railingSide: one-sided band (thin-line convention), frame-aware ────────

def test_railing_band_hugs_the_canvas_left_side():
    """Editor: offset curve on the canvas-left of the chain (railingSide=1).
    Chain runs +x, so canvas-left is visually below; the y-up band must land
    on mm -y and the y-down band on +y — same visual flank in both frames."""
    band = railing_plan(side=1).railing_band("r1")
    assert band.area == pytest.approx(100 * 2500)     # thickness × length
    minx, miny, maxx, maxy = band.bounds
    assert (minx, maxx) == pytest.approx((0.0, 2500.0))
    assert (miny, maxy) == pytest.approx((-100.0, 0.0))   # below the line (mm)

    band_down = railing_plan(side=1, y_up=False).railing_band("r1")
    _, miny_d, _, maxy_d = band_down.bounds
    assert (miny_d, maxy_d) == pytest.approx((0.0, 100.0))  # mirrored: same flank


def test_railing_side_minus_one_flips_the_flank():
    band = railing_plan(side=-1).railing_band("r1")
    _, miny, _, maxy = band.bounds
    assert (miny, maxy) == pytest.approx((0.0, 100.0))    # above the line (mm)


def test_railing_solid_stays_symmetric_for_quantities():
    """`wall_solid` mirrors the editor's IFC path (`buildPresentationWallRings`
    = symmetric bufferChain); only the DRAW band is one-sided."""
    plan = railing_plan(side=1)
    solid = plan.wall_solid("railing")
    _, miny, _, maxy = solid.bounds
    assert (miny, maxy) == pytest.approx((-50.0, 50.0))   # centred on the line
    assert solid.area == pytest.approx(100 * 2500)


def test_railing_band_drawn_in_svg():
    from floorplan_report import write_svg
    import tempfile, os
    plan = railing_plan(side=1)
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "r.svg")
        write_svg(plan, out)
        svg = open(out, encoding="utf-8").read()
    assert 'class="railing-band"' in svg


# ── columns / furniture: rotated local frames must route through canvas ────

def test_local_points_matches_rect_to_corners_in_canvas_frame():
    """Ground truth = TS `rectToCorners` evaluated on canvas px (y-down).
    In the y-down frame `frame.pt` is identity×scale, so local_points must
    reproduce that formula exactly; the y-up result is its y mirror."""
    rec = {"x": 100, "y": 120, "rotation": 45}
    w, h = 400, 600
    corners = [(w / 2, h / 2), (-w / 2, h / 2), (-w / 2, -h / 2), (w / 2, -h / 2)]

    placed_down = local_points(railing_plan(y_up=False), rec, corners)
    th = math.radians(45)
    c, s = math.cos(th), math.sin(th)
    expected = [(100 + x * c - y * s, 120 + x * s + y * c) for x, y in corners]
    assert [(pytest.approx(px), pytest.approx(py)) for px, py in placed_down] == \
           [(pytest.approx(ex), pytest.approx(ey)) for ex, ey in expected]

    placed_up = local_points(railing_plan(y_up=True), rec, corners)
    for (x_dn, y_dn), (x_up, y_up) in zip(placed_down, placed_up):
        assert x_up == pytest.approx(x_dn)                    # scale-1 canvas: x unchanged
        assert y_up == pytest.approx(-y_dn)                   # blank canvas: y mirrors about 0


def test_old_rect_recipe_misorientates_rotated_columns():
    """The recipes-§10 rect() used to rotate the UNMIRRORED local corners in mm
    algebra — a different polygon from the editor's for w≠h at 45°."""
    rec = {"x": 100, "y": 120, "rotation": 45}
    w, h = 400, 600
    corners = [(w / 2, h / 2), (-w / 2, h / 2), (-w / 2, -h / 2), (w / 2, -h / 2)]
    plan = railing_plan(y_up=True)

    fixed = Polygon(local_points(plan, rec, corners))
    t = math.radians(45)
    c, s = math.cos(t), math.sin(t)
    legacy = Polygon([(100 + x * c - y * s, -120 + x * s + y * c)
                      for x, y in corners])              # anchor via frame.pt, rotate in mm
    assert fixed.symmetric_difference(legacy).area > 1e5   # genuinely different


def test_furniture_flip_keeps_footprint_but_is_recorded():
    """Konva `scaleX = flipped ? -1 : 1` mirrors the LOCAL x axis: a centred
    rectangle footprint is unchanged, and `local_points` accepts the flip so
    symbol drawing can honour it."""
    rec = {"x": 100, "y": 120, "rotation": 30, "flipped": True}
    plan = railing_plan(y_up=True)
    plain = local_points(plan, rec, [(200, 0), (-200, 0)])
    flipped = local_points(plan, rec, [(200, 0), (-200, 0)], flipped=True)
    assert flipped[0] == pytest.approx(plain[1])          # x ends swapped
    assert flipped[1] == pytest.approx(plain[0])


# ── axis grids: aligned_axes must agree with uv_from_px ────────────────────

def test_aligned_axes_are_the_uv_frame_basis():
    """uv_from_px returns coordinates in the grid frame; its mm basis is the
    canvas axis MIRRORED (flip), not the naive (cos, sin)."""
    plan = load_floorplan({**apartment(), "imageTransform": _matrix(rot=math.pi / 2)})
    (ux, uy), (vx, vy) = plan.frame.aligned_axes()
    u, v = plan.frame.uv_from_px(10, 0)
    assert (u, v) == pytest.approx((ux * 10 * S, uy * 10 * S))   # basis reproduces uv
    assert (ux, uy) == pytest.approx((0.0, -1.0), abs=1e-9)      # flipped canvas x-axis
    assert (vx, vy) == pytest.approx((-1.0, 0.0), abs=1e-9)      # flipped canvas y-axis
