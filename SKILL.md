---
name: floorplan-json
description: >
  Read and analyse FloorPlan JSON exported from the floorplan-konva editor at
  https://konva.archialgo.com/ — parametric plan data that stores nodes, walls,
  openings, rooms and an image transform instead of geometry. Rebuilds scale,
  wall bodies (mitre joins, cross-type trimming, opening cuts), room faces and
  adjacency exactly as the editor does, then answers area, adjacency,
  bubble-diagram, evacuation, SVG / PNG / GeoJSON / GLB questions. Use when a
  task involves floorplan-*.json, floorplan-konva or konva.archialgo.com exports,
  户型图 / 平面图 JSON, 房间面积, 墙身面积, 墙中线面积, 房间邻接, 共墙, 泡泡图,
  门窗表, 门开向 / 门扇画反了, 开窗率, 疏散距离, 3D 平面图导出,
  生成平面图写回 konva 可导入的 JSON (新建图纸 → 导入 JSON): rooms_to_plan /
  build_document / check_importable, 导入 Konva, 写入协议, 生成布局导出,
  floorplan json writer, importable check, 单位阵 空白画布 mm.
---

# FloorPlan JSON 读取、分析与写入

`floorplan-konva`（在线平台 <https://konva.archialgo.com/>：画平面图 + AI 识别 + 出图）
导出的 `floorplan-*.json` 是**参数化**平面数据：存的是节点、墙、门窗参数、房间边界 id，
几何要在读取端重算。本技能给出协议、必须复刻的算法、一个可照抄的最小读入器，以及
可选的分析配方。

**两个方向**：读（导出 JSON → 几何 / 面积 / 邻接 / 出图）与**写**（程序生成的布局 →
编辑器能导入的 JSON，入口「新建图纸 → 📄 导入 JSON」）。写侧的规则来自编辑器**加载时**
的判定（`parseFloorplanImport` / `extractRooms` / `findRoomFaceByWallIds`），与读侧的
容差规则**不对称**——完整规则表见 `references/protocol.md` §6，实现是
`scripts/floorplan_write.py`。

```python
from floorplan_write import rooms_to_plan, check_importable, save_floorplan

doc = rooms_to_plan([ring_a, ring_b], labels=["卧室", "客厅"],
                    doors=[("卧室", "客厅", 0.5, 900, "客厅")])   # 铺排好的房间环
assert doc.check().clean                                       # 交付标准
save_floorplan(doc, "floorplan-mine.json")
```

只有墙中线、没有房间多边形（L 形相接、带院子、悬空墙）时用 `build_document(segments,
openings, rooms)`。生成器最常犯的错：给 mm 坐标配一个假比例尺 + 假底图尺寸（面积错 100 倍）、
房间 `wallIds` 不等于任何一个面（编辑器静默不画）、跨节点洞口的墙存储方向让链走不通。
`check_importable(doc)` 会把这三类全部拦下来。

编辑器导出的数据来源：在 <https://konva.archialgo.com/> 上导入底图并**标定比例尺**
（得到 `imageTransform`），沿底图绘出或让 AI 识别出节点 / 墙 / 门窗 / 房间，再导出
JSON（`ExportService.exportToJSON()`，文件名 `floorplan-<timestamp>.json`，
`version: "1.0.0"`）。读侧只消费这个文件：不连平台、不联网。写侧产出**同构**的文件
（九张表 + 变换 + metadata），但按空白画布契约：单位阵、1 世界单位 = 1 mm、`metadata` 全 0。

拿到文件后第一步永远是看 `plan.frame.calibrated` / `plan.issues`：有底图但矩阵是单位阵
的文件（`uncalibrated`）比例尺未知，不能出任何面积或长度结论——回平台重新标定再导出。

## 读取这条路只有四步

1. **比例尺**：`s = (hypot(a,b) + hypot(c,d)) / 2`（mm/px）。单位矩阵 = 未标定。
2. **节点/墙**：位置是底图像素，尺寸是毫米。`x_mm = x·s`，`y_mm = (imgH − y)·s`。
3. **面**：墙中线按采样段 `unary_union` → `polygonize`，取全部有界面。
4. **房间 → 面**：`set(room.wallIds) == set(face.wallIds)` 精确匹配，过期则
   Jaccard ≥ 0.5 容差匹配，再不行丢弃并记 issue。

墙身实体（斜接拐角、跨类型修整、门窗退洞）是第二层，十条约定见下。

