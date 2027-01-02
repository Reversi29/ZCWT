# 配方 IR 规范

> 状态：v0.1 草案 · `irVersion: "0.1"` · 以 CC-BY-4.0 授权

## 1. 目标

配方 IR 是 ZCWT 的核心资产：一个**可读、可 diff、可重放、可扩展**的中间表示，用来描述"这个资产是怎么做出来的"。

设计约束：

1. **可读**：纯文本（JSON），人眼能看懂，Git 能逐行 diff。
2. **可重放**：给定 IR 与内核版本，能确定性地重建结果。
3. **可扩展**：不认识的东西原样保留，不允许丢弃或近似。
4. **稳定**：核心算子集小而稳，方言靠扩展区表达。

## 2. 文档结构

```json
{
  "irVersion": "0.1",
  "asset": { "id": "cyl-001", "name": "法兰毛坯", "units": "mm" },
  "parameters": [],
  "nodes": [],
  "output": "n2",
  "extensions": {}
}
```

| 字段 | 说明 |
| --- | --- |
| `irVersion` | 规范版本，语义化版本号；主版本不同则不保证兼容 |
| `asset.id` | 资产标识，同一资产跨提交保持不变 |
| `asset.units` | 默认单位，缺省 `mm`；长度类参数不得省略单位 |
| `parameters` | 具名参数，可被节点以 `@name` 引用 |
| `nodes` | 节点列表，构成一张有向无环图（DAG），**不是线性序列** |
| `output` | 输出节点 id（或输出节点数组） |
| `extensions` | 方言扩展区，键为命名空间，见第 5 节 |

## 3. 节点模型

```json
{
  "id": "n2",
  "op": "feature.extrude",
  "inputs": ["n1"],
  "params": { "depth": 20, "direction": "+Z" },
  "meta": { "source": "freecad", "label": "拉伸" }
}
```

- `id`：**持久 ID**，由创建方分配（建议 ULID），一旦分配不得修改；重命名、改参数都保留原 id。id 不得由内容哈希派生。
- `op`：算子名，见第 4 节；方言算子以 `vendor.` 开头。
- `inputs`：上游节点 id 列表。
- `params`：算子参数，字面量或 `@param` 引用。
- `meta.source`：来源软件；`meta.label`：人可读标签。

## 4. 核心算子集（v0.1）

核心集刻意保持小，目标是覆盖绝大多数参数化零件。

| 类别 | 算子 | 说明 |
| --- | --- | --- |
| 草图 | `sketch.circle` `sketch.rectangle` `sketch.line` `sketch.arc` | 2D 轮廓图元 |
| 草图 | `sketch.constraint` | 约束（尺寸、相切、平行等） |
| 特征 | `feature.extrude` `feature.revolve` | 拉伸、旋转 |
| 特征 | `feature.sweep` `feature.loft` | 扫掠、放样 |
| 特征 | `feature.fillet` `feature.chamfer` `feature.shell` | 圆角、倒角、抽壳 |
| 布尔 | `bool.union` `bool.cut` `bool.intersect` | 并、差、交 |
| 阵列 | `pattern.linear` `pattern.polar` `pattern.mirror` | 线性、环形、镜像 |
| 装配 | `transform` `assembly.instance` `assembly.mate` | 变换、实例、配合 |
| 参数 | `param.set` `param.expression` | 参数赋值与表达式 |

语义约定：

- 内置演示内核（`zcwt.kernel.cylinder`）与仓库服务网页预览目前认的草图 / 特征参数：`sketch.circle` 为 `center`、`radius`；
  `sketch.rectangle` 为 `center`、`width`、`height`（2D 草图的宽与高）；`feature.extrude` 为 `depth`、`direction`；
  `feature.revolve` 为 `angle`（度，缺省 360，演示内核只支持整周 360）与 `axis`（缺省 `"Z"`，只支持绕 Z 轴）；
  `feature.chamfer` 为 `size`（倒角尺寸，`inputs` 为单个圆柱或长方体），`feature.fillet` 为 `radius`（圆角半径，`inputs` 为单个圆柱或长方体）。参数可写 `@name` 引用 `parameters`（`center` 的每个元素也可以）。
- 旋转体（回转体）语义：草图位于含轴平面，`center[0]` 是到旋转轴（`x = 0` 的 Z 轴）的径向坐标，`center[1]` 是沿轴高度（演示内核只把草图绕轴整周旋转，沿轴位置不改变结果）。
  圆：圆心在轴上（`center[0] = 0`）→ 球体（`sphere`）；圆心离轴 `d > radius` → 圆环（`torus`，`major_radius = d`）；`d ≤ radius` 与轴相交，报错。
  矩形：内缘（`center[0] − width / 2`）贴轴 → 实心圆柱（`cylinder`）；内缘离轴 → 圆管（`tube`）；跨轴报错；矩形整体在轴左侧按镜像处理（旋转对称）。
- 布尔（演示内核只做可解析的同轴布尔，`bool.union` / `bool.cut` / `bool.intersect` 各需要恰好两个已求值的实体输入，`inputs: [a, b]`）：
  演示内核里拉伸 / 旋转得到的实体都同轴（轴线为 `x = y = 0` 的 Z 轴、中心在原点）。
  `bool.union`：同轴圆柱 + 圆柱 → 阶梯轴（`stepped_cylinder`，`steps` 自下而上，`b` 叠在 `a` 上面）；同轴长方体 + 长方体 → 阶梯块（`stepped_box`）。
  `bool.cut`：长方体 − 同轴圆柱 → 带圆孔的长方体（`box_with_hole`，`hole_radius`）；圆柱 − 同轴圆柱 → 圆管（`tube`）。
  差运算只支持通孔（工具圆柱高 ≥ 基体高）、孔完全在基体内部（孔半径小于长方体短边的一半 / 圆柱半径）；其余组合、盲孔报错。
  `bool.intersect`（求交，结果取较小者）：圆柱 ∩ 圆柱 → 圆柱（半径、高各取小）；长方体 ∩ 长方体 → 长方体（宽、高、厚各取小）；
  圆柱 ∩ 长方体 → 内切圆柱（半径 = min(圆柱半径, 长方体宽 / 2, 长方体高 / 2)，高 = min(圆柱高, 长方体厚)）。
  求交只支持圆柱 / 长方体两种基本体（阶梯轴、圆管、带孔平板、倒角体、圆角体等其他结果报错）；三个以上输入的布尔暂不支持。
