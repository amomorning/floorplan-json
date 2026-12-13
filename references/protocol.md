# FloorPlan JSON 数据协议

本文件是 `floorplan-konva` 导出 JSON 的完整字段说明书，也是本技能的权威口径；
与实际导出数据冲突时，以导出数据为准。

## 1. 顶层结构

`ExportService.exportToJSON()` 输出：

```json
{
  "version": "1.0.0",
  "exportedAt": "2026-11-25T06:57:51.231Z",
  "nodes":      { "<id>": {...} },
  "walls":      { "<id>": {...} },
  "openings":   { "<id>": {...} },
  "columns":    { "<id>": {...} },
  "rooms":      { "<id>": {...} },
  "verticals":  { "<id>": {...} },
  "furniture":  { "<id>": {...} },
  "texts":      { "<id>": {...} },
  "axisGrids":  { "<id>": {...} },
  "imageTransform": { "a": 25.12, "b": -5.55, "c": 5.55, "d": 25.12, "e": 0, "f": 0 },
  "metadata": { "imageWidth": 811, "imageHeight": 648 }
}
```

- 九个实体表永远存在，可以为空对象 `{}`（不是 `null`、不是数组）。
- 读入器（`floorplan_io.py`）只解析会派生几何的三表：`nodes / walls / openings / rooms`。
  `columns / furniture / texts / axisGrids / verticals` 是自足参数，直接读 `plan.raw`，
  配方见 `recipes.md` §10–§12。
- 主键是 UUID 字符串，同时冗余存在每条记录的 `id` 字段里。
- `version` 目前恒为 `"1.0.0"`，没有做语义化兼容分支；`exportedAt` 是 ISO-8601 UTC。
- `imageTransform` 可能缺省（旧数据），缺省按单位矩阵处理。
- `metadata` 为底图像素尺寸；空白画布是 `0 x 0`。

## 2. 单位与坐标（最容易出错的部分）

| 量 | 单位 | 字段 |
|---|---|---|
| 位置 | **底图像素**（原点左上，y 向下） | `nodes[].x/y`、`columns/furniture/verticals/texts[].x/y`、`rooms[].points[]`、`rooms[].labelPos`、`axisGrids[].gridOffsetX/Y`、`axisGrids[].extent`、`metadata.imageWidth/Height` |
| 尺寸 | **毫米** | `walls[].thickness`、`openings[].width`、`columns[].width/height`、`furniture[].width/height`、`verticals[]` 全部尺寸参数、`texts[].fontSize` |
| 角度 | **度，屏幕上顺时针为正** | `columns/furniture/verticals/texts[].rotation` |
| 角度 | **弧度** | `axisGrids[].rotation`；`imageTransform` 的方向 `atan2(b, a)` |

像素→毫米只有一个比例 `s`（`TransformService.extractScale`）：

```
s = ( hypot(a, b) + hypot(c, d) ) / 2        // mm per px
```

编辑器写出的矩阵是相似变换 `similarityMatrix(scale, θ)`：
`a = s·cosθ, b = s·sinθ, c = −s·sinθ, d = s·cosθ, e = f = 0`。因此
`det = s²`、`e/f` 恒为 0——矩阵里没有平移，不要指望它把图纸挪到原点。

三种标定状态必须区分（DXF / IFC 导出器也按这个规则拒绝导出）：

| 状态 | 判据 | 含义 |
|---|---|---|
| 已标定 | 矩阵 ≠ 单位矩阵，且有底图 | `s` 可信，mm 尺寸与像素位置一致 |
| 未标定 | 矩阵 = 单位矩阵，且有底图 | **比例未知**：mm 尺寸（墙厚、门窗宽）与像素位置不在同一尺度上，任何面积/长度结论都不可信 |
| 空白画布 | 无底图（`imageWidth/Height` 为 0） | 1 个世界单位 = 1 mm，`s` 取 1 |

输出坐标建议与 DXF / IFC 导出器保持一致（`ifcModel.ts`）：

```
x_mm = x_px * s
y_mm = (imageHeight − y_px) * s        // 翻成 y 向上
```

这样得到的就是施工图坐标：单位 mm、y 向上、可直接与 DXF/IFC 结果比对。
需要与底图逐像素对齐时（例如生成掩膜）改用 `y_mm = y_px * s`，保持一致即可。