**其余实体不需要读入器**：柱、家具、文字、轴网、竖向构件的字段是自足参数，
`references/recipes.md` §10–§13 每项 10–30 行；3D 由 `plan.wall_slabs()` 拉伸。

## 最小读入器（可照抄，约 50 行）

```python
import json, math
from shapely.geometry import LineString
from shapely.ops import polygonize, unary_union

def read(path):
    d = json.load(open(path, encoding="utf-8"))
    t = d.get("imageTransform") or {}
    a, b = t.get("a", 1.0), t.get("b", 0.0)
    c, dd = t.get("c", 0.0), t.get("d", 1.0)
    s = (math.hypot(a, b) + math.hypot(c, dd)) / 2          # mm per px
    H = float((d.get("metadata") or {}).get("imageHeight") or 0)
    nodes = {i: (r["x"] * s, (H - r["y"]) * s) for i, r in d["nodes"].items()}
    lines, by_id = [], {}
    for wid, w in d["walls"].items():
        if w.get("curveMode") == "curve":
            continue                       # 曲线墙要 Catmull-Rom，见 algorithms.md §3
        p, q = nodes.get(w["startNodeId"]), nodes.get(w["endNodeId"])
        if not p or not q or p == q:
            continue                       # 缺节点 / 零长墙：保留记录、几何置空
        line = LineString([p, q])
        lines.append(line)
        by_id[wid] = line
    faces = [(poly, [wid for wid, line in by_id.items()
                     if poly.boundary.intersection(line).length > 1e-6])
             for poly in polygonize(unary_union(lines))]

    def match(wanted):                     # 精确 -> Jaccard >= 0.5 容差
        for poly, walls in faces:
            if set(walls) == wanted:
                return poly
        best, score = None, 0.5
        for poly, walls in faces:
            jaccard = len(set(walls) & wanted) / len(set(walls) | wanted)
            if jaccard > score:
                best, score = poly, jaccard
        return best

    rooms = []
    for rid, r in d["rooms"].items():
        hit = match(set(r["wallIds"]))
        rooms.append((rid, r.get("label"), hit.area / 1e6 if hit else None))
    return s, faces, rooms
```

这段**刻意**省略了三件会让数字偏离编辑器的事：曲线墙采样、墙身缓冲、洞口退洞。
补齐它们就是 `scripts/floorplan_io.py`（按编辑器模块分段，函数名一一对应）。
每一步对应的 shapely 图元汇总在 `floorplan_report.PIPELINE`，交互式 CLI 会直接打印。

## 十条硬性约定

以下十条是与编辑器结果一致的充分条件，任何一条漏掉都会出现"看起来对、结果不对"：
第 1–9 条漏掉是**数字**不对，第 10 条漏掉是**方向**不对（数字全对，图上是镜像的）。

| # | 约定 | 漏掉的后果 |
|---|---|---|
| 1 | `s = (hypot(a,b)+hypot(c,d))/2`；矩阵为单位阵 = 未标定 | 比例尺错，面积误差按平方放大 |
| 2 | `x_mm = x·s`，`y_mm = (imageHeight − y)·s` | y 不翻 → 图上下镜像 |
| 3 | 位置是**底图像素**，尺寸是**毫米**，不要统一乘 `s` | 墙厚变 `300·s`、面积整体偏 |
| 4 | 建墙链**先按 type 分组**，再用 `(thickness, curveMode)` 作键、度数 2 才延链 | 与其它类型相接处链断裂，墙身面积差 ~0.8% |
| 5 | 曲线采样取**链第一面墙**的 tension(0.95)/segments(16)，非末边少一个采样点 | 曲线墙几何与编辑器不符 |
| 6 | 缓冲 `half=thickness/2`、`quad_segs=16`、`mitre_limit=5`，闭合链按环缓冲 | 拐角处面积偏差；闭合链会被填实成实心块 |
| 7 | 修整顺序 外墙 > 砖墙 > 幕墙 > 内墙，参照系是**未退洞口**的实心带 | 轻墙穿过重墙门洞；不同墙体重复计量体积 |
| 8 | 洞口 `position` 是**弧长比例**、`width` 沿弧长、切割带沿**局部法向** | 门窗位置漂移，曲线墙上洞口切不穿 |
| 9 | 3D 按洞口高度分段拉伸（每段只减该段贯通的洞口） | 门窗洞贯通整层墙高，体积偏小 |
| 10 | `direction` 是**画布帧（y 向下）**的侧标，y 向上 mm 帧里要取反；画门用 `op.swing_normal` / `op.leaf_tip()`，别拿 `direction` 直接乘 `wall_normal` | 门扇开到墙的另一侧：卧室/卫生间门朝走廊开、入户门朝外开 |

