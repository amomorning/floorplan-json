"""Tests for the FloorPlan JSON WRITER (generated layout -> konva import).

Written BEFORE the implementation (TDD). Every expectation here is a rule the
editor enforces on load, read from its source (not guessed):

- ``utils/floorplanImport.ts``   ``parseFloorplanImport``: nodes required, the
  other maps default to ``{}``; a non-zero ``metadata`` means "there was a
  background image" and raises a warning on a vector-only import.
- ``store/useCanvasStore`` + ``utils/blankCanvasView``: a blank canvas has the
  identity transform, ONE WORLD UNIT = 1 mm, ``backgroundWidth/Height = 0``.
- ``components/toolbar/Sidebar``: room area = ``face.area * scale**2 / 1e6``,
  with ``face.area`` computed in raw world units.
- ``services/RoomService``: ``extractRooms`` nodes walls at every mutual
  intersection (sub-segments inherit the parent wallId) and
  ``findRoomFaceByWallIds`` matches a room by EXACT set equality of wall ids
  (no tolerance).
- ``OpeningGeometryService.openingToWorldCoords``: ``position`` is a fraction
  of the ANCHOR wall's own arc, so a T-junction must split the through wall.
"""

import json
import math
from pathlib import Path

import pytest
from shapely.geometry import Point

from floorplan_io import catmull_rom, load_floorplan
from floorplan_write import (
    ARC_STEP_DEG,
    IDENTITY,
    WallCurve,
    arc,
    build_document,
    check_importable,
    curve,
    line,
    rooms_to_plan,
    save_floorplan,
)

NINE_TABLES = ("nodes", "walls", "openings", "columns", "rooms", "verticals",
               "furniture", "texts", "axisGrids")


def doc_of(d):
    """Raw dict form accepted by both build_document and check_importable."""
    return d if isinstance(d, dict) else d.to_dict()


# --- helpers ---------------------------------------------------------------

def square_wall(center, size, wall_type="exterior", thickness=300):
    cx, cy = center
    h = size / 2
    pts = [(cx - h, cy - h), (cx + h, cy - h), (cx + h, cy + h), (cx - h, cy + h)]
    return [(pts[i], pts[(i + 1) % 4], wall_type, thickness) for i in range(4)]


def two_room_segments():
    """A 6 m x 4 m box split by one interior wall into 3 m x 4 m halves.

    Interior wall endpoints sit in the MIDDLE of the top and bottom facade
    walls (T-junctions) - the through walls must be split there.
    """
    return [
        ((0, 0), (6000, 0), "exterior", 300),
        ((6000, 0), (6000, 4000), "exterior", 300),
        ((6000, 4000), (0, 4000), "exterior", 300),
        ((0, 4000), (0, 0), "exterior", 300),
        ((3000, 0), (3000, 4000), "interior", 200),
    ]


# --- 1. document shape: what parseFloorplanImport requires -----------------

def test_document_has_the_nine_tables_and_version():
    doc = doc_of(build_document(two_room_segments()))
    assert doc["version"] == "1.0.0"
    for t in NINE_TABLES:
        assert isinstance(doc[t], dict), t
    assert isinstance(doc["exportedAt"], str) and doc["exportedAt"].endswith("Z")


def test_blank_import_uses_mm_world_units_and_no_phantom_background():
    """Vector-only import: identity transform, 1 unit = 1 mm, no background."""
    doc = doc_of(build_document(two_room_segments()))
    assert doc["imageTransform"] == dict(IDENTITY)
    assert doc["metadata"] == {"imageWidth": 0, "imageHeight": 0}


def test_ids_are_unique_and_records_carry_their_own_id():
    doc = doc_of(build_document(two_room_segments()))
    for t in NINE_TABLES:
        ids = list(doc[t])
        assert len(ids) == len(set(ids)), t
        for i, rec in doc[t].items():
            assert rec["id"] == i
    all_ids = [i for t in NINE_TABLES for i in doc[t]]
    assert len(all_ids) == len(set(all_ids))


def test_every_reference_resolves():
    doc = doc_of(build_document(two_room_segments()))
    nodes, walls = doc["nodes"], doc["walls"]
    for w in walls.values():
        assert w["startNodeId"] in nodes and w["endNodeId"] in nodes
        p, q = nodes[w["startNodeId"]], nodes[w["endNodeId"]]
        assert (p["x"], p["y"]) != (q["x"], q["y"]), "zero-length wall"
    for r in doc["rooms"].values():
        for wid in r["wallIds"]:
            assert wid in walls
    # connectedWallIds is a cache the editor never recomputes on load: it must
    # agree with walls[] (degree computation reads it before any edit).
    deg = {nid: 0 for nid in nodes}
    for w in walls.values():
        deg[w["startNodeId"]] += 1
        deg[w["endNodeId"]] += 1
    for nid, n in nodes.items():
        assert sorted(n["connectedWallIds"]) == sorted(
            wid for wid, w in walls.items()
            if nid in (w["startNodeId"], w["endNodeId"]))
        assert len(n["connectedWallIds"]) == deg[nid]


def test_node_and_wall_records_use_only_editor_fields():
    doc = doc_of(build_document(two_room_segments()))
    node_keys = {"id", "x", "y", "connectedWallIds"}
    wall_keys = {"id", "startNodeId", "endNodeId", "thickness", "type"}
    for n in doc["nodes"].values():
        assert set(n) == node_keys
    for w in doc["walls"].values():
        assert set(w) == wall_keys
        assert w["type"] in {"exterior", "interior", "curtain_wall", "railing",
                             "brick_wall", "level_change"}


# --- 2. node merging / splitting ---------------------------------------------

def test_coincident_endpoints_merge_into_one_node():
    doc = doc_of(build_document(two_room_segments()))
    # 4 corners + 2 T-junction points
    assert len(doc["nodes"]) == 6
    xs = sorted((n["x"], n["y"]) for n in doc["nodes"].values())
    assert len(set(xs)) == len(xs), "two nodes share one coordinate"


def test_near_coincident_endpoints_merge_at_the_editor_key_precision():
    """RoomService.nodeWalls keys coordinates at round(x*1000)/1000."""

    def jitter(segs, eps):
        out = []
        for (a, b, t, th) in segs:
            out.append((((a[0] + eps, a[1] + eps)), (b[0] - eps, b[1] - eps),
                        t, th))
        return out

    doc = doc_of(build_document(jitter(two_room_segments(), 0.0002)))
    assert len(doc["nodes"]) == 6


def test_t_junction_splits_the_through_wall():
    """Facade walls must be split at x = 3000 so each piece is a wall."""
    doc = doc_of(build_document(two_room_segments()))
    top = sorted(
        (w for w in doc["walls"].values()
         if doc["nodes"][w["startNodeId"]]["y"] == 0
         and doc["nodes"][w["endNodeId"]]["y"] == 0),
        key=lambda w: doc["nodes"][w["startNodeId"]]["x"])
    assert len(top) == 2
    lengths = []
    for w in top:
        a, b = doc["nodes"][w["startNodeId"]], doc["nodes"][w["endNodeId"]]
        lengths.append(abs(b["x"] - a["x"]))
    assert lengths == [3000, 3000]


def test_crossing_walls_are_split_at_their_intersection():
    segs = [((0, 2000), (6000, 2000), "interior", 200),
            ((3000, 0), (3000, 4000), "interior", 200)]
    doc = doc_of(build_document(segs))
    assert len(doc["walls"]) == 4
    assert len(doc["nodes"]) == 5  # 4 ends + the crossing


def test_split_pieces_keep_type_thickness_and_get_a_canonical_direction():
    """Type and thickness survive the split. Storage direction is NOT kept:
    every straight wall is stored lower-left -> upper-right so that a line
    of walls always chains (previous end == next start) for cross-node
    openings — regardless of how the generator drew it."""
    segs = [((6000, 0), (0, 0), "exterior", 240),        # drawn right-to-left
            ((3000, 0), (3000, 4000), "interior", 200)]
    doc = doc_of(build_document(segs))
    facade = [w for w in doc["walls"].values() if w["type"] == "exterior"]
    assert len(facade) == 2
    assert all(w["thickness"] == 240 for w in facade)
    assert {(doc["nodes"][w["startNodeId"]]["x"],
             doc["nodes"][w["endNodeId"]]["x"]) for w in facade} == {(0.0, 3000.0),
                                                                (3000.0, 6000.0)}


def test_collinear_overlapping_walls_of_the_same_type_are_deduplicated():
    """Two generators both emit the shared edge; one wall must survive."""
    a = ((0, 0), (6000, 0), "exterior", 300)
    b = ((0, 0), (6000, 0), "exterior", 300)
    doc = doc_of(build_document([a, b]))
    assert len(doc["walls"]) == 1