**翻 y 会翻手性**：所有 ±1 侧标——`openings[].direction`、`walls[].railingSide`、
`verticals[].direction`——都是在画布帧（y 向下）里定义的。同一面墙的同一侧，在
y 向下帧与 y 向上帧里法向符号相反，所以"往哪边"的符号（门扇、栏杆投影、梯段方向）
在 y 向上坐标里必须镜像后再用；直接照搬符号会画成镜像结果。读入器把这条规则收进了
`OpeningGeom.swing_normal` / `leaf_tip()`（按 `frame.y_up` 自动处理），见 §3.3 与
`algorithms.md` §6。用 `load_floorplan(..., y_up=False)` 保留画布帧时不需要镜像。

## 3. 实体字段

### 3.1 nodes

```json
{ "id": "...", "x": 520.9, "y": 58.7, "connectedWallIds": ["..."],
  "cornerStyle": { "type": "mitre", "param": 0 }, "capStyle": "flat" }
```

- `connectedWallIds` 是**派生缓存**，真实权威是 `walls[]` 的 `startNodeId/endNodeId`。
  已有真实文件中该字段与墙体不一致，读入后应重算。
- `cornerStyle.type`: `mitre` | `round` | `bevel`（墙体转角样式），`capStyle`:
  `flat` | `round` | `square`（墙链端头样式）。两者都可缺省。
- 不同 id 的两个节点可能坐标完全相同（编辑合并后残留），真实数据里常见。

### 3.2 walls

```json
{ "id": "...", "startNodeId": "...", "endNodeId": "...",
  "thickness": 300, "type": "exterior", "railingSide": 1,
  "curveMode": "straight", "curveTension": 0.95, "curveSegments": 16 }
```

- `type`: `exterior` | `interior` | `curtain_wall` | `railing` | `brick_wall` | `level_change`。
  - 默认厚度（编辑器默认值）：外墙 300、内墙 200、幕墙 100、栏杆 80、砖墙 240。
  - `level_change`（高差）**只有标注意义**，没有实体墙身。
  - `railing`（栏杆）画成细线 + 投影线，`railingSide`（±1）决定投影偏移方向。
    体量口径（IFC）仍是对称带环（`wall_solid("railing")`，与
    `buildPresentationWallRings` 一致）；绘制口径用读入器的 `railing_band()`
    —— 单侧带，按第 10 条手性规则自动翻侧，`write_svg` / `write_png` 已采用。
- `curveMode`: `straight`（缺省）| `curve`。曲线墙几何**不存盘**，由节点坐标 +
  相邻同链曲线墙做向心 Catmull-Rom 插值得到。
- `curveTension`（0–1.5，缺省 0.95）、`curveSegments`（4–64，缺省 16）是**链级**参数：
  同链取第一面墙的值，整链共用。

### 3.3 openings

```json
{ "id": "...", "wallId": "...", "type": "door", "position": 0.2215,
  "width": 1084.46, "direction": 1, "hingeSide": "end",
  "spanWallIds": ["...", "..."], "fromRecognition": true, "sourceBoxId": "..." }
```

- `type`: `door` | `door_double` | `window` | `opening` | `sliding` | `revolving`。
- `wallId` 是**锚定墙**：删除、吸附、分组、`position` 全部以它为准。
- `position` 是**弧长比例（0–1）**，量在锚定墙的**采样中线**上，不是弦长比例；
  直线墙两者相等，曲线墙必须按采样几何算。`width` 是沿弧长的**毫米**宽度。
- 洞口从 `position` 起沿弧长向后铺 `width`；超出墙长时编辑器不裁剪（会画到墙外），
  读取时应报警。
- `spanWallIds`（跨节点洞口）：从锚墙开始的**有序连续**墙链，`spanWallIds[0] === wallId`。
  缺省或单元素等价于普通单墙洞口。约束：同类型、同厚度、逐段共享节点。
- `direction`（±1）只控制门窗符号往墙的哪一侧开；`hingeSide`（`start`/`end`，仅门）
  选择铰链在哪一端。`direction` 是**画布帧口径**：y 向下帧里的符号侧标，翻成 y 向上坐标后
  要取反（§2 的手性说明）。直接用 `direction × wall_normal` 会得到镜像结果——实测一份真实
  导出里 9 扇门有 7 扇开到墙的另一侧。读入器给的是 `op.swing_normal`（已镜像）和
  `op.leaf_tip()`（门扇端点）；`hingeSide` 与帧无关，只在两端之间选一个。
- `window` 不可通行；其余五种算可通行（`RoomService.PASSABLE_OPENING_TYPES`）。
- 识别产生的数据 `width` 往往不是整数（例如 1084.46），是实测跨度，不必取整。

### 3.4 rooms