第 10 条的成因：编辑器算符号法向（`symbolNormals`）用的是 y 向下的像素几何，读入器的
`wall_normal` 是同一公式算在 y 向上的 mm 几何上，两者差一次镜像。翻转坐标系改的是**手性**，
所以凡是 ±1 侧标（另有 `walls[].railingSide`、`verticals[].direction`）都要按同一规则检查，
不要假设符号能跨帧照搬。用 `load_floorplan(..., y_up=False)` 保留画布帧时不用翻，`swing_normal`
已按 `frame.y_up` 自动处理。**这条规则不止管门**：`railingSide` 已实现为
`plan.railing_band()`（单侧带，SVG/PNG 绘制采用）；柱/家具/文字/竖向的**局部帧 + 旋转**
同理，用 `floorplan_io.local_points(plan, rec, pts)`（或 `place_vertical`）走
局部 mm → 画布 px → `frame.pt`，不要在 mm 代数里直接旋（会把旋转的非正方形
footprint 画成镜像）；轴网基向量 `aligned_axes` 已改为与 `uv_from_px` 同一口径。

房间面提取用 `unary_union(采样段) → polygonize` 即可，与编辑器的半边（DCEL）遍历等价。

## 体检（读入后第一件事）

`plan.issues` 给每条异常打 `error / warning / info`，`report.summarize(plan)["issues"]`
可直接输出。**出现 `uncalibrated`（error）时不要给任何面积/长度结论**——那是有底图
但没标定的文件，mm 尺寸和像素位置不在同一尺度上。

真实文件里出现过、必须容忍的情况：

| issue code | 含义 | 处理 |
|---|---|---|
| `uncalibrated` | 有底图 + 单位矩阵 | 拒绝出量化结论 |
| `zero_length_wall` / `coincident_nodes` | 合并节点残留 | 保留记录、几何置空 |
| `room_dangling_wall_ids` / `room_face_unmatched` | 房间边界墙已删 | 精确匹配 → Jaccard 容差匹配 → 否则丢弃 |
| `room_face_shared` | 两个房间指向同一个面 | 面积不要直接求和；用 `summarize()["rooms"]["total_face_area_m2"]`（按面去重） |
| `opening_exceeds_wall` | `position·墙长 + width > 墙长` | 几何已夹到墙长；`opening.effective_width_mm` 是实际可用宽度（`width_mm` 保留导出值） |
| `node_wall_links_inconsistent` | `connectedWallIds` 过期 | 永远从 `walls[]` 反推度数 |

另外两个纯数据约束：

- `rooms[].label` 可能是 U+FFFD（上游编码丢字节，不可逆）。`room.label_text`
  会自动退回 color → 预设语义（卧室/客厅/走廊/卫生间/厨房/阳台…）。
  纯高位字节的 GBK-as-cp1252 乱码（`ÎÔÊÒ`）由 `repair_mojibake` / `label_text` 自动复原，
  含 ASCII 的拉丁名（`Café`）不动。
- `rooms[].color` 同时是语义分类（`ROOM_PRESETS`），不是装饰色。

## 验证新实现是否正确

四条互不依赖的检查，全过才算对齐：

1. **自洽**：`wall_solid(type, cut_openings=False).area` ≥ `wall_solid(type).area`；
   `band − solid` 应约等于门窗洞口的截面积之和。
2. **回归**：`FLOORPLAN_SAMPLE=<path> uv run pytest -q tests/test_reference_parity.py`（缺省用
   `assets/reference-floorplan.json`），期望 `scale=25.731177959342716`、外墙
   14.914740 / 10.970546 m²、8 个面、13 对相邻面。
   这些数字直接取自编辑器实现的输出。
3. **3D**：`plan.wall_slabs(type)` 的 z 分界应等于洞口高度值（0/900/2100/2400/3000），
   最顶一层等于未退洞的实心带面积；按 recipe §13 拉伸后每个 mesh 应 `is_watertight`。
4. **门开向**：`op.leaf_tip()` 落在门所服务的房间里；分隔私密房间与公共空间的门
   （卧室/卫生间/浴室 ↔ 走廊/客厅）扇叶在私密一侧。这是唯一一条"数字全对、只有方向错"
   的检查，回归用例 `tests/test_reference_parity.py::test_door_swings_open_into_the_room_they_serve`。