def test_collinear_pieces_that_only_touch_are_merged():
    """0-3000 and 3000-6000 with nothing attached at 3000: one wall."""
    segs = [((0, 0), (3000, 0), "exterior", 300),
            ((3000, 0), (6000, 0), "exterior", 300)]
    doc = doc_of(build_document(segs))
    assert len(doc["walls"]) == 1 and len(doc["nodes"]) == 2


def test_walls_with_different_type_or_thickness_never_merge():
    segs = [((0, 0), (3000, 0), "exterior", 300),
            ((3000, 0), (6000, 0), "brick_wall", 240)]
    doc = doc_of(build_document(segs))
    assert len(doc["walls"]) == 2


def test_zero_length_and_degenerate_segments_are_dropped():
    segs = two_room_segments() + [((900, 900), (900, 900), "interior", 200),
                                  ((100, 100), (100.00001, 100.00002), "interior", 200)]
    doc = doc_of(build_document(segs))
    assert not any(n["x"] == 900 for n in doc["nodes"].values())


def test_input_units_can_be_metres():
    """The same plan authored in metres comes out in mm world units."""
    m_segs = [((a[0] / 1000, a[1] / 1000), (b[0] / 1000, b[1] / 1000), ty, th)
              for a, b, ty, th in two_room_segments()]
    m_segs = [(a, b, ty) for a, b, ty, _ in m_segs]      # default thickness, mm
    doc = doc_of(build_document(m_segs, units="m"))
    corner = [n for n in doc["nodes"].values() if (n["x"], n["y"]) == (6000, 4000)]
    assert len(corner) == 1
    assert all(w["thickness"] == (300 if w["type"] == "exterior" else 200)
               for w in doc["walls"].values())


# --- 3. faces / rooms: exact set equality is the ONLY runtime match ---------

def test_faces_are_extracted_from_the_wall_graph():
    plan = build_document(two_room_segments())
    assert len(plan.faces) == 2
    assert sorted(f.area_m2 for f in plan.faces) == [12.0, 12.0]


def test_rooms_bind_to_faces_by_exact_wall_id_set():
    rooms = [{"label": "卧室A", "color": "#8DCBEB", "face": 0},
             {"label": "卧室B", "color": "#8DCBEB", "face": 1}]
    doc = doc_of(build_document(two_room_segments(), rooms=rooms))
    assert len(doc["rooms"]) == 2
    for r in doc["rooms"].values():
        assert r["label"].startswith("卧室")
        assert set(r["color"]) == set("#8DCBEB")
    ids = [set(r["wallIds"]) for r in doc["rooms"].values()]
    assert len(ids) == 2 and ids[0] != ids[1]


def test_room_by_interior_point_binds_the_face_containing_it():
    rooms = [{"label": "A", "point": (1500, 2000), "color": "#8DCBEB"},
             {"label": "B", "point": (4500, 2000), "color": "#E085F2"}]
    doc = doc_of(build_document(two_room_segments(), rooms=rooms))
    by_label = {r["label"]: r for r in doc["rooms"].values()}
    assert len(by_label) == 2
    assert by_label["A"]["color"] == "#8DCBEB"


def test_room_by_interior_point_binds_an_l_shaped_face():
    """Canvas frame (y DOWN): a 6 x 6 m box holding an L and two rectangles.

        y 0-2000    : top strip, 6.0 x 2.0 m  = 12 m2 (rectangle, 5 walls)
        y 2000-6000 : bottom strip with a notch cut from its lower-left:
                      x 0-4000 / y 2000-4000 =  8 m2 (rectangle, 4 walls)
                      the rest is the L      = 16 m2 (6 walls)
    """
    segs = [
        ((0, 0), (6000, 0), "exterior", 300), ((6000, 0), (6000, 6000), "exterior", 300),
        ((6000, 6000), (0, 6000), "exterior", 300), ((0, 6000), (0, 0), "exterior", 300),
        ((0, 2000), (6000, 2000), "interior", 200),
        ((4000, 2000), (4000, 4000), "interior", 200),
        ((0, 4000), (4000, 4000), "interior", 200),
    ]
    rooms = [{"label": "客厅", "point": (3000, 5000)},      # the L (lower part)
             {"label": "卧室", "point": (2000, 3000)},      # notch rectangle
             {"label": "厨房", "point": (3000, 1000)}]      # top strip
    doc = doc_of(build_document(segs, rooms=rooms))
    by_label = {r["label"]: r for r in doc["rooms"].values()}
    assert set(by_label) == {"客厅", "卧室", "厨房"}
    assert len(by_label["客厅"]["wallIds"]) == 6   # the L
    assert len(by_label["卧室"]["wallIds"]) == 4
    assert len(by_label["厨房"]["wallIds"]) == 5   # its long edge is split at x=4000
    plan = load_floorplan(doc)
    areas = {r.label_text: round(r.area_m2, 3) for r in plan.rooms.values()}
    assert areas == {"客厅": 16.0, "卧室": 8.0, "厨房": 12.0}


def test_faces_inside_faces_are_all_extracted():
    """A walled courtyard inside a room: two bounded faces (the ring band
    the room occupies, and the courtyard) — the exterior is unbounded."""
    segs = (square_wall((5000, 5000), 10000)
            + [((2500, 2500), (7500, 2500), "interior", 200),
               ((7500, 2500), (7500, 7500), "interior", 200),
               ((7500, 7500), (2500, 7500), "interior", 200),
               ((2500, 7500), (2500, 2500), "interior", 200)])
    plan = build_document(segs)
    assert len(plan.faces) == 2
    assert sorted(f.area_m2 for f in plan.faces) == [25.0, 75.0]


def test_dangling_wall_is_kept_but_creates_no_face():
    segs = two_room_segments() + [((3000, 2000), (5000, 2000), "interior", 200)]
    plan = build_document(segs)
    assert len(plan.faces) == 2          # the stub closes no new face
    # the dangling stub stays a real wall (the editor keeps it too)
    stub = [w for w in plan.walls.values()
            if {(plan.nodes[w["startNodeId"]]["x"], plan.nodes[w["startNodeId"]]["y"],
                 plan.nodes[w["endNodeId"]]["x"], plan.nodes[w["endNodeId"]]["y"])}
            == {(3000.0, 2000.0, 5000.0, 2000.0)}]
    assert len(stub) == 1 and stub[0]["type"] == "interior"


def test_room_point_outside_every_face_is_reported():
    rooms = [{"label": "x", "point": (90000, 90000)}]
    with pytest.raises(ValueError, match="outside every face"):
        build_document(two_room_segments(), rooms=rooms)


def test_room_label_defaults_to_the_colour_preset():
    rooms = [{"point": (1500, 2000), "color": "#3D58B3"},
             {"point": (4500, 2000), "color": "#46A770"}]
    doc = doc_of(build_document(two_room_segments(), rooms=rooms))
    labels = sorted(r["label"] for r in doc["rooms"].values())
    assert labels == sorted(["卫生间", "厨房"])


# --- 4. openings ---------------------------------------------------------------

def test_door_is_positioned_by_arc_fraction_of_its_anchor_wall():
    segs = two_room_segments()
    openings = [{"wall": ((3000, 0), (3000, 4000)), "type": "door",
                 "center": (3000, 2000), "width": 900}]
    doc = doc_of(build_document(segs, openings=openings))
    assert len(doc["openings"]) == 1
    op = next(iter(doc["openings"].values()))
    w = doc["walls"][op["wallId"]]
    a = doc["nodes"][w["startNodeId"]]
    b = doc["nodes"][w["endNodeId"]]
    assert (a["x"], a["y"], b["x"], b["y"]) == (3000, 0, 3000, 4000)
    assert op["position"] == pytest.approx((2000 - 450) / 4000)
    assert op["width"] == 900 and op["type"] == "door"
    assert op["hingeSide"] in ("start", "end")
    assert op["direction"] in (1, -1)


def test_opening_that_crosses_a_node_spans_both_walls():
    """Door centred on the T-junction x=3000 y=0 of a split facade."""
    segs = two_room_segments()
    openings = [{"wall": ((0, 0), (6000, 0)), "type": "window",
                 "center": (3000, 0), "width": 1200}]
    doc = doc_of(build_document(segs, openings=openings))
    assert len(doc["openings"]) == 1
    op = next(iter(doc["openings"].values()))
    assert len(op["spanWallIds"]) == 2
    assert op["spanWallIds"][0] == op["wallId"]
    # span walls are continuous and share the same type + thickness
    walls = [doc["walls"][i] for i in op["spanWallIds"]]
    assert len({(w["type"], w["thickness"]) for w in walls}) == 1
    assert walls[0]["endNodeId"] == walls[1]["startNodeId"]


