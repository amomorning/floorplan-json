"""Reporting layer: plan digest + 2D drawing.

`floorplan_io` reads the JSON and rebuilds the derived geometry; this module
only turns a parsed plan into a JSON digest or a picture (mm geometry, y
flipped so the plan reads on screen). Nothing here is needed to *read* a plan,
and nothing here is protocol knowledge.

    from floorplan_io import load_floorplan
    import floorplan_report as report

    plan = load_floorplan("plan.json")
    print(json.dumps(report.summarize(plan), ensure_ascii=False))
    report.write_svg(plan, "plan.svg")

Other outputs (columns / furniture / verticals / axis grids / 3D GLB) are
10–30 line snippets over `plan.raw` and `plan.wall_slabs()`: see
references/recipes.md.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

from floorplan_io import SOLID_WALL_TYPES, FloorPlan, HeightParams, OPENING_TYPES

# What each step of the pipeline actually calls, and what the geometry idea is.
# The CLI prints these lines after every action, so a reader can connect
# "平整的墙" / "一个房间面" to a concrete shapely or trimesh primitive.
PIPELINE: dict[str, tuple[str, str, str]] = {
    "scale": ("比例尺",
              "s = (math.hypot(a, b) + math.hypot(c, d)) / 2",
              "imageTransform 是相似变换矩阵，两列长度的均值就是 mm/px"),
    "wall": ("墙中线",
             "LineString([p, q])",
             "直线墙就是两端点连成的线段；曲线墙先按 Catmull-Rom 采样成折线"),
    "body": ("墙身",
             "line.buffer(half, join_style='mitre', cap_style='flat', quad_segs=16)",
             "缓冲 = 沿中线向两侧等距偏移出厚度；mitre 让转角斜接"),
    "trim": ("跨类型修整",
             "polygon.difference(更强类型的实心带)",
             "布尔差集（GEOS overlay）：轻墙被重墙截断，不重复计量"),
    "opening": ("门窗洞",
                "polygon.difference(洞口条带)",
                "条带由中线沿局部法向偏移 thickness/2 + ε 得到，再整体挖掉"),
    "face": ("房间面",
             "unary_union(线段) → polygonize(...)",
             "先节点化打断，再遍历平面图的环取有界面（与编辑器的 DCEL 遍历等价）"),
    "area": ("面积",
             "polygon.area",
             "GEOS 用鞋带公式算有向面积；m² = mm² / 1e6"),
    "extrude": ("3D 拉伸",
                "trimesh.creation.extrude_polygon(poly, height=z1 - z0)",
                "多边形沿 Z 拉伸成闭合三角网；MultiPolygon 先拆成单个 Polygon"),
}

WALL_FILL = {
    "exterior": "#2563EB",
    "brick_wall": "#B45309",
    "curtain_wall": "#0891B2",
    "interior": "#93A3B8",
    "railing": "#64748B",
    "level_change": "#A1A1AA",
}
ROOM_STROKE = "#334155"
OPENING_STROKE = {"door": "#DC2626", "window": "#059669"}


# ── digest ─────────────────────────────────────────────────────────────────

def summarize(plan: FloorPlan) -> dict[str, Any]:
    """JSON-serializable digest: counts, areas, adjacency, connectivity, issues."""
    heights = HeightParams()
    wall_rows: dict[str, dict[str, float]] = {}
    for wtype in SOLID_WALL_TYPES + ("level_change",):
        walls = [w for w in plan.walls.values() if w.type == wtype]
        if not walls:
            continue
        solid = plan.wall_solid(wtype)
        height = heights.railing_height if wtype == "railing" else heights.wall_height
        wall_rows[wtype] = {
            "count": len(walls),
            "length_m": sum(w.length_mm for w in walls) / 1000,
            "solid_area_m2": float(solid.area) / 1e6,
            "volume_m3": 0.0 if wtype == "level_change" else float(solid.area) * height / 1e9,
        }

    opening_rows: dict[str, dict[str, float]] = {}
    for otype in sorted(OPENING_TYPES):
        ops = [o for o in plan.openings.values() if o.type == otype]
        if not ops:
            continue
        opening_rows[otype] = {
            "count": len(ops),
            "total_width_m": sum(o.width_mm for o in ops) / 1000,
            "mean_width_mm": sum(o.width_mm for o in ops) / len(ops),
        }

    room_rows = [{
        "id": r.id, "label": r.label, "label_resolved": r.label_text,
        "preset_label": r.preset_label, "match": r.match,
        "area_m2": r.area_m2, "net_area_m2": r.net_area_m2,
        "doors": [o.id for o in r.doors], "windows": [o.id for o in r.windows],
    } for r in plan.rooms.values()]

    edges = plan.room_adjacency()
    parent = {rid: rid for rid, room in plan.rooms.items() if room.face}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for edge in edges:
        if edge.passable:
            ra, rb = find(edge.room_a.id), find(edge.room_b.id)
            if ra != rb:
                parent[ra] = rb
    clusters: dict[str, list[str]] = {}
    for rid in parent:
        clusters.setdefault(find(rid), []).append(rid)

    counts = {key: len(value or {}) for key, value in (
        ("nodes", plan.raw.get("nodes")), ("walls", plan.walls),
        ("openings", plan.openings), ("columns", plan.raw.get("columns")),
        ("rooms", plan.rooms), ("verticals", plan.raw.get("verticals")),
        ("furniture", plan.raw.get("furniture")), ("texts", plan.raw.get("texts")),
        ("axisGrids", plan.raw.get("axisGrids")))}

    return {
        "version": plan.version,
        "exportedAt": plan.exported_at,
        "frame": {
            "scale_mm_per_px": plan.frame.scale,
            "rotation_deg": plan.frame.rotation_deg,
            "image_size_px": [plan.frame.img_w, plan.frame.img_h],
            "calibrated": plan.frame.calibrated,
            "y_up": plan.frame.y_up,
        },
        "counts": counts,
        "walls": {
            "by_type": wall_rows,
            "total_length_m": sum(w.length_mm for w in plan.walls.values()) / 1000,
            "total_solid_area_m2": float(plan.wall_solid_all().area) / 1e6,
            "room_faces": len(plan.faces),
        },
        "openings": {
            "by_type": opening_rows,
            "exterior_doors": sum(1 for o in plan.openings.values() if o.outside and o.passable),
            "total_door_width_m": sum(o.width_mm for o in plan.openings.values()
                                      if o.passable) / 1000,
        },
        "rooms": {
            "count": len(plan.rooms),
            "matched": sum(1 for r in plan.rooms.values() if r.face is not None),
            "faces": len(plan.faces),
            # Per-room sums: two rooms pointing at one face are counted twice.
            "total_area_m2": sum(r.area_centerline_mm2 for r in plan.rooms.values()) / 1e6,
            "total_net_area_m2": sum(r.area_net_mm2 for r in plan.rooms.values()) / 1e6,
            # Face-based total: deduplicated, use this for floor-area answers.
            "total_face_area_m2": sum(f.area_mm2 for f in plan.faces) / 1e6,
            "items": room_rows,
        },
        "adjacency": {
            "edges": len(edges),
            "passable": sum(1 for e in edges if e.passable),
            "pairs": [{"a": e.room_a.id, "b": e.room_b.id, "walls": list(e.shared_wall_ids),
                       "openings": list(e.opening_ids), "passable": e.passable,
                       "shared_length_mm": e.shared_length_mm} for e in edges],
        },
        "connectivity": {
            "components": [sorted(v) for v in clusters.values() if len(v) > 1],
            "isolated": sorted(v[0] for v in clusters.values() if len(v) == 1),
        },
        "issues": {
            "errors": sum(1 for i in plan.issues if i.level == "error"),
            "warnings": sum(1 for i in plan.issues if i.level == "warning"),
            "items": [i.to_dict() for i in plan.issues],
        },
    }

# ── 2D output ──────────────────────────────────────────────────────────────

def _rings(geom: Any) -> list[list[tuple[float, float]]]:
    """Outer + inner rings of a (Multi)Polygon as coordinate lists."""
    if geom.is_empty:
        return []
    polys = [geom] if geom.geom_type == "Polygon" else list(geom.geoms)
    out: list[list[tuple[float, float]]] = []
    for poly in polys:
        out.append([(float(x), float(y)) for x, y in poly.exterior.coords])
        for interior in poly.interiors:
            out.append([(float(x), float(y)) for x, y in interior.coords])
    return out


def write_svg(plan: FloorPlan, path: str | Path, *, show_openings: bool = True,
              show_verticals: bool = True) -> None:
    """Dependency-free 2D SVG: room tints, wall bodies, centerlines, openings,
    plus a `<g id="verticals">` layer when the file has vertical entities."""
    from shapely.geometry import LineString
    from shapely.ops import unary_union

    layout = []
    for wtype in SOLID_WALL_TYPES:
        # Railings render as the editor's one-sided offset band (thin-line
        # convention), not the symmetric IFC body.
        geom = (unary_union([g for g in plan.railing_bands().values() if not g.is_empty])
                if wtype == "railing" else plan.wall_solid(wtype))
        if not geom.is_empty:
            layout.append(geom)
    layout.extend(f.polygon for f in plan.faces)
    for op in plan.openings.values():
        if not op.footprint.is_empty:
            layout.append(op.footprint)
        if op.center_points:
            layout.append(LineString(op.center_points))
    for wall in plan.walls.values():
        if not wall.centerline.is_empty:
            layout.append(wall.centerline)
    if not layout:
        raise ValueError("nothing to draw: the plan has no geometry")

    minx, miny, maxx, maxy = unary_union(layout).bounds
    pad = max(maxx - minx, maxy - miny) * 0.03 + 100
    minx, miny, maxx, maxy = minx - pad, miny - pad, maxx + pad, maxy + pad
    width, height = maxx - minx, maxy - miny

    def fx(x: float) -> float:
        return x - minx

    def fy(y: float) -> float:
        return maxy - y          # y-up mm -> y-down SVG, box-relative

    def path_d(geom: Any) -> str:
        parts = []
        for ring in _rings(geom):
            if len(ring) >= 3:
                parts.append("M " + " L ".join(f"{fx(x):.2f} {fy(y):.2f}"
                                               for x, y in ring) + " Z")
        return " ".join(parts)

    def polyline_d(points: Any) -> str:
        return " ".join(f"{fx(x):.2f},{fy(y):.2f}" for x, y in points)

    font = "Microsoft YaHei, Noto Sans CJK SC, sans-serif"
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width:.2f} {height:.2f}"',
        f' width="{width / 10:.0f}" height="{height / 10:.0f}">',
        '<rect width="100%" height="100%" fill="#FFFFFF"/>',
    ]
    for room in plan.rooms.values():                    # tints under the walls
        if room.face is None:
            continue
        out.append(f'<path d="{path_d(room.face.polygon)}" fill="{room.color or "#E2E8F0"}" '
                   f'fill-opacity="0.22" stroke="none"/>')
    for wtype in SOLID_WALL_TYPES:
        geom = (unary_union([g for g in plan.railing_bands().values() if not g.is_empty])
                if wtype == "railing" else plan.wall_solid(wtype))
        if geom.is_empty:
            continue
        fill = "#64748B" if wtype == "railing" else WALL_FILL[wtype]
        marker = ' class="railing-band"' if wtype == "railing" else ""
        out.append(f'<path{marker} d="{path_d(geom)}" fill="{fill}" fill-rule="evenodd" '
                   f'stroke="{fill}" stroke-width="1"/>')
    for wall in plan.walls.values():
        if not wall.centerline.is_empty:
            out.append(f'<polyline points="{polyline_d(wall.centerline.coords)}" fill="none" '
                       f'stroke="#94A3B8" stroke-width="1" stroke-dasharray="20 12"/>')
    if show_openings:
        for op in plan.openings.values():
            if not op.center_points:
                continue
            width_mm = max(20.0, (op.wall.thickness if op.wall else 200) * 0.45)
            out.append(f'<polyline points="{polyline_d(op.center_points)}" fill="none" '
                       f'stroke="{OPENING_STROKE.get(op.type, "#DC2626")}" '
                       f'stroke-width="{width_mm:.0f}" stroke-linecap="butt" stroke-opacity="0.9"/>')
    for room in plan.rooms.values():
        if room.face is None or not room.label_text:
            continue
        x, y = room.label_anchor_mm or room.face.centroid
        size = min(width, height) * 0.022
        out.append(f'<text x="{fx(x):.2f}" y="{fy(y):.2f}" font-size="{size:.1f}" '
                   f'font-family="{font}" text-anchor="middle" fill="#0F172A">'
                   f'{escape(room.label_text)}</text>')
    if show_verticals:
        _svg_verticals(plan, out, fx, fy, font)
    out.append("</svg>")
    Path(path).write_text("\n".join(out), encoding="utf-8")


def _svg_arrowhead(tail, head, head_len: float) -> list[tuple[float, float]]:
    """Filled triangle at `head`, oriented tail→head, `head_len` mm wide."""
    dx, dy = head[0] - tail[0], head[1] - tail[1]
    length = (dx * dx + dy * dy) ** 0.5 or 1.0
    ux, uy = dx / length, dy / length
    px_, py_ = -uy, ux
    return [head, (head[0] - ux * head_len + px_ * head_len * 0.4,
                   head[1] - uy * head_len + py_ * head_len * 0.4),
            (head[0] - ux * head_len - px_ * head_len * 0.4,
             head[1] - uy * head_len - py_ * head_len * 0.4)]


def _svg_verticals(plan: FloorPlan, out: list[str], fx, fy, font: str) -> None:
    """Draw every vertical entity: treads/break lines/car/shaft/arrow texts."""
    from floorplan_verticals import iter_verticals, place_vertical

    verticals = list(iter_verticals(plan))
    if not verticals:
        return
    out.append('<g id="verticals" fill="none" stroke="#B45309" stroke-width="1.5">')
    for _vid, rec in verticals:
        try:
            placed = place_vertical(plan, rec)
        except ValueError:
            continue                          # unknown kind: skip, don't fail the sheet

        def pts(seq):
            return " ".join(f"{fx(x):.2f},{fy(y):.2f}" for x, y in seq)

        for (a, b) in placed.lines:
            out.append(f'<line x1="{fx(a[0]):.2f}" y1="{fy(a[1]):.2f}" '
                       f'x2="{fx(b[0]):.2f}" y2="{fy(b[1]):.2f}"/>')
        for (a, b) in placed.dashed:
            out.append(f'<line x1="{fx(a[0]):.2f}" y1="{fy(a[1]):.2f}" '
                       f'x2="{fx(b[0]):.2f}" y2="{fy(b[1]):.2f}" stroke-dasharray="60 40"/>')
        for corners in placed.rects:
            out.append(f'<polygon points="{pts(corners + [corners[0]])}"/>')
        for poly in placed.polylines:
            out.append(f'<polyline points="{pts(poly)}"/>')
        for tail, head, head_len in placed.arrows:
            out.append(f'<line x1="{fx(tail[0]):.2f}" y1="{fy(tail[1]):.2f}" '
                       f'x2="{fx(head[0]):.2f}" y2="{fy(head[1]):.2f}"/>')
            tri = _svg_arrowhead(tail, head, max(head_len, 1.0))
            out.append(f'<polygon points="{pts(tri)}" fill="#B45309" stroke="none"/>')
        for path in placed.path_arrows:
            out.append(f'<polyline points="{pts(path)}"/>')
            tri = _svg_arrowhead(path[-2], path[-1], 200.0)
            out.append(f'<polygon points="{pts(tri)}" fill="#B45309" stroke="none"/>')
        for (x, y), label in placed.texts:
            out.append(f'<text x="{fx(x):.2f}" y="{fy(y):.2f}" font-size="200" '
                       f'font-family="{font}" text-anchor="middle" fill="#B45309" '
                       f'stroke="none">{escape(label)}</text>')
    out.append("</g>")


def write_geojson(plan: FloorPlan, path: str | Path) -> None:
    """FeatureCollection in mm: wall bodies, centerlines, openings, rooms."""
    from shapely.geometry import mapping

    features = []
    for wtype in SOLID_WALL_TYPES:
        geom = plan.wall_solid(wtype)
        if geom.is_empty:
            continue
        features.append({"type": "Feature", "geometry": mapping(geom),
                         "properties": {"kind": "wall_solid", "wall_type": wtype,
                                        "area_m2": round(geom.area / 1e6, 6)}})
    for wall in plan.walls.values():
        if wall.centerline.is_empty:
            continue
        features.append({"type": "Feature", "geometry": mapping(wall.centerline),
                         "properties": {"kind": "wall_centerline", "id": wall.id,
                                        "wall_type": wall.type, "thickness_mm": wall.thickness,
                                        "length_mm": round(wall.length_mm, 3)}})
    for op in plan.openings.values():
        features.append({"type": "Feature", "geometry": mapping(op.footprint),
                         "properties": {"kind": "opening", "id": op.id,
                                        "opening_type": op.type,
                                        "width_mm": round(op.width_mm, 3),
                                        "passable": op.passable, "outside": op.outside,
                                        "wall_id": op.wall.id if op.wall else None,
                                        "z0_mm": op.z_range_mm[0], "z1_mm": op.z_range_mm[1]}})
    for room in plan.rooms.values():
        if room.face is None:
            continue
        features.append({"type": "Feature", "geometry": mapping(room.face.polygon),
                         "properties": {"kind": "room", "id": room.id,
                                        "label": room.label_text, "match": room.match,
                                        "area_m2": round(room.area_m2, 6),
                                        "net_area_m2": round(room.net_area_m2, 6),
                                        "doors": [o.id for o in room.doors],
                                        "windows": [o.id for o in room.windows]}})
    Path(path).write_text(json.dumps({"type": "FeatureCollection", "features": features},
                                     ensure_ascii=False, indent=1), encoding="utf-8")


def _png_verticals(plan: FloorPlan, ax: Any) -> None:
    """Raster twin of `_svg_verticals`: treads, break lines, shaft, arrows."""
    from floorplan_verticals import iter_verticals, place_vertical

    for _vid, rec in iter_verticals(plan):
        try:
            placed = place_vertical(plan, rec)
        except ValueError:
            continue
        for a, b in placed.lines:
            ax.plot([a[0], b[0]], [a[1], b[1]], color="#B45309", linewidth=1.2, zorder=4)
        for a, b in placed.dashed:
            ax.plot([a[0], b[0]], [a[1], b[1]], color="#B45309", linewidth=1.2,
                    linestyle="--", zorder=4)
        for corners in placed.rects:
            xs = [p[0] for p in corners] + [corners[0][0]]
            ys = [p[1] for p in corners] + [corners[0][1]]
            ax.plot(xs, ys, color="#B45309", linewidth=1.2, zorder=4)
        for poly in placed.polylines:
            xs, ys = zip(*poly)
            ax.plot(xs, ys, color="#B45309", linewidth=1.2, zorder=4)
        for tail, head, head_len in placed.arrows:
            ax.plot([tail[0], head[0]], [tail[1], head[1]], color="#B45309",
                    linewidth=1.2, zorder=4)
            tri = _svg_arrowhead(tail, head, max(head_len, 1.0))
            ax.fill([p[0] for p in tri], [p[1] for p in tri], color="#B45309", zorder=4)
        for path in placed.path_arrows:
            xs, ys = zip(*path)
            ax.plot(xs, ys, color="#B45309", linewidth=1.2, zorder=4)
            tri = _svg_arrowhead(path[-2], path[-1], 200.0)
            ax.fill([p[0] for p in tri], [p[1] for p in tri], color="#B45309", zorder=4)
        for (x, y), label in placed.texts:
            ax.text(x, y, label, ha="center", va="center", fontsize=8,
                    color="#B45309", zorder=5)


def _compound_patch(geom: Any, **kwargs: Any) -> Any:
    """matplotlib PathPatch that keeps polygon holes open."""
    from matplotlib.patches import PathPatch
    from matplotlib.path import Path as MplPath

    paths = []
    for poly in ([geom] if geom.geom_type == "Polygon" else list(getattr(geom, "geoms", []))):
        for ring in [poly.exterior, *poly.interiors]:
            if len(ring.coords) >= 3:
                paths.append(MplPath(list(ring.coords), closed=True))
    if not paths:
        return None
    return PathPatch(MplPath.make_compound_path(*paths), **kwargs)


def write_png(plan: FloorPlan, path: str | Path, dpi: int = 150,
              show_verticals: bool = True) -> None:
    """Matplotlib raster of the same layers (needs `uv sync --extra png`).

    The figure follows the plan bounds (an elongated plan no longer sits in a
    14x10 sheet with mostly white space), rooms sharing one face are filled and
    labelled once, and a scale bar sits in the bottom-left margin.
    """
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError as exc:                       # pragma: no cover
        raise ImportError("matplotlib is required for --png: uv sync --extra png") from exc

    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Noto Sans CJK SC",
                                       "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False

    solid = plan.wall_solid_all()
    minx, miny, maxx, maxy = (solid.bounds if not solid.is_empty
                              else (0.0, 0.0, 1000.0, 1000.0))
    width, height = max(maxx - minx, 1.0), max(maxy - miny, 1.0)
    base = 11.0
    figsize = ((base, base * height / width + 1.2) if width >= height
               else (base * width / height + 1.2, base))

    fig, ax = plt.subplots(figsize=figsize)
    # One fill per face: rooms sharing a face would otherwise stack alpha twice.
    fills: dict[str, Any] = {}
    for room in plan.rooms.values():
        if room.face is None:
            continue
        prev = fills.get(room.face.id)
        if prev is None or (not prev.color and room.color):
            fills[room.face.id] = room
    for room in fills.values():
        patch = _compound_patch(room.face.polygon, facecolor=room.color or "#E2E8F0",
                                alpha=0.22, edgecolor=room.color or ROOM_STROKE,
                                linewidth=0.8, zorder=1)
        if patch is not None:
            ax.add_patch(patch)
    from shapely.ops import unary_union as _uu
    for wtype in SOLID_WALL_TYPES:
        geom = (_uu([g for g in plan.railing_bands().values() if not g.is_empty])
                if wtype == "railing" else plan.wall_solid(wtype))
        patch = _compound_patch(geom, facecolor="#64748B" if wtype == "railing"
                                else WALL_FILL[wtype], edgecolor="none", zorder=2)
        if patch is not None:
            ax.add_patch(patch)
    for op in plan.openings.values():
        if not op.center_points:
            continue
        xs, ys = zip(*op.center_points)
        ax.plot(xs, ys, color=OPENING_STROKE.get(op.type, "#DC2626"), linewidth=2.5, zorder=4)

    # Merge the labels of rooms that resolve to the same face.
    labels: dict[str, tuple[tuple[float, float], list[str]]] = {}
    for room in plan.rooms.values():
        if room.face is None or not room.label_text:
            continue
        anchor, names = labels.get(room.face.id, (room.label_anchor_mm or room.face.centroid, []))
        labels[room.face.id] = (anchor, names + [room.label_text])
    for (x, y), names in labels.values():
        ax.text(x, y, " / ".join(dict.fromkeys(names)), ha="center", va="center",
                fontsize=8, zorder=5)
    if show_verticals:
        _png_verticals(plan, ax)

    ax.set_aspect("equal")
    ax.set_facecolor("white")
    ax.grid(False)
    ax.tick_params(labelsize=6)

    padx = 0.07 * width
    ax.set_xlim(minx - padx, maxx + padx)
    # Extra bottom margin so the scale bar never sits on the plan.
    ax.set_ylim(miny - 0.11 * height, maxy + 0.05 * height)
    _draw_scale_bar(ax)

    ax.set_title(f"floorplan-json · scale {plan.frame.scale:.2f} mm/px · "
                 f"{len(plan.rooms)} rooms · {len(plan.walls)} walls", fontsize=8)
    fig.savefig(path, dpi=dpi, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def _draw_scale_bar(ax: Any) -> None:
    """Bottom-left scale bar in data coordinates (matplotlib only)."""
    x_lo, x_hi = ax.get_xlim()
    y_lo, y_hi = ax.get_ylim()
    span, y_span = x_hi - x_lo, y_hi - y_lo
    target = span / 5.0
    candidates = [m * 10 ** e for m in (1, 2, 5) for e in (-3, -2, -1, 0, 1, 2)]
    length = max([c * 1000 for c in candidates if c * 1000 <= target] or [500.0])
    x0, y0 = x_lo + 0.04 * span, y_lo + 0.04 * y_span
    ax.plot([x0, x0 + length], [y0, y0], color="#0F172A", lw=2, solid_capstyle="butt")
    for dx in (0.0, length):
        ax.plot([x0 + dx, x0 + dx], [y0, y0 + 0.012 * y_span], color="#0F172A", lw=1.2)
    ax.text(x0 + length * 1.06, y0, f"{length / 1000:g} m", ha="left", va="center",
            fontsize=7, color="#0F172A")


def write_glb(plan: FloorPlan, path: str | Path, params: HeightParams | None = None) -> None:
    """3D scene in GLB (mm, Z up): wall bodies + room volumes.

    Two trimesh primitives do all the work:

    * `trimesh.creation.extrude_polygon(polygon, height)` — pulls a 2D
      cross-section along Z into a closed triangle mesh;
    * `trimesh.util.concatenate(meshes)` — merges the z-slices of one wall
      type into a single node so the GLB stays one object per type.

    The z-slices come from `plan.wall_slabs()`, which already subtracts the
    openings per slice (a door hole does not run through the window band).
    """
    try:
        import trimesh
    except ImportError as exc:                       # pragma: no cover
        raise ImportError("trimesh is required for --glb: uv sync --extra glb") from exc

    params = params or HeightParams()
    groups: dict[str, list] = {}

    def add(polygon, z0: float, z1: float, name: str) -> None:
        polys = [polygon] if polygon.geom_type == "Polygon" else list(polygon.geoms)
        for poly in polys:
            if poly.is_empty or poly.area <= 1e-6 or z1 - z0 <= 1e-9:
                continue
            mesh = trimesh.creation.extrude_polygon(poly, height=float(z1 - z0))
            if z0:
                mesh.apply_translation((0.0, 0.0, float(z0)))
            groups.setdefault(name, []).append(mesh)

    for wtype in SOLID_WALL_TYPES:
        for slab in plan.wall_slabs(wtype, params):
            add(slab.polygon, slab.z0, slab.z1, f"walls:{wtype}")
    for rid, room in plan.rooms.items():
        if room.face is not None:
            add(room.face.polygon, 0.0, params.wall_height, f"rooms:{rid}")

    scene = trimesh.Scene()
    for name, meshes in groups.items():
        merged = meshes[0] if len(meshes) == 1 else trimesh.util.concatenate(meshes)
        scene.add_geometry(merged, geom_name=name, node_name=name)
    scene.export(str(path))