## 直接可用的实现

```bash
uv add shapely                        # core 只依赖 shapely
uv sync --extra png                   # 出 PNG 时才需要 matplotlib
uv sync --extra glb                   # 出 GLB 时才需要 trimesh
cp <skill>/scripts/floorplan_io.py .  # 读入器（协议 → 几何）
cp <skill>/scripts/floorplan_report.py .   # 摘要 + SVG/PNG/GeoJSON/GLB + 图元对照表
cp <skill>/scripts/floorplan_write.py .    # 写入器（布局 → 可导入 JSON）+ 导入判定
```

```python
from floorplan_io import load_floorplan
import floorplan_report as report

plan = load_floorplan("floorplan-*.json")    # 路径（str/Path）/ JSON 字符串 / dict
print(report.summarize(plan))                # 计数、面积、邻接、连通、问题
plan.wall_solid("exterior")                  # 真实墙身截面（mm²，已退洞）
plan.rooms["<id>"].area_m2                   # 墙中线围合面积
plan.rooms["<id>"].net_area_m2               # 扣墙厚
plan.room_adjacency()                        # 房间对 + 共享墙 + 可通行门
op = plan.openings["<id>"]
op.hinge_and_jamb()                          # 门：铰链端 / 门框端（hingeSide 口径）
op.swing_normal                              # 门扇指向的单位向量（已处理画布↔mm 手性）
op.leaf_tip()                                # 门扇端点：hinge→leaf_tip 画扇，再连到 jamb 画弧
plan.railing_band("<wall_id>")               # 栏杆单侧绘制带（手性已处理；solid 仍对称）
local_points(plan, rec, pts)                 # 柱/家具/文字局部 mm 落位（走画布帧）
plan.degrees()                               # 节点度；components() / isolated_nodes() 同类
plan.to_grid(geom)                            # 把 mm 几何旋到标定网格（仅展示用）
place_vertical(plan, rec)                     # 竖向构件落位图元（踏步/轿厢/箭头，帧感知）
vertical_rows(plan) / match_groups(...)       # 竖向落位摘要 / 跨文件同梯配对
plan.wall_slabs("exterior")                  # 按洞口高度分段的 3D 截面
plan.raw                                     # 未解析的原始记录（柱/家具/轴网/…）

# --- 写：生成布局 → 可导入 JSON ------------------------------------------------
from floorplan_write import (rooms_to_plan, build_document, check_importable,
                             save_floorplan, line, arc, curve)

rooms_to_plan(rings, labels=..., doors=..., units="mm"|"m")   # 铺排好的房间环
build_document(segments, openings=..., rooms=...)             # 只有墙中线时
check_importable(doc)        # .ok（编辑器能开）/ .clean（开出来一样）/ .report()
save_floorplan(doc, path)    # UTF-8，ensure_ascii=False

# --- 曲线墙（编辑器不存曲线几何：写控制点，它自己插值）------------------------
arc(center, radius, start_deg, end_deg, "exterior")   # 圆弧，控制点每 6°（0.08%·r）
curve(pts, "railing", tension=0.95, segments=16)      # 任意控制点
line((x0, y0), (x1, y1))                              # 环里的显式直线边
# 都能混进 build_document 的 segments，或作为 rooms_to_plan 的环边（类型可省）

report.write_png(plan, "plan.png")           # 平面图（matplotlib）
report.write_svg(plan, "plan.svg")
report.write_geojson(plan, "plan.geojson")
report.write_glb(plan, "plan.glb")           # 3D（trimesh，需 --extra glb）
```

命令行**不需要记参数**：直接跑，它会列出 `./data/*.json` 让你选文件、选动作；
每完成一步都会打印用到的图元与算法（内容就是 `report.PIPELINE`）。

```bash
uv run python scripts/floorplan_inspect.py             # 交互：选文件 → 选动作
uv run python scripts/floorplan_inspect.py plan.json   # 脚本用法：只打印摘要
```

菜单：`1` 摘要表（含“两个房间同面”警告与去重后的面合计）、`2` 平面图 PNG+SVG、
`3` GeoJSON、`4` GLB、`5` 讲解（一条流水线从 `LineString` 到 `extrude_polygon`）。
产物写到 `out/<文件名>/`。