def test_opening_span_is_independent_of_wall_storage_direction():
    """Walls may be stored either way round. Whatever the anchor, the cut
    must cover x in [2400, 3600] with the full 1200 mm (reader-verified),
    spanWallIds[0] must be the anchor, and the chain must be continuous."""
    for facade in (
        [((0, 0), (3000, 0), "exterior", 300), ((3000, 0), (6000, 0), "exterior", 300)],
        [((3000, 0), (0, 0), "exterior", 300), ((6000, 0), (3000, 0), "exterior", 300)],
        [((3000, 0), (0, 0), "exterior", 300), ((3000, 0), (6000, 0), "exterior", 300)],
        [((0, 0), (3000, 0), "exterior", 300), ((6000, 0), (3000, 0), "exterior", 300)],
    ):
        segs = facade + [((3000, 0), (3000, 4000), "exterior", 300)]
        openings = [{"wall": ((0, 0), (6000, 0)), "type": "window",
                     "center": (3000, 0), "width": 1200}]
        doc = doc_of(build_document(segs, openings=openings))
        (op,) = doc["openings"].values()
        assert len(op["spanWallIds"]) == 2 and op["spanWallIds"][0] == op["wallId"], facade
        chain = [doc["walls"][i] for i in op["spanWallIds"]]
        assert len({(w["type"], w["thickness"]) for w in chain}) == 1
        assert {chain[0]["endNodeId"], chain[0]["startNodeId"]} & \
               {chain[1]["endNodeId"], chain[1]["startNodeId"]}
        plan = load_floorplan(doc)
        (oid, og), = plan.openings.items()
        assert og.effective_width_mm == pytest.approx(1200.0), facade
        assert not og.clamped, facade
        xs = sorted(p[0] for p in (og.start_mm, og.end_mm))
        assert xs == pytest.approx([2400.0, 3600.0]), facade


def test_partially_overlapping_collinear_walls_leave_one_wall():
    """Two generators emit the same edge with different extents."""
    segs = [((0, 0), (6000, 0), "exterior", 300), ((3000, 0), (6000, 0), "exterior", 300)]
    doc = doc_of(build_document(segs))
    assert len(doc["walls"]) == 1 and len(doc["nodes"]) == 2
    segs = [((0, 0), (3000, 0), "exterior", 300), ((3000, 0), (6000, 0), "exterior", 300),
            ((1500, 0), (4500, 0), "exterior", 300)]
    doc = doc_of(build_document(segs))
    assert len(doc["walls"]) == 1, "overlapping same-type pieces must fuse"


def test_same_geometry_different_type_keeps_both_walls():
    """A facade segment re-emitted as interior by another generator is NOT a
    duplicate: the editor keeps both (and trims the weaker one)."""
    segs = [((0, 0), (6000, 0), "exterior", 300), ((0, 0), (6000, 0), "interior", 200)]
    doc = doc_of(build_document(segs))
    assert len(doc["walls"]) == 2
    assert sorted(w["type"] for w in doc["walls"].values()) == ["exterior", "interior"]


def test_opening_wider_than_its_wall_is_rejected():
    segs = two_room_segments()
    openings = [{"wall": ((3000, 0), (3000, 4000)), "type": "door",
                 "center": (3000, 2000), "width": 5000}]
    with pytest.raises(ValueError, match="wider"):
        build_document(segs, openings=openings)


def test_opening_with_no_wall_under_it_is_rejected():
    openings = [{"wall": ((0, 0), (6000, 0)), "type": "door",
                 "center": (100, 100), "width": 900}]
    with pytest.raises(ValueError, match="no wall"):
        build_document(two_room_segments(), openings=openings)


def test_door_leaf_points_into_the_served_room():
    """`direction` is a canvas-frame side flag. The reader's swing_normal
    must point at the room named by ``swing_into``."""
    segs = two_room_segments()
    rooms = [{"label": "走廊", "point": (1500, 2000)},
             {"label": "卧室", "point": (4500, 2000)}]
    for served in ("走廊", "卧室"):
        openings = [{"wall": ((3000, 0), (3000, 4000)), "type": "door",
                     "center": (3000, 2000), "width": 900, "swing_into": served}]
        written = build_document(segs, openings=openings, rooms=rooms)
        plan = load_floorplan(written.to_dict())
        (oid, op), = plan.openings.items()
        tip = op.leaf_tip()
        # the arc opens toward swing_normal: from the leaf tip to the hinge
        room = next(r for r in plan.rooms.values() if r.label_text == served)
        assert room.face.polygon.buffer(1).contains(Point(*tip)), served


def test_window_does_not_get_a_hinge_side():
    openings = [{"wall": ((3000, 0), (3000, 4000)), "type": "window",
                 "center": (3000, 2000), "width": 1500}]
    doc = doc_of(build_document(two_room_segments(), openings=openings))
    (op,) = doc["openings"].values()
    assert "hingeSide" not in op


def test_openings_on_a_wall_no_longer_than_the_opening_are_rejected():
    with pytest.raises(ValueError, match="wider"):
        build_document([((0, 0), (800, 0), "exterior", 300)],
                       openings=[{"wall": ((0, 0), (800, 0)), "type": "door",
                                  "center": (400, 0), "width": 900}])


def test_opening_types_are_validated():
    with pytest.raises(ValueError, match="type"):
        build_document(two_room_segments(),
                       openings=[{"wall": ((3000, 0), (3000, 4000)),
                                  "type": "cat_flap", "center": (3000, 2000),
                                  "width": 900}])


def test_direction_can_be_given_directly_and_is_normalised():
    openings = [{"wall": ((3000, 0), (3000, 4000)), "type": "door",
                 "center": (3000, 2000), "width": 900, "direction": 1}]
    doc = doc_of(build_document(two_room_segments(), openings=openings))
    (op,) = doc["openings"].values()
    assert op["direction"] == 1
    (op,) = doc_of(build_document(two_room_segments(),
                                  openings=[dict(openings[0], direction=-1)]))["openings"].values()
    assert op["direction"] == -1


# --- 5. check_importable: the editor's import verdict, replicated -----------

def test_check_passes_on_a_document_the_writer_produced():
    res = check_importable(doc_of(build_document(two_room_segments())))
    assert res.clean, res.report()
    assert res.faces == 2


def test_check_reports_the_truth_about_rvd_style_fake_calibration():
    """A document with a scaled transform but NO background: the editor keeps
    the transform, and room areas come out in px^2 * s^2 - which is right ONLY
    if positions are really pixels. If a generator wrote mm positions and a
    10 mm/px transform, areas are 100x too large."""
    doc = json.loads(json.dumps(doc_of(build_document(two_room_segments()))))
    doc["imageTransform"] = {"a": 10, "b": 0, "c": 0, "d": 10, "e": 0, "f": 0}
    doc["metadata"] = {"imageWidth": 1320, "imageHeight": 1050}
    res = check_importable(doc)
    assert not res.ok
    # node (6000, 4000) would read as 60 m x 42 m: impossible on a 13.2 m image
    assert "units_transform_mismatch" in res.codes


def test_check_rejects_missing_nodes_table():
    doc = json.loads(json.dumps(doc_of(build_document(two_room_segments()))))
    del doc["nodes"]
    res = check_importable(doc)
    assert not res.ok
    assert "missing_nodes" in res.codes


def test_check_counts_broken_references_like_the_editor():
    doc = json.loads(json.dumps(doc_of(build_document(two_room_segments()))))
    w = next(iter(doc["walls"].values()))
    w["startNodeId"] = "ghost"
    res = check_importable(doc)
    assert res.ok and not res.clean          # the editor imports it, with a notice
    assert res.broken["walls"] == 1
    assert any("墙引用的端点节点缺失" in w for w in res.warnings)


def test_check_flags_a_room_whose_wall_ids_do_not_equal_a_face():
    doc = json.loads(json.dumps(doc_of(build_document(
        two_room_segments(),
        rooms=[{"point": (1500, 2000)}, {"point": (4500, 2000)}]))))
    r = next(iter(doc["rooms"].values()))
    r["wallIds"] = r["wallIds"][:-1]
    res = check_importable(doc)
    assert res.ok and not res.clean          # loads, but that room is never drawn
    assert res.unmatched_rooms == 1
    assert "room_face_unmatched" in {c for c, _ in res.defects}