```json
{ "id": "...", "wallIds": ["..."], "label": "卧室", "color": "#8DCBEB",
  "points": [{ "x": 1, "y": 2 }], "labelPos": { "x": 1, "y": 2 } }
```

**房间不存多边形**，只存边界墙 id；多边形在运行时由墙体图重算（平面图面提取）。
`points`（手绘房间）存在时改为“直接用这个环”，与 `wallIds` 互斥。

- `wallIds` 里可能出现已删除的墙 id（真实数据里确实有），这时要么按“容差匹配”
  找最接近的面，要么丢弃该房间。
- `color` 不只是颜色：它同时是语义类别，按编辑器内置调色板映射：

  | color | label | 含义 |
  |---|---|---|
  | `#D6FC9C` | 户外 | outdoor |
  | `#F2DD72` | 窗户 | window zone |
  | `#8DCBEB` | 卧室 | bedroom |
  | `#E085F2` | 客厅 | living |
  | `#F2793D` | 门 | door zone |
  | `#8585CC` | 功能房 | utility |
  | `#46A770` | 厨房 | kitchen |
  | `#D9414E` | 走廊 | corridor |
  | `#3D58B3` | 卫生间 | bathroom |

- `label` 是自由文本，可能为空、可能是 `"1"`/`"2"` 这类临时编号，也可能因为上游
  编码问题变成一串 U+FFFD（真实文件里出现过）。此时用 color 映射的语义更可靠。
- `labelPos` 缺省时标签落在“面内心点”（凸多边形的形心，凹多边形的
  pole of inaccessibility）。

### 3.5 columns

```json
{ "id": "...", "x": 100, "y": 120, "shape": "rectangle",
  "width": 400, "height": 600, "rotation": 90 }
```

- `shape`: `circle` | `square` | `rectangle`。
- `circle` 用 `width` 作**直径**（忽略 `height`）；`square` 用 `width` 作边长。
- 中心点定位，`rotation` 是度、屏幕顺时针。

### 3.6 verticals（竖向构件）

`kind` 决定参数集，几何在编辑器运行时由 `VerticalGeometryService` 生成（导出不存盘）：

| kind | 参数 | 包围盒（mm） |
|---|---|---|
| `stair_straight` | `stairwellWidth, stairwellLength, floorHeight, direction, floorType, stepCountOverride?` | `tread × 总踏步数` × `梯段净宽` |
| `stair_u` | `stairwellWidth, stairwellLength, floorHeight, stairwellGap, floorType, stepCountOverride?` | `2·梯段宽 + 梯井` × `每跑踏步·踏面 + 平台深` |
| `elevator` | `shaftWidth, shaftDepth` | `shaftWidth × shaftDepth` |
| `escalator` | `width, floorHeight, direction` | `2·2500 + floorHeight/tan30°` × `width` |
| `steps` | `stairwellWidth, stairwellLength, floorHeight, direction, stepCountOverride?` | `踏面·踏步数` × `台阶宽` |
| `ramp` | `rampWidth, rampLength, slopePercent, direction` | `rampLength × rampWidth` |

踏步/踏面由 `StairCalculator` 双向推导：目标踢面 165 mm、最小踏面 260 mm、
最小平台 1200 mm；`stairwellLength` 决定踏面（`platform` 之外的余量均分），
再被 260 mm 下限夹住。逐 kind 绘制图元与落位已移植进 `floorplan_verticals.py`
（`generate_vertical_geometry` / `place_vertical`），配方见 recipes.md §11。

### 3.7 furniture

```json
{ "id": "...", "symbolId": "bed_double", "x": 100, "y": 90,
  "width": 1800, "height": 2000, "rotation": 0, "flipped": false }
```

`symbolId` 指向内置参数化图库（`BUILTIN_SYMBOLS`，10 个常用 + 5 个隐藏的竖向构件符号）
或后端 DXF 图块 UUID。数据里只存包围盒与变换，图元要自己重画或按包围盒近似。

### 3.8 texts

```json
{ "id": "...", "x": 60, "y": 70, "text": "主卧", "fontSize": 300, "rotation": 0 }
```

`(x, y)` 是文本框**左上角**锚点，`fontSize` 是毫米级字高，`text` 可含 `\n`（无自动换行）。

### 3.9 axisGrids（轴网）

```json
{ "id": "...", "schemeId": "...", "rotation": 0.0,
  "gridOffsetX": 0, "gridOffsetY": 0,
  "verticalAxes": [10, 22, 40], "horizontalAxes": [10, 22],
  "extent": { "minU": -500, "maxU": 900, "minV": -300, "maxV": 700 } }
```