- 倒角（演示内核，`feature.chamfer`，`inputs: [s]`，`params: {"size": c}`，`c > 0`）：倒角边由基本体类型决定——
  圆柱倒角上圆边 → 倒角圆柱（`chamfered_cylinder`，顶面缩为半径 `r − c` 的圆，其下是半径 `r → r − c`、高 `c` 的圆台）；
  长方体倒角四条竖边 → 倒角长方体（`chamfered_box`，横截面是切去四个直角的正八边形）。
  `c` 必须小于圆柱半径与圆柱高 / 长方体短边的一半；草图、倒角体、阶梯体等其他输入报错。
- 圆角（演示内核，`feature.fillet`，`inputs: [s]`，`params: {"radius": f}`，`f > 0`）：圆角边同样由基本体类型决定——
  圆柱圆角上圆边 → 圆角圆柱（`filleted_cylinder`，柱身到 `z = h − f`，其上是以 `(r − f, h − f)` 为圆心、半径 `f` 的 1/4 圆环面，顶面缩为半径 `r − f` 的圆）；
  长方体圆角四条竖边 → 圆角长方体（`filleted_box`，横截面是四角内缩为半径 `f` 圆弧的圆角矩形）。
  `f` 必须小于圆柱半径与圆柱高 / 长方体短边的一半；草图、圆角体、倒角体、阶梯体等其他输入报错。
  抽壳 `feature.shell`、阵列 `pattern.*` 仍不支持。
- 核心算子只保证 **B-rep 精确几何**语义；网格类资产走独立算子族，不混用。
- 每个算子必须带能力声明（capability），重放内核不支持时不得静默降级。

## 5. 方言扩展区

- 方言算子命名：`vendor.<vendor>.<name>`，例如 `vendor.solidworks.importedBody`。
- 适配器遇到映射不了的算子，**原样保留**为不透明节点，放入 `extensions.<vendor>`，并保留原始参数。
- 重放时：内核认识则执行；不认识则跳过并在结果中标记 `degraded`，不得报错中断。
- 目标是先做到**往返无损**（原样进、原样出），再逐步提高语义覆盖率。

## 6. 持久 ID 与重绑定

跨软件重放时，面/边/顶点会重新编号，因此节点引用几何元素时不得使用裸序号，必须带绑定提示：

```json
{
  "op": "feature.fillet",
  "inputs": ["n2"],
  "params": { "radius": 2 },
  "refs": [
    { "kind": "edge", "hint": { "geometricSignature": "circle-r10-z20", "index": 0 } }
  ]
}
```

重放器按 `hint` 在重建后的拓扑中重新绑定；绑定失败则该节点标记为 `unresolved`，提交被判为漂移。

## 7. 参数与表达式

- 参数引用语法：`@name`，可出现在 `params` 任意值位置。
- 表达式仅支持四则运算、括号与 `@name` 引用，例如 `"@H * 2 + 5"`。
- 单位随 `asset.units`，角度统一用度。

## 8. 差异语义

diff 以**节点**为单位，输出结构：

```json
{
  "from": "a1b2c3d",
  "to": "e4f5g6h",
  "changes": [
    { "kind": "param.changed", "node": "n1", "param": "radius", "before": 10, "after": 12 }
  ],
  "summary": { "added": 0, "removed": 0, "changed": 1 }
}
```

变更类型：`doc.changed`（文档级字段：irVersion / asset / parameters / output / extensions）、`node.added`、`node.removed`、`node.op.changed`、`inputs.changed`、`param.changed`、`ref.changed`、`vendor.opaque.changed`（方言节点整体比较，只报一条）。

合并：节点 id 相同且改动不冲突时自动合并；同一节点同一参数两侧都改则报冲突，冲突粒度是"节点 + 参数"。

## 9. 示例：圆柱

基线（半径 10、高 20）：

```json
{
  "irVersion": "0.1",
  "asset": { "id": "cyl-001", "name": "圆柱", "units": "mm" },
  "nodes": [
    { "id": "n1", "op": "sketch.circle", "inputs": [], "params": { "center": [0, 0], "radius": 10 }, "meta": { "label": "底圆" } },
    { "id": "n2", "op": "feature.extrude", "inputs": ["n1"], "params": { "depth": 20, "direction": "+Z" }, "meta": { "label": "拉伸" } }
  ],
  "output": "n2"
}
```

把半径改为 12 之后，语义 diff 只有一行：

```json
{ "kind": "param.changed", "node": "n1", "param": "radius", "before": 10, "after": 12 }
```

## 10. 版本策略

- `irVersion` 语义化：新增可选字段为 minor，删除/改义为 major。
- 适配器与 IR 解耦：`solidworks-adapter v3` 配 `IR v0.1`，软件升级只换适配器。
- 0.x 阶段不承诺兼容，1.0 起冻结核心算子集。

## 11. 开放问题

- 拓扑命名的通用方案（当前只给了绑定提示的雏形）。
- 网格类资产的算子族设计。
- 重放内核能力声明的标准格式。