def test_check_rejects_non_object_entity_maps():
    doc = json.loads(json.dumps(doc_of(build_document(two_room_segments()))))
    doc["walls"] = []
    res = check_importable(doc)
    assert not res.ok
    assert "entity_map_not_object" in res.codes


def test_check_flags_zero_length_walls_and_duplicate_node_coordinates():
    doc = json.loads(json.dumps(doc_of(build_document(two_room_segments()))))
    n1, n2 = list(doc["nodes"])[:2]
    doc["nodes"][n2]["x"] = doc["nodes"][n1]["x"]
    doc["nodes"][n2]["y"] = doc["nodes"][n1]["y"]
    res = check_importable(doc)
    assert res.ok and not res.clean
    codes = {c for c, _ in res.defects}
    assert "coincident_nodes" in codes and "zero_length_wall" in codes


def test_check_accepts_hand_written_minimal_json():
    """What a generator produces without our writer at all."""
    doc = {
        "version": "1.0.0",
        "nodes": {"a": {"id": "a", "x": 0, "y": 0}, "b": {"id": "b", "x": 5000, "y": 0},
                  "c": {"id": "c", "x": 5000, "y": 4000}, "d": {"id": "d", "x": 0, "y": 4000}},
        "walls": {f"w{i}": {"id": f"w{i}", "startNodeId": s, "endNodeId": e,
                            "thickness": 300, "type": "exterior"}
                  for i, (s, e) in enumerate([("a", "b"), ("b", "c"), ("c", "d"), ("d", "a")])},
        "openings": {},
        "rooms": {"r": {"id": "r", "wallIds": ["w0", "w1", "w2", "w3"], "label": "房间"}},
    }
    res = check_importable(doc)
    assert res.clean, res.report()
    assert res.faces == 1 and res.matched_rooms == 1


def test_check_passes_the_skill_own_samples_and_a_real_export():
    """These are genuine editor exports: positions ARE pixels and the scale IS
    calibrated, so they are importable as-is (the dialog just notes that the
    background image itself is not in the file)."""
    here = Path(__file__).resolve().parent.parent / "assets"
    for name in ("sample-floorplan.json", "reference-floorplan.json",
                 "stairwell-only.json"):
        res = check_importable(json.loads((here / name).read_text(encoding="utf-8")))
        assert res.ok, f"{name}: {res.report()}"
    # calibrated exports: positions are image pixels -> the background notice
    for name in ("sample-floorplan.json", "reference-floorplan.json"):
        res = check_importable(json.loads((here / name).read_text(encoding="utf-8")))
        assert res.backgroundMeta is not None, name
        assert any("底图" in w for w in res.warnings), name
    # a blank-canvas export has the exact shape a generator should produce
    res = check_importable(json.loads((here / "stairwell-only.json").read_text(encoding="utf-8")))
    assert res.backgroundMeta is None and res.scale == 1.0
    assert not any("底图" in w for w in res.warnings)


def test_check_agrees_with_the_reader_on_faces_and_room_area():
    doc = doc_of(build_document(two_room_segments(),
                               rooms=[{"point": (1500, 2000), "label": "A"},
                                      {"point": (4500, 2000), "label": "B"}]))
    doc = json.loads(json.dumps(doc))
    res = check_importable(doc)
    plan = load_floorplan(doc)
    assert res.faces == len(plan.faces)
    by = {r.label_text: r.area_m2 for r in plan.rooms.values()}
    assert sorted(by.values()) == sorted(f["area_m2"] for f in res.face_list)
    assert by == {f["label"]: f["area_m2"] for f in res.face_list if f["label"]}


# --- 6. rooms_to_plan: the tiled-layout convenience --------------------------

def test_rectangular_tiling_yields_exterior_interior_and_rooms():
    polys = [((0, 0), (3000, 0), (3000, 4000), (0, 4000)),
             ((3000, 0), (6000, 0), (6000, 4000), (3000, 4000))]
    doc = rooms_to_plan(polys, labels=["卧室A", "卧室B"],
                        colors=["#8DCBEB", "#8DCBEB"])
    assert len(doc.rooms) == 2 and len(doc.faces) == 2
    types = sorted(w["type"] for w in doc.walls.values())
    assert types == ["exterior"] * 6 + ["interior"] * 1
    assert check_importable(doc.to_dict()).clean


def test_shared_edges_are_interior_and_outline_edges_are_exterior():
    polys = [((0, 0), (3000, 0), (3000, 4000), (0, 4000)),
             ((3000, 0), (6000, 0), (6000, 4000), (3000, 4000)),
             ((0, 4000), (6000, 4000), (6000, 7000), (0, 7000))]
    doc = rooms_to_plan(polys, labels=["A", "B", "C"])
    interior = [w for w in doc.walls.values() if w["type"] == "interior"]
    assert len(interior) == 3  # A|B, and the long C edge split at x=3000
    for w in interior:
        assert w["thickness"] == 200
    for w in doc.walls.values():
        if w["type"] == "exterior":
            assert w["thickness"] == 300


def test_rooms_to_plan_handles_l_shaped_and_non_rectangular_rooms():
    """Four L-tetrominoes tiling a 6 x 6 m square (1.5 m cells), found by
    search — every room is 9 m2 with an 8-wall boundary. Rings come straight
    from a grid union, so they carry redundant collinear vertices: the writer
    must not turn those into nodes."""
    polys = [
        [(0, 1500), (0, 3000), (0, 4500), (1500, 4500), (1500, 3000), (1500, 1500),
         (3000, 1500), (3000, 0), (1500, 0), (0, 0)],
        [(3000, 1500), (3000, 3000), (3000, 4500), (4500, 4500), (4500, 3000),
         (4500, 1500), (6000, 1500), (6000, 0), (4500, 0), (3000, 0)],
        [(1500, 1500), (1500, 3000), (1500, 4500), (0, 4500), (0, 6000), (1500, 6000),
         (3000, 6000), (3000, 4500), (3000, 3000), (3000, 1500)],
        [(4500, 1500), (4500, 3000), (4500, 4500), (3000, 4500), (3000, 6000),
         (4500, 6000), (6000, 6000), (6000, 4500), (6000, 3000), (6000, 1500)],
    ]
    doc = rooms_to_plan(polys, labels=["a", "b", "c", "d"])
    res = check_importable(doc.to_dict())
    assert res.ok, res.report()
    assert len(doc.faces) == 4
    assert sorted(f.area_m2 for f in doc.faces) == [9.0] * 4
    # every wall is on some face boundary, no two walls share a geometry
    on_faces = set()
    for r in doc.rooms.values():
        on_faces |= set(r["wallIds"])
    assert len(on_faces) == len(doc.walls)
    geoms = {tuple(sorted(((doc.nodes[w["startNodeId"]]["x"], doc.nodes[w["startNodeId"]]["y"]),
                           (doc.nodes[w["endNodeId"]]["x"], doc.nodes[w["endNodeId"]]["y"]))))
             for w in doc.walls.values()}
    assert len(geoms) == len(doc.walls)
    # the 4 rings carry 40 vertices, many collinear-redundant: those must NOT
    # become nodes (only real junctions / corners do)
    assert len(doc.nodes) < 40
    assert all(1 <= len(n["connectedWallIds"]) <= 4 for n in doc.nodes.values())


def test_rooms_to_plan_is_shift_and_scale_invariant():
    base = [((0, 0), (3000, 0), (3000, 4000), (0, 4000)),
            ((3000, 0), (6000, 0), (6000, 4000), (3000, 4000))]
    shifted = [[(x + 12345.678, y - 9876.543) for x, y in p] for p in base]
    doc = rooms_to_plan(shifted, labels=["A", "B"])
    assert check_importable(doc.to_dict()).clean
    assert len(doc.nodes) == 6


def test_rooms_to_plan_accepts_shapely_polygons_and_metres():
    from shapely.geometry import box
    polys = [box(0, 0, 3, 4), box(3, 0, 6, 4)]
    doc = rooms_to_plan(polys, labels=["A", "B"], units="m")
    assert len(doc.faces) == 2
    assert any(n["x"] == 6000 for n in doc.nodes.values())


def test_rooms_to_plan_accepts_a_dict_of_rings():
    polys = {"卧室A": [(0, 0), (3000, 0), (3000, 4000), (0, 4000)],
             "卧室B": [(3000, 0), (6000, 0), (6000, 4000), (3000, 4000)]}
    doc = rooms_to_plan(polys)
    assert sorted(r["label"] for r in doc.rooms.values()) == ["卧室A", "卧室B"]