命名与直觉相反，按 `AxisGridLayer` 的用法读：

- `horizontalAxes` = **竖线**（纵轴 ①②③）的 u 坐标；
- `verticalAxes` = **横线**（横轴 A B C）的 v 坐标；
- 轴位置是**轴网自身坐标系**下的像素坐标，落到世界坐标为

  ```
  X = gridOffsetX + u·cos(rotation) − v·sin(rotation)
  Y = gridOffsetY + u·sin(rotation) + v·cos(rotation)
  ```

- `extent` 是轴线的绘制范围（同坐标系）；缺省时由底图四角投影到轴网坐标得到，
  再缺省用 ±5000 px。

## 4. 语义不变量

1. **墙是链的成员**，不是一个孤立线段：只有“同厚度 + 同 curveMode”且节点度数为 2
   的相邻墙才会连成一条链；链级参数（曲线张力、转角样式）与链的缓冲几何绑定。
2. **房间由墙图决定**：面 = 墙体中线平面图的有界面；房间 = 一组边界墙 id。
   改墙不自动改房间记录，因此房间的 `wallIds` 可能过期。
3. **门窗是墙上的参数**，不是独立几何：位置是弧长比例，宽度沿弧长。
4. **竖向构件/家具是参数化符号**，记录里没有图元，只有参数与包围盒。
5. **只有 `exterior / interior / curtain_wall / brick_wall / railing` 有实体墙身**；
   `level_change` 只是标注。不同类型相接时按强度顺序修整：
   外墙 > 砖墙 > 幕墙 > 内墙（`WallBufferService.WALL_TRIM_ORDER`）。
6. `fromRecognition` / `sourceBoxId` 只是溯源标记，不影响几何。

## 5. 真实数据里见过的异常

读到这些不要惊讶，先按表处理再分析：

| 现象 | 后果 | 处理 |
|---|---|---|
| 零长墙 + 坐标重复的节点 | 缓冲几何为空；面提取时退化为一个点 | 保留记录、几何置空；报 `zero_length_wall` / `coincident_nodes` |
| 房间 `wallIds` 指向已删除的墙 | 面无法精确匹配 | 先精确匹配，再按 Jaccard ≥ 0.5 容差匹配；报 `room_dangling_wall_ids` |
| 两个房间指向同一个面 | 面积重复计算 | 去重后报 `room_face_shared`，不要直接求和 |
| `label` 含 U+FFFD | 语义丢失（不可逆） | 用 color → 预设名兜底 |
| `connectedWallIds` 与实际墙体不一致 | 依赖它会算错节点度数 | 永远从 `walls[]` 反推 |
| 洞口 `position·墙长 + width > 墙长` | 门窗画到墙外 | 报 `opening_exceeds_wall`；几何夹到墙长，`effective_width_mm` 是实际宽度 |
| 有底图但矩阵是单位阵 | mm 尺寸不可信 | 报 `uncalibrated`（error），拒绝出面积/工程量结论 |


## 6. 写入协议（程序生成 → 导入编辑器）

前面 §1–§5 讲怎么**读**导出；这一节讲怎么**写**一个编辑器能导入的文件。
入口是编辑器的「新建图纸 → 📄 导入 JSON」，解析器是 `utils/floorplanImport.ts`
的 `parseFloorplanImport`，随后由 `PersistenceService.saveImportedDrawingDataLocal`
落成一条图纸记录。下面每条规则都标注了 enforcing 的编辑器函数；参考实现是
`scripts/floorplan_write.py`（`rooms_to_plan` / `build_document` / `check_importable`）。

**读侧的那套「容差」在写侧不存在。** 读入器对过期 `wallIds` 做 Jaccard 容差匹配，是为了
容忍真实导出里的脏数据；编辑器运行时只做 `findRoomFaceByWallIds` 的**集合相等**匹配，
不等的房间直接不渲染（`RoomLayer`：`if (!face) return null`）。生成器没有借口产出
不匹配的房间，所以写入器把「恰好等于某个面」作为硬约束。

### 6.1 空白画布契约（坐标与单位）