技能自带一个合成样例 `assets/sample-floorplan.json`（2 房间 / 7 墙 / 3 洞口）；
`tests/` 里 130 个用例覆盖核心算法、配方、交互式 CLI、SVG/PNG、竖向绘制、手性口径、TS 对账，
以及写侧的 89 个（节点合并 / 打断 / 合并 / 面集合相等 / 洞口 span 与方向 / 铺排校验 /
导入判定三档严重级别 / 曲线原语与弧步长 / 曲线上插控制点与去重 / 带弧的环 / 曲线上的洞口）。

写侧的最终对账不靠复刻：拿 `floorplan-konva` 源码写一个临时 vitest，直接调用真实的
`parseFloorplanImport` + `extractRooms` + `findRoomFaceByWallIds`（配方见 protocol §6.8）。

## 常见追问怎么回

- "每个房间多大" → `room.area_m2`（墙中线，和编辑器侧栏一致）；
  "实际能用多大" → `room.net_area_m2`（扣墙厚）。两者别混用；
  "一层多少面积" → `summarize()["rooms"]["total_face_area_m2"]`（按面去重，房间行会重复计同面）。
- "哪里是承重墙" → 数据只有 `type`，`exterior/brick_wall` 按重墙处理；
  没有材料、结构信息，不要臆造。
- "层高多少" → JSON 里**没有**，是导出假设值（默认 3000，`HeightParams`）。
- "朝向" → `frame.aligned_axes()`（标定后的网格方向），或轴网 `rotation`。
- "导出 3D" → `report.write_glb(plan, "plan.glb")`；原理见 recipe §13。
  要 IFC 请回编辑器导出（本技能只读 JSON）。
- "柱/家具/轴网/楼梯呢" → 没进读入器：字段是自足参数，recipe §10–§12 十行以内。
- "功能关系/泡泡图" → recipe §2.1：气泡=房间面，边=共墙，实线=有门；数据用
  `face_adjacency()` 或 `summarize()["adjacency"]`（面-面，不会把同面房间交叉相乘）。
- "门开向 / 门扇怎么画 / 图上门的开向反了" → `op.hinge_and_jamb()`、`op.swing_normal`、
  `op.leaf_tip()`（第 10 条）；典型症状是内门朝走廊开，别改数据、别改 `wall_normal`，
  只是 y 向上帧里 `direction` 没镜像。`tests/test_reference_parity.py::
  test_door_swings_open_into_the_room_they_serve` 就是这个 bug 的回归。
- "楼梯/电梯/扶梯怎么画 / 多个导出里楼梯在哪" → `floorplan_verticals.py`：
  `generate_vertical_geometry`（六种 kind 的踏步/折断线/轿厢图元）、`place_vertical`
  （落位，手性已处理）、`vertical_rows` / `match_groups`（多 json 落位表与同梯配对），
  或直接 `python scripts/floorplan_verticals.py a.json b.json`。SVG/PNG 自动画竖向图层。

## 文件

```
SKILL.md                    技能正文（协议要点、十条约定、体检、验证、写入入口）
README.md                   仓库说明：数据从哪来、怎么装、怎么跑
references/protocol.md      数据协议（§1–§5 读：字段/单位/语义/异常；§6 写：W1–W34 规则表）
references/algorithms.md    算法复刻（公式 + 参数 + 实测对账）
references/recipes.md       分析配方（面积/邻接/工程量/掩膜/疏散/可选实体/3D）
scripts/floorplan_io.py     读入器：十条约定 + 体检（只依赖 shapely）
scripts/floorplan_report.py 摘要 + SVG/PNG/GeoJSON/GLB + PIPELINE 图元对照表
scripts/floorplan_verticals.py 竖向构件：六种 kind 逐 kind 图元、落位、多文件配对 CLI
scripts/floorplan_inspect.py 交互式 CLI（选文件 → 选动作 → 打印用到的图元）
scripts/floorplan_write.py  写入器：rooms_to_plan / build_document / check_importable /
                            line · arc · curve（曲线墙控制点，见 protocol §6.9）
assets/sample-floorplan.json 合成样例（2 房间 / 7 墙 / 3 洞口）
assets/reference-floorplan.json 真实导出（回归对账用的样本；ok 但有 defects）
assets/stairwell-only.json  空白画布导出（与生成器产出同构：单位阵 + 零 metadata）
tests/                      160 个用例（含与编辑器实现的回归对账；写侧 89 个，含曲线墙）
```