def test_rooms_to_plan_adds_doors_on_requested_edges():
    polys = [((0, 0), (3000, 0), (3000, 4000), (0, 4000)),
             ((3000, 0), (6000, 0), (6000, 4000), (3000, 4000))]
    doc = rooms_to_plan(polys, labels=["走廊", "卧室"],
                        doors=[("走廊", "卧室", 0.5, 900, "卧室")])
    assert len(doc.openings) == 1
    (op,) = doc.openings.values()
    assert op["width"] == 900
    plan = load_floorplan(doc.to_dict())
    [adj] = plan.room_adjacency()
    assert adj.passable


def test_rooms_to_plan_rejects_gaps_and_overlaps_beyond_tolerance():
    """A 200 mm slit: areas still add up (no overlap), so only the topology
    (two disconnected pieces) reveals it."""
    polys = [((0, 0), (3000, 0), (3000, 4000), (0, 4000)),
             ((3200, 0), (6000, 0), (6000, 4000), (3200, 4000))]
    with pytest.raises(ValueError, match="gap"):
        rooms_to_plan(polys, labels=["A", "B"])
    # a 100 mm overlap is caught by the double-counted area
    polys = [((0, 0), (3100, 0), (3100, 4000), (0, 4000)),
             ((3000, 0), (6000, 0), (6000, 4000), (3000, 4000))]
    with pytest.raises(ValueError, match="overlap"):
        rooms_to_plan(polys, labels=["A", "B"])
    # sub-tolerance slivers are snapped shut
    polys = [((0, 0), (3000.4, 0), (3000.4, 4000), (0, 4000)),
             ((3000, 0), (6000, 0), (6000, 4000), (3000, 4000))]
    doc = rooms_to_plan(polys, labels=["A", "B"])
    assert len(doc.nodes) == 6 and len(doc.faces) == 2


def test_rooms_to_plan_separate_blocks_need_opt_in():
    polys = [((0, 0), (3000, 0), (3000, 4000), (0, 4000)),
             ((6000, 0), (9000, 0), (9000, 4000), (6000, 4000))]
    with pytest.raises(ValueError, match="gap"):
        rooms_to_plan(polys, labels=["A", "B"])
    doc = rooms_to_plan(polys, labels=["A", "B"], connected=False)
    assert check_importable(doc.to_dict()).clean
    assert len(doc.faces) == 2
    assert all(w["type"] == "exterior" for w in doc.walls.values())


def test_rooms_to_plan_rejects_an_uncovered_courtyard():
    """A ring of rooms around an empty middle: the hole must be declared."""
    outer = 10000
    north = [(0, 0), (outer, 0), (outer, 3000), (0, 3000)]
    south = [(0, 7000), (outer, 7000), (outer, 10000), (0, 10000)]
    west = [(0, 3000), (3000, 3000), (3000, 7000), (0, 7000)]
    east = [(7000, 3000), (10000, 3000), (10000, 7000), (7000, 7000)]
    polys = [north, south, west, east]
    with pytest.raises(ValueError, match="hole"):
        rooms_to_plan(polys, labels=["N", "S", "W", "E"])
    doc = rooms_to_plan(polys, labels=["N", "S", "W", "E"], allow_holes=True)
    assert check_importable(doc.to_dict()).clean
    # 4 rooms + the courtyard face (x 3000-7000, y 3000-7000 = 16 m2)
    assert len(doc.faces) == 5
    courtyard = [f for f in doc.faces if f.contains((5000, 5000))]
    assert len(courtyard) == 1 and courtyard[0].area_m2 == 16.0
    # the courtyard is nobody's room: all 4 rooms are bound to the ring faces.
    # N / S have their long edge split at x = 3000 and 7000 -> 6 walls each.
    assert sorted(len(r["wallIds"]) for r in doc.rooms.values()) == [4, 4, 6, 6]
    # the courtyard face itself is claimed by no room record
    assert all(set(r["wallIds"]) != courtyard[0].wall_ids for r in doc.rooms.values())


def test_rooms_to_plan_allows_unbounded_or_open_layouts_when_asked():
    """Not every generator tiles a closed outline (e.g. an open-ended plan or
    a fragment); the facade classification must not be a precondition."""
    polys = [((0, 0), (3000, 0), (3000, 4000), (0, 4000))]
    doc = rooms_to_plan(polys, labels=["A"], exterior=False)
    assert all(w["type"] == "interior" for w in doc.walls.values())


def test_rooms_to_plan_auto_colours_by_label_keyword():
    polys = [((0, 0), (3000, 0), (3000, 4000), (0, 4000)),
             ((3000, 0), (6000, 0), (6000, 4000), (3000, 4000))]
    doc = rooms_to_plan(polys, labels=["主卧", "厨房"])
    by = {r["label"]: r["color"] for r in doc.rooms.values()}
    assert by == {"主卧": "#8DCBEB", "厨房": "#46A770"}


def test_rooms_to_plan_window_on_the_outline():
    polys = [((0, 0), (3000, 0), (3000, 4000), (0, 4000))]
    doc = rooms_to_plan(polys, labels=["卧室"],
                        windows=[("卧室", (0, 0), (3000, 0), 0.5, 1500)])
    (op,) = doc.openings.values()
    assert op["type"] == "window" and op["width"] == 1500
    assert check_importable(doc.to_dict()).clean


# --- 8. curve walls -----------------------------------------------------------
#
# The editor stores NO curve geometry: a curve wall is a straight wall between
# two nodes carrying curveMode "curve"; the editor rebuilds the curve with a
# centripetal Catmull-Rom over the chain (utils/curve.ts), open chains clamping
# their phantom end points. So the writer's job is to place control nodes the
# editor will draw as the intended curve, and to node the plan so that every
# junction is a shared node (SplitWallCommand: "a split on a curve wall inserts
# a control point ON the sampled curve").

S = 3000.0          # arc radius used throughout
C = (S, S)          # its centre


def on_circle(p, c=C, r=S, tol=2e-3):   # nodes are keyed at 0.001 mm
    return abs(math.hypot(p[0] - c[0], p[1] - c[1]) - r) <= tol


def spans_canvas(doc):
    """Sampled wall centrelines in the canvas frame (editor buildWallSpans)."""
    plan = load_floorplan(doc, y_up=False)
    return {wid: list(w.centerline.coords) for wid, w in plan.walls.items()}


def node_xy(doc, wid, which):
    n = doc["nodes"][doc["walls"][wid][which]]
    return (n["x"], n["y"])


# -- 8.1 primitives and records ------------------------------------------------

def test_arc_control_points_lie_on_the_circle_at_screen_clockwise_angles():
    """Canvas frame: y down, so increasing angle runs clockwise on screen
    (the editor's own convention for `rotation`)."""
    a = arc(C, S, 0, 90, "exterior", step_deg=30)
    assert isinstance(a, WallCurve)
    assert len(a.points) == 4
    assert a.points[0] == pytest.approx((C[0] + S, C[1]))        # 0°   -> +x
    assert a.points[-1] == pytest.approx((C[0], C[1] + S))       # 90°  -> +y (down)
    assert all(on_circle(p) for p in a.points)
    assert a.type == "exterior" and a.thickness is None and not a.closed


def test_arc_emits_one_curve_wall_per_control_edge_with_chain_params_on_each():
    doc = doc_of(build_document([arc(C, S, 0, 90, "exterior", step_deg=30)]))
    assert len(doc["walls"]) == 3 and len(doc["nodes"]) == 4
    for w in doc["walls"].values():
        assert w["type"] == "exterior" and w["thickness"] == 300
        assert w["curveMode"] == "curve"
        # chain-level params are resolved from the chain's FIRST wall; writing
        # them on every wall makes that choice immaterial
        assert w["curveTension"] == pytest.approx(0.95) and w["curveSegments"] == 16
        assert "hingeSide" not in w
    # consecutive walls share their control nodes
    used = []
    for w in doc["walls"].values():
        used += [node_xy(doc, w["id"], "startNodeId"), node_xy(doc, w["id"], "endNodeId")]
    assert all(on_circle(p) for p in used)
    assert len(doc["nodes"]) == len(set(used))


def test_arc_default_step_keeps_radial_deviation_below_a_tenth_of_a_percent():
    """Measured: dev ≈ 2.3e-5 · r · step²; at 6° that is 0.08% of r."""
    assert ARC_STEP_DEG == 6.0
    for r in (600.0, 3000.0, 12000.0):
        doc = doc_of(build_document([arc((0.0, 0.0), r, 20, 110, "exterior")]))
        worst = max(abs(math.hypot(x, y) - r)
                    for pts in spans_canvas(doc).values() for x, y in pts)
        assert worst <= 0.001 * r + 0.5, (r, worst)