| 规则 | 必须 | 编辑器依据 | 违反的后果 |
|---|---|---|---|
| W1 | 无底图导入时：`imageTransform` = 单位阵，`metadata.imageWidth/Height` = 0 | `blankCanvasView.ts`（"one world unit = 1 mm"）；`NewDrawingDialog`：`backgroundWidth: hasImage ? … : 0` | 幻影底图：导入对话框提示「重新上传同一张底图」，格网/缩放按 px 口径算 |
| W2 | 此时 `nodes[].x/y` 直接写 **毫米**，画布帧（原点左上，**y 向下**） | `extractRooms` 直接拿 `nodes[].x/y` 当世界坐标；`Sidebar` 面积 = `face.area * scale² / 1e6` | 写成「mm 数值 + `a=10` 的假标定」→ 面积错 100 倍（真实事故：首个 RVD 导出器） |
| W3 | 不要为了让数字好看而发明比例尺。比例尺只属于「有底图、位置真的是像素」的导出 | `TransformService.extractScale` | `units_transform_mismatch`：节点量级与所声称的底图尺寸不符 |

`check_importable` 的 `units_transform_mismatch` 判据：有标定（`scale ≠ 1`）且节点范围超出
`metadata` 图像尺寸 1.5 倍以上。真实导出（节点画在图上）不会触发；mm 伪装成 px 会触发。

### 6.2 顶层结构

| 规则 | 必须 | 编辑器依据 |
|---|---|---|
| W4 | 九张实体表**都存在**，且都是对象 `{}`（不是数组、不是 `null`） | `parseFloorplanImport`：`isRecord(json.nodes)` 否则拒绝；其余表 `isRecord` 否则当 `{}` |
| W5 | `nodes` 是**唯一必需**的表 | 同上：缺少 → `缺少节点数据（nodes）` |
| W6 | `version` 写 `"1.0.0"`；其它值只产生 warning（"已尽力导入"） | `KNOWN_VERSION` |
| W7 | 主键用 UUID v4；每条记录的 `id` 字段 = 它的键；**九张表之间 id 不重复** | `models/*.ts` 的 `generateId()`；多处以 id 作 Map 键 |

### 6.3 墙图（`nodes` / `walls`）

| 规则 | 必须 | 编辑器依据 | 违反的后果 |
|---|---|---|---|
| W8 | 坐标先按 `round(x·1000)/1000` 取整再合并节点；两个节点不得同坐标 | `RoomService.nodeWalls` 的 `coordKey` | 编辑器把它们当一个节点，但你的 `connectedWallIds`/面归属会错 |
| W9 | 零长墙直接丢弃 | `wallCenterline` 对零长返回空 | 面提取退化 |
| W10 | **在每个 T 接头 / 十字交叉处打断**所有相接的墙，让交点成为共享节点 | `nodeWalls` 会在内部打断，但子段**继承父墙 id**；而洞口 `position` 按**锚墙自身**弧长度量（`openingToWorldCoords`） | 不打断：门只能按整面长墙的比例定位；`spanWallIds` 无法表达 |
| W11 | 打断后，**同 (type, thickness) 且共线、中间节点度数为 2** 的段合并回一面墙 | `buildWallChains` 的成链规则 | 不合并：`position` 的分母随生成器的切分方式变化，结果不可复现 |
| W12 | **直线墙统一存成「起点字典序小于终点」**（左→右 / 上→下） | `buildOpeningSpan`：从锚墙 `startNodeId → endNodeId` 走，下一面墙须以该节点为端点 | 两面墙共享各自的 **start** 节点时，跨节点洞口的链**无法成立** |
| W13 | `type` 只能是六种之一；`thickness` 用编辑器默认值（外墙 300 / 内墙 200 / 幕墙 100 / 栏杆 80 / 砖墙 240）除非你有理由偏离 | `WallType`；`useCanvasStore.DEFAULT_*_WALL_THICKNESS` | 未知类型被当成无实体 |
| W14 | `connectedWallIds` 必须与 `walls[]` 一致（它是缓存，编辑器加载时**不重算**） | `restoreFromData` 直接 `addNode(node)`；度数在首次编辑前读它 | 度数错 → 链/缓冲错 |

### 6.4 洞口（`openings`）