def test_arc_step_is_adjusted_so_control_edges_never_become_slivers():
    """A 6° step on r = 100 gives 10 mm chords; the step widens instead."""
    tiny = arc((0, 0), 100.0, 0, 120, "interior")
    step = math.degrees(2 * math.asin(40.0 / 200.0))          # 23.07° on r = 100
    # edges round DOWN so the realized step never drops below the minimum
    assert len(tiny.points) - 1 == math.floor(120 / step + 1e-9) == 5
    assert all(math.dist(p, q) >= 40.0 for p, q in zip(tiny.points, tiny.points[1:]))
    small = arc((0, 0), 100.0, 0, 8, "interior").points          # too short to subdivide
    assert len(small) == 2
    assert small[0] == pytest.approx((100.0, 0.0))
    assert small[1] == pytest.approx((100.0 * math.cos(math.radians(8)), 100.0 * math.sin(math.radians(8))))


def test_arc_rejects_degenerate_input():
    with pytest.raises(ValueError, match="radius"):
        arc((0, 0), 0, 0, 90, "exterior")
    with pytest.raises(ValueError, match="type"):
        arc((0, 0), 500, 0, 90, "glass")
    with pytest.raises(ValueError, match="step"):
        arc((0, 0), 500, 0, 90, "exterior", step_deg=0)


def test_full_circle_is_a_closed_curve_chain():
    doc = doc_of(build_document([arc(C, S, 0, 360, "interior", step_deg=15)]))
    assert len(doc["walls"]) == 24 and len(doc["nodes"]) == 24
    plan = load_floorplan(doc, y_up=False)
    assert plan.curve_chains() and len(plan.curve_chains()[0]) == 24
    (face,) = plan.faces
    assert face.area_m2 == pytest.approx(math.pi * 9.0, rel=2e-3)
    assert len(face.wall_ids) == 24


def test_curve_through_explicit_points_and_its_validation():
    pts = [(0, 0), (1200, 500), (2600, 300), (3800, 0)]
    doc = doc_of(build_document([curve(pts, "railing", tension=1.2, segments=24,
                                       railing_side=-1)]))
    assert len(doc["walls"]) == 3
    for w in doc["walls"].values():
        assert w["curveTension"] == pytest.approx(1.2) and w["curveSegments"] == 24
        assert w["railingSide"] == -1 and w["thickness"] == 80
    for bad in ([(0, 0)], [(0, 0), (0, 0), (5, 5)], [(0, 0), (500, 500), (500, 500)]):
        with pytest.raises(ValueError):
            curve(bad, "interior")
    assert len(curve([(0, 0), (500, 500), (900, 500)], "interior").points) == 3
    with pytest.raises(ValueError, match="tension"):
        curve(pts, "interior", tension=1.6)
    with pytest.raises(ValueError, match="segments"):
        curve(pts, "interior", segments=2)
    with pytest.raises(ValueError, match="segments"):
        curve(pts, "interior", segments=16.5)


def test_straight_and_curve_segments_mix_freely_and_units_scale_both():
    segs = [((0, 0), (6, 0), "exterior"), arc((3.0, 3.0), 3.0, 0, 90, "exterior")]
    doc = doc_of(build_document(segs, units="m"))
    assert {w["type"] for w in doc["walls"].values()} == {"exterior"}
    assert max(n["x"] for n in doc["nodes"].values()) == pytest.approx(6000.0)
    assert all(on_circle(p, c=(3000.0, 3000.0)) or p[1] == 0.0
               for p in ((n["x"], n["y"]) for n in doc["nodes"].values()))


def test_railing_side_is_written_only_for_railings():
    doc = doc_of(build_document([arc(C, S, 0, 60, "railing", railing_side=-1),
                                ((0, 0), (500, 0), "railing")]))
    sides = {(w.get("curveMode"), w.get("railingSide")) for w in doc["walls"].values()}
    assert sides == {("curve", -1), (None, 1)}      # a bare railing defaults to +1
    doc = doc_of(build_document([((0, 0), (500, 0), "exterior")]))
    assert "railingSide" not in next(iter(doc["walls"].values()))


def test_curve_edges_inherit_default_thickness_by_type():
    doc = doc_of(build_document([arc(C, 1000, 0, 60, "curtain_wall"),
                                arc((9000, 9000), 1000, 0, 60, "level_change")]))
    by = {w["type"]: w["thickness"] for w in doc["walls"].values()}
    assert by == {"curtain_wall": 100, "level_change": 0}


# -- 8.2 noding: every junction is a shared node --------------------------------

def curved_facade_with_t():
    """Semicircular south facade (centre (0,0), r 3000, 0°→180°) and an
    interior wall from (0,-3000) down to the ideal circle at (0, 3000)."""
    return [arc((0.0, 0.0), S, 0, 180, "exterior"),
            ((0, -S), (0, S), "interior")]


def test_t_junction_on_a_curve_inserts_a_control_point_and_shares_the_node():
    doc = doc_of(build_document(curved_facade_with_t()))
    nodes = doc["nodes"]
    curve_walls = [w for w in doc["walls"].values() if w["type"] == "exterior"]
    (inner,) = [w for w in doc["walls"].values() if w["type"] == "interior"]
    tip = nodes[inner["endNodeId"]]
    assert on_circle((tip["x"], tip["y"]))          # a control point ON the arc
    assert len(tip["connectedWallIds"]) == 3        # two curve walls + the interior wall
    assert len(curve_walls) == 30                   # 15 + 15: split only at the T
    # every curve wall starts at a node of degree 2, except the arc's free
    # first control point (degree 1) and the T node (degree 3)
    degs = sorted(len(nodes[w["startNodeId"]]["connectedWallIds"]) for w in curve_walls)
    assert degs == [1] + [2] * 28 + [3]


def test_straight_wall_crossing_a_curve_splits_both_at_the_crossing():
    segs = [arc((0.0, 0.0), S, 0, 180, "exterior"),
            ((-5000, 1200), (5000, 1200), "interior")]      # crosses at (±2795, 1200)
    doc = doc_of(build_document(segs))
    nodes = doc["nodes"]
    crossing = [n for n in nodes.values() if abs(n["y"] - 1200) < 1e-6 and abs(n["x"]) < 4000]
    assert sorted(round(n["x"], 1) for n in crossing) == [-2749.5, 2749.5]   # +/- sqrt(r^2 - 1200^2)
    assert all(on_circle((n["x"], n["y"]), c=(0.0, 0.0), tol=1.0) for n in crossing)
    assert all(len(n["connectedWallIds"]) == 4 for n in crossing)
    assert check_importable(doc).clean
    # only the cap above y = 1200 closes (arc + chord); the two slivers below
    # the chord are open, so exactly one face
    assert len(load_floorplan(doc, y_up=False).faces) == 1


def test_endpoint_already_on_a_control_point_needs_no_new_node():
    segs = [arc((0.0, 0.0), S, 0, 180, "exterior", step_deg=18),
            ((0, S), (0, 9000), "interior")]                 # (0, 3000) is a control point (90°)
    doc = doc_of(build_document(segs))
    assert len(doc["nodes"]) == 11 + 1                     # 11 arc nodes + the far end
    tip = next(n for n in doc["nodes"].values() if (n["x"], n["y"]) == (0.0, S))
    assert len(tip["connectedWallIds"]) == 3


def test_two_arcs_meeting_at_their_ends_share_one_node():
    a1 = arc((0.0, 0.0), S, 0, 90, "exterior")
    a2 = arc((0.0, 0.0), S, 90, 180, "exterior")        # continues the same circle
    assert a2.points[0] == pytest.approx((0.0, S), abs=1e-9)
    assert a1.points[-1] == pytest.approx((0.0, S), abs=1e-9)
    doc = doc_of(build_document([a1, a2]))
    joint = next(n for n in doc["nodes"].values() if (n["x"], n["y"]) == (0.0, S))
    assert len(joint["connectedWallIds"]) == 2          # one node, two walls: chains seamlessly
    assert len(doc["walls"]) == 30 and len(doc["nodes"]) == 31


def test_identical_curves_from_two_generators_are_deduplicated():
    doc = doc_of(build_document([arc((0.0, 0.0), S, 0, 90, "exterior"),
                                arc((0.0, 0.0), S, 90, 0, "exterior")]))   # reversed
    assert len(doc["walls"]) == len(arc((0.0, 0.0), S, 0, 90, "exterior").points) - 1
    assert check_importable(doc).clean


def test_t_junction_on_a_closed_curve_ring():
    segs = [arc(C, S, 0, 360, "interior"), ((C[0], -4000), (C[0], 0), "interior")]
    doc = doc_of(build_document(segs))
    tip = next(n for n in doc["nodes"].values() if (n["x"], n["y"]) == (C[0], 0.0))
    assert on_circle((tip["x"], tip["y"])) and len(tip["connectedWallIds"]) == 3
    plan = load_floorplan(doc, y_up=False)
    assert plan.curve_chains() and len(plan.curve_chains()[0]) == len(plan.walls) - 1
    assert len(plan.faces) == 1                       # the disc survives the T


# -- 8.3 rooms_to_plan with curved ring edges -----------------------------------
#
# A ring may be given as a list of points (straight edges) OR as a list of
# edges: line(a, b) / arc(...) / curve([...]). As ring edges their type is
# optional — rooms_to_plan classifies every edge (>= 2 rooms on it -> interior,
# else exterior) exactly as it does for straight edges.

def rounded_square_ring(half, r, c=(0.0, 0.0)):
    """Closed ring: straight edges + quarter arcs at the corners, listed
    clockwise on screen starting at the west end of the top side (canvas y
    down, so the "top" side is at y = -half)."""
    cx, cy = c
    h, k = half, half - r
    return [line((cx - k, cy - h), (cx + k, cy - h)),
            arc((cx + k, cy - k), r, -90, 0),
            line((cx + h, cy - k), (cx + h, cy + k)),
            arc((cx + k, cy + k), r, 0, 90),
            line((cx + k, cy + h), (cx - k, cy + h)),
            arc((cx - k, cy + k), r, 90, 180),
            line((cx - h, cy + k), (cx - h, cy - k)),
            arc((cx - k, cy - k), r, 180, 270)]


def dense_ring(ring):
    """The ring as one closed polyline: straight edges as-is, curves as the
    editor's own Catmull-Rom sampling (what the drawn wall follows)."""
    pts = []
    for e in ring:
        if isinstance(e, WallCurve):
            pts += [tuple(p) for p in catmull_rom(e.points, e.tension, e.segments)[:-1]]
        else:
            pts += [tuple(e.a)]
    return pts


def test_rooms_to_plan_accepts_edges_with_arcs_and_classifies_the_outline():
    ring = rounded_square_ring(6000, 1500)
    doc = rooms_to_plan([ring], labels=["大厅"])
    assert check_importable(doc.to_dict()).clean
    exterior = [w for w in doc.walls.values() if w["type"] == "exterior"]
    # 4 straight sides + 4 quarter arcs at 6° (15 control edges each)
    assert len(exterior) == 4 + 4 * 15
    assert sum(1 for w in exterior if w.get("curveMode") == "curve") == 4 * 15
    (face,) = doc.faces
    from shapely.geometry import Polygon as _P
    ideal = _P(dense_ring(ring)).area / 1e6          # the editor's own sampling
    assert face.area_m2 == pytest.approx(ideal, rel=1e-6)
    assert 141.5 < face.area_m2 < 142.5              # and close to the chord polygon
    assert len(doc.rooms) == 1 and doc.check().matched_rooms == 1


def test_rooms_to_plan_rounded_building_with_rectangular_rooms_inside():
    """The flagship case: a curved envelope, straight rooms tiling it."""
    h, r = 6000, 1500
    k = h - r
    ring = rounded_square_ring(h, r)
    # ring order: top side, NE arc, right side, SE arc, bottom side, SW arc,
    # left side, NW arc
    # canvas y down: the NORTH half is y < 0. ring[1] (NE arc) ends at (h, -k).
    north = [ring[0], ring[1], line((h, -k), (h, 0)), line((h, 0), (-h, 0)),
             line((-h, 0), (-h, -k)), ring[7]]
    south = [line((-h, 0), (h, 0)), line((h, 0), (h, k)), ring[3], ring[4], ring[5],
             line((-h, k), (-h, 0))]
    doc = rooms_to_plan([north, south], labels=["北", "南"],
                        doors=[("北", "南", 0.5, 900, "南")])
    res = check_importable(doc.to_dict())
    assert res.clean, res.report()
    assert res.faces == 2 and res.matched_rooms == 2
    curve_walls = [w for w in doc.walls.values() if w.get("curveMode") == "curve"]
    assert len(curve_walls) == 4 * 15 and all(w["type"] == "exterior" for w in curve_walls)
    assert all(w.get("curveMode") is None for w in doc.walls.values() if w["type"] == "interior")
    plan = load_floorplan(doc.to_dict(), y_up=False)
    areas = sorted(r.area_m2 for r in plan.rooms.values())
    assert sum(areas) == pytest.approx(142.06717, rel=1e-5)
    assert areas[0] == pytest.approx(areas[1], rel=1e-9)


def test_rooms_to_plan_circular_room_inside_a_square_ring_of_rooms():
    """A 4 m round room in the middle of a 12 x 12 m square, east and west
    rooms wrapping it. The circle is given once as a 360° arc; the east and
    west rings carry its right / left halves as their own 180° arcs."""
    R = 2000.0
    circle = [arc((0.0, 0.0), R, 0, 360)]
    # canvas frame: angle 90° is (0, +R) = DOWN on screen, 270° is (0, -R) = up
    # canvas frame: 0° = (+R, 0), 90° = (0, +R) which is DOWN on screen
    # the two also share the x = 0 segments between the square's sides and
    # the circle: (0, -6000)..(0, -2000) and (0, 2000)..(0, 6000)
    east = [line((0, -6000), (6000, -6000)), line((6000, -6000), (6000, 6000)),
            line((6000, 6000), (0, 6000)), line((0, 6000), (0, 2000)),
            arc((0.0, 0.0), R, 90, -90),              # (0, +R) via (+R, 0) to (0, -R)
            line((0, -2000), (0, -6000))]
    west = [line((0, 6000), (-6000, 6000)), line((-6000, 6000), (-6000, -6000)),
            line((-6000, -6000), (0, -6000)), line((0, -6000), (0, -2000)),
            arc((0.0, 0.0), R, 270, 90),              # (0, -R) via (-R, 0) to (0, +R)
            line((0, 2000), (0, 6000))]
    doc = rooms_to_plan([circle, east, west], labels=["圆厅", "东", "西"])
    res = check_importable(doc.to_dict())
    assert res.clean, res.report()
    assert res.faces == 3 and res.matched_rooms == 3
    curve_walls = [w for w in doc.walls.values() if w.get("curveMode") == "curve"]
    assert len(curve_walls) == 60                    # the ring is emitted exactly once
    by_label = {r["label"]: set(r["wallIds"]) for r in doc.rooms.values()}
    assert len(by_label["圆厅"]) == 60
    assert len(by_label["东"] & by_label["圆厅"]) == 30
    assert len(by_label["西"] & by_label["圆厅"]) == 30
    assert len(by_label["东"] & by_label["西"]) == 2            # the two x = 0 segments
    assert len(by_label["东"]) == len(by_label["西"]) == 30 + 3 + 2
    plan = load_floorplan(doc.to_dict(), y_up=False)
    areas = {r.label_text: r.area_m2 for r in plan.rooms.values()}
    assert areas["圆厅"] == pytest.approx(math.pi * 4.0, rel=3e-3)
    assert areas["东"] == pytest.approx(areas["西"], rel=1e-6)
    assert sum(areas.values()) == pytest.approx(144.0, rel=3e-3)


def test_rooms_to_plan_curved_partition_with_a_door_on_it():
    """Square 6 x 6 m, bottom side y = 6000 (canvas y down). A semicircle of
    r 3000 stands on the bottom side: centre (3000, 6000), the arc runs
    (6000, 6000) via (3000, 3000) to (0, 6000) — angles 0° → −180°, i.e.
    through 270° = up on screen. The SOUTH room is that half-disc (bottom
    side + arc, π·9/2 ≈ 14.14 m2), the north room the rest (≈ 21.86 m2)."""
    c = (3000.0, 6000.0)
    south = [line((0, 6000), (6000, 6000)), arc(c, 3000.0, 0, -180)]
    north = [line((0, 0), (6000, 0)), line((6000, 0), (6000, 6000)),
             arc(c, 3000.0, 0, -180), line((0, 6000), (0, 0))]
    doc = rooms_to_plan([north, south], labels=["北", "南"],
                        doors=[("北", "南", 0.5, 900, "南")])
    res = check_importable(doc.to_dict())
    assert res.clean, res.report()
    curve_walls = [w for w in doc.walls.values() if w.get("curveMode") == "curve"]
    assert len(curve_walls) == 30 and all(w["type"] == "interior" for w in curve_walls)
    plan = load_floorplan(doc.to_dict(), y_up=False)
    areas = {r.label_text: r.area_m2 for r in plan.rooms.values()}
    assert areas["南"] == pytest.approx(math.pi * 9.0 / 2, rel=3e-3)
    assert sum(areas.values()) == pytest.approx(36.0, rel=1e-9)
    (oid, op), = plan.openings.items()
    assert op.wall.curve_mode == "curve" and op.effective_width_mm == pytest.approx(900.0)
    assert not op.clamped and not op.outside
    [adj] = plan.room_adjacency()
    assert adj.passable and op.wall.id in adj.shared_wall_ids
    south_id = next(rid for rid, r in plan.rooms.items() if r.label_text == "南")
    assert plan.rooms[south_id].face.polygon.buffer(1).contains(Point(*op.leaf_tip()))