| 规则 | 必须 | 编辑器依据 | 违反的后果 |
|---|---|---|---|
| W15 | `position` ∈ [0, 1]，是**近边**在锚墙（`wallId`）**自身**弧长上的比例；`width` 是**毫米**、沿弧长 | `openingToWorldCoords`：`s_start = position × anchorLength` | 门漂移 |
| W16 | `width` 必须 **小于**洞口所在直线上同类型墙的总长 | 编辑器不裁剪（会画到墙外） | `opening_exceeds_wall` |
| W17 | 跨节点洞口：`spanWallIds[0] === wallId`，链按「锚墙 start → … → 末墙 end」**可走通**，逐段共享节点，**同 type 同 thickness** | `buildOpeningSpan`；`Opening.spanWallIds` 注释 | 链不通 → 退化为单墙洞口，门画到墙外 |
| W18 | `direction`（±1）是**画布帧**侧标。写入器就在画布帧里工作，所以编辑器公式原样适用：`wallNormal = (-dy, dx)`，`direction = +1` → 门扇在 `wallNormal` 一侧 | `openingToWorldCoords`：`openingNormal = direction > 0 ? wallNormal : -wallNormal` | 门开到墙的另一侧（读侧第 10 条的手性陷阱在写侧不存在——前提是你用画布帧） |
| W19 | `hingeSide`（`start`/`end`）只对 `type: "door"` 有意义；窗不要写 | `createOpening` | — |
| W20 | `type` ∈ `door / door_double / window / opening / sliding / revolving`；`window` 不可通行，其余可通行 | `PASSABLE_OPENING_TYPES` | 房间连通性判定错 |

给定目标房间让写入器算 `direction`（`swing_into`），比手算符号可靠：它用房间质心对墙法向做点积。

### 6.5 房间（`rooms`）

| 规则 | 必须 | 编辑器依据 | 违反的后果 |
|---|---|---|---|
| W21 | **`wallIds` 的集合必须恰好等于某个面的边界墙集合**（面 = 墙中线的有界面） | `findRoomFaceByWallIds`：长度相等且每个 id 都在 | **房间不渲染**（静默） |
| W22 | 面的边界墙集合要用**编辑器同款算法**求：先把所有墙在交点处节点化，再有界面；子段继承父墙 id | `extractRooms` | 自写一套面提取会与编辑器漂移 |
| W23 | `color` 用预设色（它同时是语义类别，见 §3.4 的表）；只有 `label` 没有语义时，编辑器侧栏按 color 归类 | `ROOM_PRESETS` | — |
| W24 | `label` 自由文本，UTF-8；写文件用 `ensure_ascii=False` | 编辑器原样写出 | 乱码 |

**生成器最稳的绑定方式是「给一个内点」**（`rooms_to_plan` 用 `representative_point`），让写入器去找包含它的面，
而不是自己维护 `wallIds`——后者要求你先正确完成了 W10/W11 的打断与合并。

### 6.6 校验：交付前必跑

`check_importable(doc)` 复刻了编辑器的导入判定，按**编辑器的真实严重级别**分三档：

| 档 | 含义 | 码 |
|---|---|---|
| **blocking**（`ok=False`） | 对话框拒绝，或几何必然错 | `missing_nodes`、`entity_map_not_object`、`units_transform_mismatch`、`reader_failed` |
| **defects**（`clean=False`） | 编辑器容忍并加载，但运行时**静默丢几何** | `room_face_unmatched`、`zero_length_wall`、`coincident_nodes` |
| **warnings** | 对话框显示的提示，照搬原文 | 版本不符、`N 面墙引用的端点节点缺失`、`底图图片不随 JSON 导出…` |

`ok` 回答「编辑器能不能打开」，`clean` 回答「打开后是不是和我想的一样」。**生成器的交付标准是 `clean`。**
skill 自带的 `reference-floorplan.json` 是真实导出，`ok=True` 但有 defects（协议 §5 表里那些脏数据）——
这正是两档分开的理由。

### 6.7 两条路径怎么选

```python
from floorplan_write import rooms_to_plan, build_document, check_importable, save_floorplan

# A. 你有的是「铺排好的房间多边形」（矩形 / L 形 / 任意环，米或毫米）
doc = rooms_to_plan([ring_a, ring_b, ...], labels=["卧室", "客厅"], doors=[("卧室", "客厅", 0.5, 900, "卧室")])

# B. 你有的是「墙中线段」（可能没有房间、可能 L 形相接、可能带院子）
doc = build_document([((0, 0), (6000, 0), "exterior"), ...], openings=[...], rooms=[{"point": (x, y), "label": "卧室"}])

# 曲线：控制点落在理想曲线上，其余交给编辑器的 Catmull-Rom（§6.9）
doc = build_document([arc((6000, 3000), 3000, -90, 90, "exterior"),      # 圆弧
                      curve([(0, 0), (1500, 400), (3000, 0)], "railing")])  # 任意控制点
doc = rooms_to_plan([[line((0, 0), (4500, 0)), arc((4500, 1500), 1500, -90, 0), ...]],  # 带圆角的环
                    labels=["大厅"])

assert doc.check().clean, doc.check().report()
save_floorplan(doc, "floorplan-mine.json")
```