def test_rooms_to_plan_rejects_a_gap_between_an_arc_and_its_neighbour():
    """The neighbour is a plain rectangle at the corner; the outline's
    corner is rounded, so a crescent-shaped gap is left. The areas still add
    up (no overlap) — only the topology exposes it."""
    ring = rounded_square_ring(6000, 1500)
    neighbour = [line((0, -6000), (4500, -6000)),
                 line((4500, -6000), (4500, -4500)),
                 line((4500, -4500), (0, -4500)), line((0, -4500), (0, -6000))]
    with pytest.raises(ValueError, match="gap|overlap|hole"):
        rooms_to_plan([ring, neighbour], labels=["a", "b"])


# -- 8.4 openings on curves -----------------------------------------------------

def test_door_on_a_curved_facade_is_positioned_by_sampled_arc_length():
    segs = [arc((0.0, 0.0), S, 0, 180, "exterior"),
            ((-S, 0), (-S, 4000), "exterior"), ((S, 0), (S, 4000), "exterior"),
            ((-S, 4000), (S, 4000), "exterior")]
    centre = (S * math.cos(math.radians(70)), S * math.sin(math.radians(70)))
    openings = [{"wall": arc((0.0, 0.0), S, 0, 180, "exterior"), "type": "window",
                 "center": centre, "width": 1500}]
    doc = doc_of(build_document(segs, openings=openings))
    (op,) = doc["openings"].values()
    og = load_floorplan(doc, y_up=False).openings[op["id"]]
    assert og.wall.curve_mode == "curve"
    assert og.effective_width_mm == pytest.approx(1500.0) and not og.clamped
    # spans several 6° control edges (each ≈ 314 mm of arc): a cross-node span
    assert op["spanWallIds"][0] == op["wallId"]
    # control edges every 6°; the window covers [70° - 14.32°, 70° + 14.32°]
    half = math.degrees(750 / S)
    assert len(op["spanWallIds"]) == math.floor((70 + half) / 6) - math.floor((70 - half) / 6) + 1 == 6
    mid = og.center_points[len(og.center_points) // 2]
    assert math.hypot(mid[0] - centre[0], mid[1] - centre[1]) < 12.0


def test_door_on_a_curve_swings_into_the_served_room():
    """Square 6 x 6 m with a semicircular room (r 3000) standing on the bottom
    side; the arc is the interior partition (see the rooms_to_plan test)."""
    c = (3000.0, 6000.0)
    # the square's four sides; the bottom side is split by the writer where
    # the arc's ends land on it
    segs = [((0, 0), (6000, 0), "exterior"), ((6000, 0), (6000, 6000), "exterior"),
            ((6000, 6000), (0, 6000), "exterior"), ((0, 6000), (0, 0), "exterior"),
            arc(c, 3000.0, 0, -180, "interior")]         # (6000, 6000) via (3000, 3000) to (0, 6000)
    rooms = [{"label": "北", "point": (3000, 1200)}, {"label": "南", "point": (3000, 4500)}]
    centre = (c[0], c[1] - 3000.0)                     # the arc's apex, (3000, 3000)
    for served in ("北", "南"):
        openings = [{"center": centre, "type": "door", "width": 900, "swing_into": served}]
        written = build_document(segs, openings=openings, rooms=rooms)
        plan = load_floorplan(written.to_dict())
        (oid, og), = plan.openings.items()
        assert og.effective_width_mm == pytest.approx(900.0) and not og.clamped
        served_room = next(r for r in plan.rooms.values() if r.label_text == served)
        assert served_room.face.polygon.buffer(1).contains(Point(*og.leaf_tip())), served


def test_opening_wider_than_a_short_curve_edge_spans_the_chain():
    """A 1200 mm door on 6° edges (≈ 314 mm each) must span, not fail."""
    doc = doc_of(build_document([arc((0.0, 0.0), S, 0, 180, "exterior")],
                                openings=[{"center": (0.0, S), "type": "door", "width": 1200}]))
    (op,) = doc["openings"].values()
    assert op["spanWallIds"][0] == op["wallId"] and len(op["spanWallIds"]) == 4
    og = load_floorplan(doc).openings[op["id"]]
    assert og.effective_width_mm == pytest.approx(1200.0) and not og.clamped


def test_opening_wider_than_the_whole_curve_is_rejected():
    with pytest.raises(ValueError, match="wider"):
        build_document([arc((0.0, 0.0), 1000.0, 0, 30, "exterior")],
                       openings=[{"center": (1000.0 * math.cos(math.radians(15)),
                                             1000.0 * math.sin(math.radians(15))),
                                  "type": "door", "width": 900}])


# -- 8.5 check_importable: curve defects ----------------------------------------

def test_check_flags_a_two_point_curve_chain_as_degenerate():
    """curveMode on a 2-node chain renders straight in the editor."""
    doc = doc_of(build_document([((0, 0), (6000, 0), "exterior")]))
    (w,) = doc["walls"].values()
    w["curveMode"] = "curve"
    res = check_importable(doc)
    assert res.ok and not res.clean
    assert "curve_chain_degenerate" in {c for c, _ in res.defects}
    # a real 3-point chain is fine
    res = check_importable(doc_of(build_document([curve([(0, 0), (3000, 400), (6000, 0)], "exterior")])))
    assert res.clean, res.report()


def test_check_flags_out_of_range_curve_parameters():
    doc = doc_of(build_document([curve([(0, 0), (3000, 400), (6000, 0)], "exterior")]))
    for key, value in (("curveTension", 1.6), ("curveTension", -0.2), ("curveSegments", 2),
                       ("curveSegments", 100), ("curveSegments", 16.5)):
        bad = json.loads(json.dumps(doc))
        w = next(iter(bad["walls"].values()))
        w[key] = value
        res = check_importable(bad)
        assert res.ok and not res.clean, (key, value)
        assert "curve_params_out_of_range" in {c for c, _ in res.defects}, (key, value)


def test_writer_output_with_curves_is_clean():
    ring = rounded_square_ring(6000, 1500)
    doc = rooms_to_plan([ring], labels=["大厅"],
                        windows=[("大厅", (-4500, -6000), (4500, -6000), 0.5, 1800)])
    res = doc.check()
    assert res.clean, res.report()
    (op,) = doc.openings.values()
    assert op["type"] == "window" and op["width"] == 1800 and "hingeSide" not in op


# --- 7. save + round trip -----------------------------------------------------

def test_save_floorplan_writes_utf8_json_keeping_chinese(tmp_path):
    doc = rooms_to_plan([((0, 0), (3000, 0), (3000, 4000), (0, 4000))],
                        labels=["卧室"])
    out = save_floorplan(doc, tmp_path / "floorplan-x.json")
    text = out.read_text(encoding="utf-8")
    assert '"卧室"' in text, "ensure_ascii must stay False"
    raw = json.loads(text)
    assert check_importable(raw).clean
    assert out.name == "floorplan-x.json"


def test_written_document_round_trips_through_the_reader(tmp_path):
    polys = [((0, 0), (3000, 0), (3000, 4000), (0, 4000)),
             ((3000, 0), (6000, 0), (6000, 4000), (3000, 4000))]
    doc = rooms_to_plan(polys, labels=["走廊", "卧室"],
                        doors=[("走廊", "卧室", 0.5, 900, "卧室")])
    raw = json.loads(json.dumps(doc.to_dict()))
    plan = load_floorplan(raw)
    assert plan.frame.scale == 1.0
    assert [round(r.area_m2, 6) for r in plan.rooms.values()] == [12.0, 12.0]
    assert not [i for i in plan.issues if i.level == "error"]


def test_document_is_json_serialisable_and_has_no_private_keys_leaking(tmp_path):
    doc = build_document(two_room_segments())
    raw = json.loads(json.dumps(doc.to_dict()))
    assert not [k for k in raw if k.startswith("_")]
    assert check_importable(raw).clean