`rooms_to_plan` 的边分类是纯几何的（节点化后数每段被几个环覆盖），所以调用方**不需要**在 T 接头
处预先打断环的边，L 形、带院子的环都能用；它会校验铺排无重叠、无缝隙（可 `connected=False`、
`allow_holes=True` 放宽）。

### 6.8 最终对账：用真实编辑器跑一遍

`check_importable` 是复刻，不是编辑器本体。能拿到 `floorplan-konva` 源码时，写一个临时
vitest 文件直接调用真实函数，跑完即删：

```ts
import { parseFloorplanImport } from './floorplanImport';
import { extractRooms, findRoomFaceByWallIds, roomAdjacency, hasDoorBetween } from '../services/RoomService';
const r = parseFloorplanImport(readFileSync(path, 'utf-8'));   // r.ok, r.warnings
const faces = extractRooms(r.payload.data.walls, r.payload.data.nodes); // face.area / 1e6 = m²
findRoomFaceByWallIds(faces, room.wallIds);                    // 非 null 才会渲染
hasDoorBetween(adjacency.sharedWallId, openings);              // 注意第一个参数是 wallId
```

直线记录（本协议的数字来源）：RVD 布局 3 房间 / 2 门 → 导入 ok、0 warning、
`extractRooms` 面积 `9.600 / 13.200 / 13.200 m²`、3 房间 MATCH、两条邻接 `relation=door`。

曲线还要多比三样（样例见 §6.9 末尾的实测记录）：`buildWallSpans` 与读入器 `wall_span`
**逐点**相等（这是曲线的最终裁决）、`catmullRom` 在开放/闭合两种模式下逐点相等、
洞口宽度沿**弧**量且编辑器与读入器的起止点逐位相同——不要用 `hypot(end − start)`，
那是弦长，弯曲的洞口必然比声明的窄（半圆上 900 mm 的门弦长 896.6）。

### 6.9 曲线墙（`curveMode: "curve"`）

编辑器**不存曲线几何**。一面「曲线墙」就是两个节点之间的普通墙，多带一个
`curveMode: "curve"`；编辑器加载时把**同一条链**上的控制点用向心 Catmull-Rom
（`utils/curve.ts`，α = 0.5，`tension` 默认 0.95，每条控制边 `segments` 默认 16 个采样）
重新插值成曲线，再**按墙切成采样跨度**（`WallGeometryService.chainSampledSpans`）。
所以写入器的任务只有一句话：**把生成器的曲线变成一组「编辑器会画成同一条曲线」的控制节点**。

| 规则 | 必须 | 编辑器依据 | 违反的后果 |
|---|---|---|---|
| W25 | 曲线 = **落在理想曲线上的控制点**，相邻两点各成一面 `curveMode: "curve"` 墙；不要写采样点（那是几百面短墙） | `computeWallSpans`、`catmullRom` | 墙数爆炸，每面墙都是可拖动的节点 |
| W26 | 链的成员：同 `type`、同 `thickness`、同 `railingSide`、同 `curveMode`，且只在「**恰好两面这样的墙相遇**」的节点处延续；`tension`/`segments` 取**链的第一面墙** | `buildWallChains`（采样路径只数曲线墙）；`chainSampledSpans` | 参数只写在第一面墙上 → 换墙序就变形。**写入器把参数写在链的每一面墙上**，与顺序无关 |
| W27 | 开放链两端用**夹取虚拟点**：端部切线 = 指向第二个控制点的**弦方向**，不是曲线的真实切线 | `catmullRom.getP`（`i < 0 → points[0]`） | 弧与直墙「相切」处中线有 `step/2` 的折角；减小步长可减轻 |
| W28 | 闭合环（首尾控制点相同）按 `closed = true` 插值，整环是一条链 | `chainSampledSpans` 的 `isClosed` | 环上有一个度数 ≠ 2 的节点 → 链断开，接缝处按开放链处理（有折角） |
| W29 | **每个交接处都是共享节点**：直线端点落在曲线内部时，在**采样曲线的垂足**处插入一个控制点并在此断开曲线；被接的墙端移到垂足 | `SplitWallCommand`（注释原话：*a split on a curve wall inserts a control point ON the sampled curve, and the chain keeps its curvature*）；`WallTool` 的 `needsSplit` | 端点悬空（不在采样线上）→ 面不闭合；或穿过曲线无节点 → 编辑器里两面墙不相连 |
| W30 | 洞口在曲线上：`position` 仍是**锚墙自身采样弧长**的比例，`width` 沿**采样弧**量；跨控制边时 `spanWallIds` 沿链延伸，链必须可从锚墙 start 走到末墙 end | `openingToWorldCoords`（`polylinePointAtArc`）、`buildOpeningSpan` | 用弦长量宽度 → 弯曲的洞口看起来「短了」（半圆上 900 mm 的门弦长 896.6，这是对的） |
| W31 | `direction` 在曲线上用**洞口近边处的局部切线**：`wallDir = tangent`，`wallNormal = (−dy, dx)`，`+1` → 法向侧 | `openingToWorldCoords`：`wallDir = startHit.tangent` | 用弦方向算 → 门扇偏到错误的一侧 |
| W32 | `curveTension` ∈ [0, 1.5]、`curveSegments` 为 [4, 64] 的整数；编辑器**加载时不校验**，直接拿去画 | `MAX_TENSION`、`utils/curve.ts` 注释 | 怪曲线 / 采样爆炸 |
| W33 | 只有一个控制边（2 点）的「曲线」链画出来是**直线** | `chainSampledSpans`：`rawPts.length < 3 → fallback` | `curveMode` 形同虚设（`curve_chain_degenerate`） |
| W34 | 同型直线墙 T 接到曲线的**内部控制点**上：渲染路径（按墙型成链，直线+曲线一起数度数）在该节点**断链**，而采样路径（只数曲线墙）**不断**——这是编辑器自身的行为，手绘也会得到同样的结构 | `buildPresentationWallGeometry` vs `computeWallSpans` | 墙身在节点处有极小折角，洞口/面/吸附仍按光滑曲线；步长越小越不可见 |

#### 弧 → 控制点：取多密

用编辑器自己的样条实测（`catmull_rom`，与 TS 逐点对账）：圆弧上均匀布点时，到理想圆的
**最大半径偏差 ≈ 2.3e-5 · r · step²**，且**在控制点处打断不改变偏差**（链端切线本来就是弦方向）。

| step | r = 1500 | r = 3000 | r = 6000 | r = 12000 | 90° 弧的墙数 |
|---|---|---|---|---|---|
| 4° | 0.6 mm | 1.1 mm | 2.3 mm | 4.6 mm | 23 |
| **6°（默认）** | **1.2 mm** | **2.5 mm** | **4.9 mm** | **9.9 mm** | **15** |
| 10° | 3.4 mm | 6.9 mm | 13.8 mm | 27.5 mm | 9 |

默认 6° = 0.08% 的半径误差（真实编辑器对账实测 0.082%）；圆周长上每 6° 一面墙，一个圆 60 面。
两端加密（graded）**不要用**：一旦在间距突变处被打断，偏差爆炸（15° 时 42.8 mm）。
小半径自动放大步长，保证控制边弦长 ≥ 40 mm（`arc()` 的 `min_chord`）。

#### `rooms_to_plan` 里的曲线边

环可以写成**边对象**的列表：`line(a, b)` / `arc(...)` / `curve([...])`，类型可省略（由分类决定：
≥ 2 个环压着的边 → interior）。两条路径的顺序很重要，写入器已固定为：

1. **先统一节点化**（`_node`）：同一条弧不论是在一个环里作为 360° 闭合弧、还是在邻环里作为
   两个 180° 开放弧给出，先合并成**同一条链**（`_absorb_sub_curves`：长子弧在短子弧的端点处
   被切开的、重合的那段被丢弃）——否则闭合采样与开放采样相差零点几毫米，铺排校验会出现
   上百条细缝；
2. 再用**节点化后的链**重建每个环的边界并校验铺排（面积、连通、洞）；
3. 门的「共享段」取两环**共同拥有的节点化链**，不是两条长折线的 GEOS 交集（后者会被切成每
   顶点一段）。

#### 实测记录（真实编辑器，vitest 探针）

四个综合文档（圆角建筑 + 直线房间；曲面隔墙 + 跨 4 边的门；圆厅闭合链 60 墙 + 两扇跨 6 边
的门；T 接曲线 + 十字 + 曲线栏杆 + 高差标注）：导入 ok / 0 warning；`buildWallSpans` 与读入器
`wall_span` 在 244 面墙上逐点一致（最大 |Δ| ≤ 4.6e-13 mm）；`catmullRom` 开放/闭合两种
模式逐点一致；曲线链分组一致；面面积一致（≤ 2.8e-13 m²）；所有洞口沿弧宽度精确、编辑器与
读入器的起止点逐位相同；墙身环与栏杆偏移渲染无拓扑异常。
