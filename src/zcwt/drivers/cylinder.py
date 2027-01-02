# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""圆柱演示驱动与演示内核。

原生源文件（演示用 JSON）：
    {"radius": 10, "height": 20}

提取为通用配方 IR：sketch.circle(radius) + feature.extrude(depth)，
重放内核把配方执行为确定性的圆柱结果 JSON。

演示内核还支持：
- 矩形拉伸（长方体）：sketch.rectangle(width, height) + feature.extrude(depth)，
  对应 box_ir() 构造的配方，结果为 {"shape": "box", width, height, depth, ...}；
- 旋转（回转体）：单个草图（circle 或 rectangle）+ feature.revolve(angle=360, axis="Z")，
  草图位于含轴的平面：x 为到旋转轴（x = 0 的 Z 轴）的径向坐标，y 为沿轴的高度，绕 Z 轴整周旋转。
  圆：圆心在轴上 → 球体（sphere）；圆心离轴 d 且 d > r → 圆环（torus）；d ≤ r → 报错（与轴相交）。
  矩形：内缘贴轴 → 实心圆柱（cylinder）；内缘离轴 → 圆管（tube）；跨轴 → 报错。
  对应 sphere_ir() / torus_ir() / tube_ir() 构造的配方。
- 多特征（布尔，M8.13）：bool.union 与 bool.cut 各需要恰好两个已求值的实体输入（inputs = [a, b]）。
  拉伸 / 旋转得到的实体都同轴（轴线为 Z 轴、中心在原点），演示内核只做下列可解析的布尔：
  - bool.union（b 叠在 a 上面）：同轴圆柱 + 圆柱 → 阶梯轴（stepped_cylinder，steps 自下而上）；
    同轴长方体 + 长方体 → 阶梯块（stepped_box）。
  - bool.cut（a 减去 b 打通的通孔）：长方体 − 同轴圆柱 → 带圆孔的长方体（box_with_hole）；
    圆柱 − 同轴圆柱 → 圆管（tube）。工具必须打通整个基体（工具高 ≥ 基体高）、孔在基体内部（孔半径小于
    长方体短边的一半 / 圆柱半径）。
  其余组合、通孔以外的切削（盲孔）报错。对应 shaft_ir() / stepped_box_ir() / plate_ir() 构造的配方。
- 求交（M8.16）：bool.intersect 同样需要恰好两个已求值的实体输入（inputs = [a, b]），对同轴基本体求交，结果取较小者：
  圆柱 ∩ 圆柱 → 圆柱（半径、高各取小）；长方体 ∩ 长方体 → 长方体（宽、高、厚各取小）；
  圆柱 ∩ 长方体 → 内切圆柱（半径 = min(圆柱半径, 长方体宽 / 2, 长方体高 / 2)，高 = min(圆柱高, 长方体厚)）。
  对应 intersect_ir() 构造的配方。
- 倒角（M8.16）：feature.chamfer 需要一个圆柱或长方体输入（inputs = [s]），params = {"size": c}，倒角边由基本体类型决定：
  圆柱 → 倒角圆柱（chamfered_cylinder，倒角上圆边：顶面缩为半径 r − c 的圆，其下是半径 r → r − c、高 c 的圆台）；
  长方体 → 倒角长方体（chamfered_box，倒角四条竖边：横截面为切去四个直角的正八边形）。
  要求 c > 0 且 c 小于圆柱半径、小于圆柱高（长方体：小于短边的一半）；其他输入报错。
  对应 chamfered_cylinder_ir() / chamfered_box_ir() 构造的配方。
- 圆角（M8.17）：feature.fillet 需要一个圆柱或长方体输入（inputs = [s]），params = {"radius": f}，圆角边由基本体类型决定：
  圆柱 → 圆角圆柱（filleted_cylinder，圆角上圆边：半径 r 的柱身到 z = h − f，其上是以 (r − f, h − f) 为圆心、
  半径 f 的 1/4 圆环面，顶面缩为半径 r − f 的圆）；
  长方体 → 圆角长方体（filleted_box，圆角四条竖边：横截面为四角内缩为半径 f 圆弧的圆角矩形）。
  要求 f > 0 且 f 小于圆柱半径、小于圆柱高（长方体：小于短边的一半）；其他输入报错。
  对应 filleted_cylinder_ir() / filleted_box_ir() 构造的配方。
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from zcwt.ir.canonical import canonical_json
from zcwt.ir.diff import diff_documents


class UnsupportedOpError(NotImplementedError):
    """内核不支持的算子。"""


class CylinderDriver:
    """把圆柱源文件提取为配方 IR，并对两份 IR 做语义 diff。"""

    id = "cylinder"
    mode = "recipe"

    def extract(self, path: str) -> dict[str, Any]:
        native = json.loads(Path(path).read_text(encoding="utf-8"))
        return cylinder_ir(float(native["radius"]), float(native["height"]))

    def diff(self, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
        return diff_documents(before, after)


def cylinder_ir(radius: float, height: float, asset_id: str = "cyl-001") -> dict[str, Any]:
    """构造一个圆柱的配方 IR。"""
    return {
        "irVersion": "0.1",
        "asset": {"id": asset_id, "name": "圆柱", "units": "mm"},
        "nodes": [
            {
                "id": "n1",
                "op": "sketch.circle",
                "inputs": [],
                "params": {"center": [0, 0], "radius": radius},
                "meta": {"label": "底圆"},
            },
            {
                "id": "n2",
                "op": "feature.extrude",
                "inputs": ["n1"],
                "params": {"depth": height, "direction": "+Z"},
                "meta": {"label": "拉伸"},
            },
        ],
        "output": "n2",
    }


def box_ir(width: float, height: float, depth: float, asset_id: str = "box-001") -> dict[str, Any]:
    """构造一个长方体的配方 IR：矩形草图（宽 width、高 height）+ 沿 +Z 拉伸 depth。"""
    return {
        "irVersion": "0.1",
        "asset": {"id": asset_id, "name": "长方体", "units": "mm"},
        "nodes": [
            {
                "id": "n1",
                "op": "sketch.rectangle",
                "inputs": [],
                "params": {"center": [0, 0], "width": width, "height": height},
                "meta": {"label": "底矩形"},
            },
            {
                "id": "n2",
                "op": "feature.extrude",
                "inputs": ["n1"],
                "params": {"depth": depth, "direction": "+Z"},
                "meta": {"label": "拉伸"},
            },
        ],
        "output": "n2",
    }


def _revolve_ir(sketch: dict[str, Any], name: str, asset_id: str) -> dict[str, Any]:
    return {
        "irVersion": "0.1",
        "asset": {"id": asset_id, "name": name, "units": "mm"},
        "nodes": [
            sketch,
            {
                "id": "n2",
                "op": "feature.revolve",
                "inputs": ["n1"],
                "params": {"angle": 360, "axis": "Z"},
                "meta": {"label": "旋转"},
            },
        ],
        "output": "n2",
    }


def sphere_ir(radius: float, asset_id: str = "sphere-001") -> dict[str, Any]:
    """构造球体的配方 IR：圆心在旋转轴上的圆（radius）+ 绕 Z 轴整周旋转。"""
    sketch = {
        "id": "n1",
        "op": "sketch.circle",
        "inputs": [],
        "params": {"center": [0, 0], "radius": radius},
        "meta": {"label": "圆"},
    }
    return _revolve_ir(sketch, "球体", asset_id)


def torus_ir(major_radius: float, minor_radius: float, asset_id: str = "torus-001") -> dict[str, Any]:
    """构造圆环的配方 IR：圆心离轴 major_radius、半径 minor_radius 的圆 + 绕 Z 轴整周旋转。"""
    sketch = {
        "id": "n1",
        "op": "sketch.circle",
        "inputs": [],
        "params": {"center": [major_radius, 0], "radius": minor_radius},
        "meta": {"label": "圆（偏心）"},
    }
    return _revolve_ir(sketch, "圆环", asset_id)


def tube_ir(outer_radius: float, inner_radius: float, height: float, asset_id: str = "tube-001") -> dict[str, Any]:
    """构造圆管 / 圆柱的配方 IR：径向宽度 (outer - inner)、高 height 的矩形 + 绕 Z 轴整周旋转。

    inner_radius = 0 时矩形内缘贴轴，结果为实心圆柱（radius = outer_radius）。
    """
    width = outer_radius - inner_radius
    center_x = (outer_radius + inner_radius) / 2
    sketch = {
        "id": "n1",
        "op": "sketch.rectangle",
        "inputs": [],
        "params": {"center": [center_x, 0], "width": width, "height": height},
        "meta": {"label": "剖面矩形"},
    }
    return _revolve_ir(sketch, "圆管", asset_id)


def _stack_ir(
    name: str, asset_id: str, sketch1: dict[str, Any], depth1: float, sketch2: dict[str, Any], depth2: float, op: str
) -> dict[str, Any]:
    """两段拉伸（各自由草图拉伸而成）再用布尔 op 合并的五节点配方：n1/n2 是下层，n3/n4 是上层或工具。"""
    return {
        "irVersion": "0.1",
        "asset": {"id": asset_id, "name": name, "units": "mm"},
        "nodes": [
            sketch1,
            {
                "id": "n2",
                "op": "feature.extrude",
                "inputs": [sketch1["id"]],
                "params": {"depth": depth1, "direction": "+Z"},
                "meta": {"label": "拉伸 1"},
            },
            sketch2,
            {
                "id": "n4",
                "op": "feature.extrude",
                "inputs": [sketch2["id"]],
                "params": {"depth": depth2, "direction": "+Z"},
                "meta": {"label": "拉伸 2"},
            },
            {
                "id": "n5",
                "op": op,
                "inputs": ["n2", "n4"],
                "params": {},
                "meta": {"label": "打孔" if op == "bool.cut" else "合并"},
            },
        ],
        "output": "n5",
    }


def shaft_ir(radius1: float, height1: float, radius2: float, height2: float, asset_id: str = "shaft-001") -> dict[str, Any]:
    """构造阶梯轴的配方 IR：同轴圆柱 r1×h1 在下、r2×h2 叠在上面，bool.union 合并（两段都是圆拉伸）。"""
    sketch1 = {
        "id": "n1",
        "op": "sketch.circle",
        "inputs": [],
        "params": {"center": [0, 0], "radius": radius1},
        "meta": {"label": "下段圆"},
    }
    sketch2 = {
        "id": "n3",
        "op": "sketch.circle",
        "inputs": [],
        "params": {"center": [0, 0], "radius": radius2},
        "meta": {"label": "上段圆"},
    }
    return _stack_ir("阶梯轴", asset_id, sketch1, height1, sketch2, height2, "bool.union")


def stepped_box_ir(
    width1: float,
    height1: float,
    depth1: float,
    width2: float,
    height2: float,
    depth2: float,
    asset_id: str = "block-001",
) -> dict[str, Any]:
    """构造阶梯块的配方 IR：同轴长方体 w1×h1×d1 在下、w2×h2×d2 叠在上面，bool.union 合并（两段都是矩形拉伸）。"""
    sketch1 = {
        "id": "n1",
        "op": "sketch.rectangle",
        "inputs": [],
        "params": {"center": [0, 0], "width": width1, "height": height1},
        "meta": {"label": "下段矩形"},
    }
    sketch2 = {
        "id": "n3",
        "op": "sketch.rectangle",
        "inputs": [],
        "params": {"center": [0, 0], "width": width2, "height": height2},
        "meta": {"label": "上段矩形"},
    }
    return _stack_ir("阶梯块", asset_id, sketch1, depth1, sketch2, depth2, "bool.union")


def plate_ir(width: float, height: float, depth: float, hole_radius: float, asset_id: str = "plate-001") -> dict[str, Any]:
    """构造带通孔平板的配方 IR：矩形拉伸成长方体，同轴圆柱打通孔（bool.cut，圆柱高 = 板厚）。"""
    sketch1 = {
        "id": "n1",
        "op": "sketch.rectangle",
        "inputs": [],
        "params": {"center": [0, 0], "width": width, "height": height},
        "meta": {"label": "板面矩形"},
    }
    sketch2 = {
        "id": "n3",
        "op": "sketch.circle",
        "inputs": [],
        "params": {"center": [0, 0], "radius": hole_radius},
        "meta": {"label": "孔圆"},
    }
    return _stack_ir("带孔平板", asset_id, sketch1, depth, sketch2, depth, "bool.cut")


def chamfered_cylinder_ir(radius: float, height: float, chamfer: float, asset_id: str = "chamfer-001") -> dict[str, Any]:
    """构造倒角圆柱的配方 IR：圆柱配方（cylinder_ir）再加一个 feature.chamfer（size = chamfer，倒角上圆边）。"""
    doc = cylinder_ir(radius, height, asset_id=asset_id)
    doc["asset"]["name"] = "倒角圆柱"
    doc["nodes"].append(
        {
            "id": "n3",
            "op": "feature.chamfer",
            "inputs": ["n2"],
            "params": {"size": chamfer},
            "meta": {"label": "倒角"},
        }
    )
    doc["output"] = "n3"
    return doc


def chamfered_box_ir(
    width: float, height: float, depth: float, chamfer: float, asset_id: str = "cbox-001"
) -> dict[str, Any]:
    """构造倒角长方体的配方 IR：长方体配方（box_ir）再加一个 feature.chamfer（size = chamfer，倒角四条竖边）。"""
    doc = box_ir(width, height, depth, asset_id=asset_id)
    doc["asset"]["name"] = "倒角长方体"
    doc["nodes"].append(
        {
            "id": "n3",
            "op": "feature.chamfer",
            "inputs": ["n2"],
            "params": {"size": chamfer},
            "meta": {"label": "倒角"},
        }
    )
    doc["output"] = "n3"
    return doc


def filleted_cylinder_ir(radius: float, height: float, fillet: float, asset_id: str = "fillet-001") -> dict[str, Any]:
    """构造圆角圆柱的配方 IR：圆柱配方（cylinder_ir）再加一个 feature.fillet（radius = fillet，圆角上圆边）。"""
    doc = cylinder_ir(radius, height, asset_id=asset_id)
    doc["asset"]["name"] = "圆角圆柱"
    doc["nodes"].append(
        {
            "id": "n3",
            "op": "feature.fillet",
            "inputs": ["n2"],
            "params": {"radius": fillet},
            "meta": {"label": "圆角"},
        }
    )
    doc["output"] = "n3"
    return doc


def filleted_box_ir(width: float, height: float, depth: float, fillet: float, asset_id: str = "fbox-001") -> dict[str, Any]:
    """构造圆角长方体的配方 IR：长方体配方（box_ir）再加一个 feature.fillet（radius = fillet，圆角四条竖边）。"""
    doc = box_ir(width, height, depth, asset_id=asset_id)
    doc["asset"]["name"] = "圆角长方体"
    doc["nodes"].append(
        {
            "id": "n3",
            "op": "feature.fillet",
            "inputs": ["n2"],
            "params": {"radius": fillet},
            "meta": {"label": "圆角"},
        }
    )
    doc["output"] = "n3"
    return doc


def intersect_ir(
    left: dict[str, Any], right: dict[str, Any], asset_id: str = "inter-001", name: str = "求交"
) -> dict[str, Any]:
    """把两份各有一个输出实体的配方接成一个 bool.intersect 配方。

    左配方的节点原样保留；右配方的节点 id 加前缀 "b-"；求交节点 id 为 "c1"（inputs = [左输出, "b-" + 右输出]）。
    两份配方的 parameters 合并（同名报错）。
    """
    nodes = [dict(node) for node in left["nodes"]]
    right_ids = {node["id"] for node in right["nodes"]}
    for node in right["nodes"]:
        inputs = [f"b-{src}" if src in right_ids else src for src in node.get("inputs", [])]
        nodes.append({**node, "id": f"b-{node['id']}", "inputs": inputs})
    nodes.append(
        {
            "id": "c1",
            "op": "bool.intersect",
            "inputs": [left["output"], f"b-{right['output']}"],
            "params": {},
            "meta": {"label": "求交"},
        }
    )
    doc: dict[str, Any] = {
        "irVersion": "0.1",
        "asset": {"id": asset_id, "name": name, "units": "mm"},
        "nodes": nodes,
        "output": "c1",
    }
    params: list[dict[str, Any]] = []
    seen: set[str] = set()
    for part in (left, right):
        for param in part.get("parameters", []) or []:
            if param["name"] in seen:
                raise ValueError(f"intersect_ir：参数名重复：{param['name']}")
            seen.add(param["name"])
            params.append(dict(param))
    if params:
        doc["parameters"] = params
    return doc


def _center_x(node_id: str, params: dict[str, Any], named: dict[str, Any]) -> float:
    """草图圆心的 x 坐标（到旋转轴的距离）；center 缺省 [0, 0]，元素可写 @name 引用具名参数。"""
    raw = params.get("center")
    if raw is None:
        return 0.0
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise ValueError(f"节点 {node_id} 的 center 不合法：{raw!r}")
    values = []
    for value in raw:
        if isinstance(value, str) and value.startswith("@"):
            name = value[1:]
            if name not in named:
                raise ValueError(f"未定义参数：{name}")
            value = named[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"节点 {node_id} 的 center 不合法：{raw!r}")
        values.append(float(value))
    return values[0]


def _revolve(node_id: str, base: dict[str, Any]) -> dict[str, Any]:
    """把草图绕 Z 轴整周旋转成回转体（球 / 圆环 / 圆柱 / 圆管）。"""
    cx = float(base.get("cx", 0.0))
    if base["shape"] == "circle":
        radius = base["radius"]
        distance = abs(cx)
        if distance <= 1e-9:
            return {"shape": "sphere", "radius": radius}
        if distance <= radius:
            raise ValueError(
                f"节点 {node_id} 的圆与旋转轴相交（圆心到轴距离 {distance:g} ≤ 半径 {radius:g}）"
            )
        return {"shape": "torus", "major_radius": distance, "minor_radius": radius}
    width, height = base["width"], base["height"]
    inner, outer = cx - width / 2, cx + width / 2
    if outer <= 0:  # 矩形在轴左侧：镜像到右侧（旋转对称）
        inner, outer = -outer, -inner
    if inner < -1e-9:
        raise ValueError(f"节点 {node_id} 的矩形与旋转轴相交（内缘到轴距离 {inner:g}）")
    if inner <= 1e-9:  # 内缘贴轴 → 实心圆柱
        return {"shape": "cylinder", "radius": outer, "height": height}
    return {"shape": "tube", "outer_radius": outer, "inner_radius": inner, "height": height}


def _union(node_id: str, a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """并运算：b 叠在 a 上面。演示内核只支持同轴圆柱叠放（阶梯轴）或同轴长方体叠放（阶梯块）。"""
    if a["shape"] == "cylinder" and b["shape"] == "cylinder":
        return {
            "shape": "stepped_cylinder",
            "steps": [
                {"radius": a["radius"], "height": a["height"]},
                {"radius": b["radius"], "height": b["height"]},
            ],
        }
    if a["shape"] == "box" and b["shape"] == "box":
        return {
            "shape": "stepped_box",
            "steps": [
                {"width": a["width"], "height": a["height"], "depth": a["depth"]},
                {"width": b["width"], "height": b["height"], "depth": b["depth"]},
            ],
        }
    raise ValueError(
        f"节点 {node_id} 的 bool.union 暂不支持 {a['shape']} 与 {b['shape']} 的并运算"
        "（演示内核只支持圆柱 + 圆柱或长方体 + 长方体同轴叠放）"
    )


def _cut(node_id: str, a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """差运算（通孔）：长方体 − 同轴圆柱 → 带圆孔的长方体；圆柱 − 同轴圆柱 → 圆管。

    工具必须打通整个基体（工具高 ≥ 基体高），孔必须完全在基体内部。
    """
    if a["shape"] == "box" and b["shape"] == "cylinder":
        width, height, depth = a["width"], a["height"], a["depth"]
        radius, tool_height = b["radius"], b["height"]
        if tool_height < depth - 1e-9:
            raise ValueError(f"节点 {node_id} 的 bool.cut 只支持通孔（切削圆柱高 {tool_height:g} 小于长方体高 {depth:g}）")
        if radius >= min(width, height) / 2 - 1e-9:
            raise ValueError(
                f"节点 {node_id} 的 bool.cut 孔半径 {radius:g} 必须小于长方体短边的一半 {min(width, height) / 2:g}"
            )
        return {"shape": "box_with_hole", "width": width, "height": height, "depth": depth, "hole_radius": radius}
    if a["shape"] == "cylinder" and b["shape"] == "cylinder":
        outer, height = a["radius"], a["height"]
        radius, tool_height = b["radius"], b["height"]
        if tool_height < height - 1e-9:
            raise ValueError(f"节点 {node_id} 的 bool.cut 只支持通孔（切削圆柱高 {tool_height:g} 小于圆柱高 {height:g}）")
        if radius >= outer - 1e-9:
            raise ValueError(f"节点 {node_id} 的 bool.cut 孔半径 {radius:g} 必须小于圆柱半径 {outer:g}")
        return {"shape": "tube", "outer_radius": outer, "inner_radius": radius, "height": height}
    raise ValueError(
        f"节点 {node_id} 的 bool.cut 暂不支持 {a['shape']} 被 {b['shape']} 切削（演示内核只支持长方体 / 圆柱被同轴圆柱打通孔）"
    )


def _chamfer(node_id: str, base: dict[str, Any], size: float) -> dict[str, Any]:
    """倒角：圆柱倒角上圆边 → 倒角圆柱；长方体倒角四条竖边 → 倒角长方体。尺寸过大报错。"""
    if base["shape"] == "cylinder":
        radius, height = base["radius"], base["height"]
        if size >= radius - 1e-9:
            raise ValueError(f"节点 {node_id} 的 feature.chamfer 倒角尺寸 {size:g} 必须小于圆柱半径 {radius:g}")
        if size >= height - 1e-9:
            raise ValueError(f"节点 {node_id} 的 feature.chamfer 倒角尺寸 {size:g} 必须小于圆柱高 {height:g}")
        return {"shape": "chamfered_cylinder", "radius": radius, "height": height, "chamfer": size}
    if base["shape"] == "box":
        width, height, depth = base["width"], base["height"], base["depth"]
        if size >= min(width, height) / 2 - 1e-9:
            raise ValueError(
                f"节点 {node_id} 的 feature.chamfer 倒角尺寸 {size:g} 必须小于长方体短边的一半 {min(width, height) / 2:g}"
            )
        return {
            "shape": "chamfered_box",
            "width": width,
            "height": height,
            "depth": depth,
            "chamfer": size,
        }
    raise ValueError(
        f"节点 {node_id} 的 feature.chamfer 需要一个圆柱或长方体输入（收到 {base['shape']}；演示内核只对这两种基本体倒角）"
    )


def _fillet(node_id: str, base: dict[str, Any], radius: float) -> dict[str, Any]:
    """圆角：圆柱圆角上圆边 → 圆角圆柱；长方体圆角四条竖边 → 圆角长方体。半径过大报错。"""
    if base["shape"] == "cylinder":
        r, h = base["radius"], base["height"]
        if radius >= r - 1e-9:
            raise ValueError(f"节点 {node_id} 的 feature.fillet 圆角半径 {radius:g} 必须小于圆柱半径 {r:g}")
        if radius >= h - 1e-9:
            raise ValueError(f"节点 {node_id} 的 feature.fillet 圆角半径 {radius:g} 必须小于圆柱高 {h:g}")
        return {"shape": "filleted_cylinder", "radius": r, "height": h, "fillet": radius}
    if base["shape"] == "box":
        w, h, d = base["width"], base["height"], base["depth"]
        if radius >= min(w, h) / 2 - 1e-9:
            raise ValueError(
                f"节点 {node_id} 的 feature.fillet 圆角半径 {radius:g} 必须小于长方体短边的一半 {min(w, h) / 2:g}"
            )
        return {"shape": "filleted_box", "width": w, "height": h, "depth": d, "fillet": radius}
    raise ValueError(
        f"节点 {node_id} 的 feature.fillet 需要一个圆柱或长方体输入（收到 {base['shape']}；演示内核只对这两种基本体圆角）"
    )


def _intersect(node_id: str, a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """交运算：同轴基本体求交，结果取较小者（圆柱 ∩ 长方体 → 内切圆柱）。"""
    if a["shape"] == "cylinder" and b["shape"] == "cylinder":
        return {
            "shape": "cylinder",
            "radius": min(a["radius"], b["radius"]),
            "height": min(a["height"], b["height"]),
        }
    if a["shape"] == "box" and b["shape"] == "box":
        return {
            "shape": "box",
            "width": min(a["width"], b["width"]),
            "height": min(a["height"], b["height"]),
            "depth": min(a["depth"], b["depth"]),
        }
    if a["shape"] == "cylinder" and b["shape"] == "box":
        cylinder, box = a, b
    elif a["shape"] == "box" and b["shape"] == "cylinder":
        cylinder, box = b, a
    else:
        raise ValueError(
            f"节点 {node_id} 的 bool.intersect 暂不支持 {a['shape']} 与 {b['shape']} 的交运算"
            "（演示内核只支持圆柱 / 长方体两种基本体的同轴求交）"
        )
    return {
        "shape": "cylinder",
        "radius": min(cylinder["radius"], box["width"] / 2, box["height"] / 2),
        "height": min(cylinder["height"], box["depth"]),
    }


class CylinderKernel:
    """纯 Python 演示内核：草图（圆 / 矩形）+ feature.extrude / feature.revolve、feature.chamfer / feature.fillet，
    以及 bool.union / bool.cut / bool.intersect。"""

    name = "zcwt.kernel.cylinder"
    _OPS = frozenset(
        {
            "sketch.circle",
            "sketch.rectangle",
            "feature.extrude",
            "feature.revolve",
            "feature.chamfer",
            "feature.fillet",
            "bool.union",
            "bool.cut",
            "bool.intersect",
        }
    )

    def supports(self, op: str) -> bool:
        return op in self._OPS

    def execute(self, doc: dict[str, Any]) -> bytes:
        params = {p["name"]: p["value"] for p in doc.get("parameters", [])}
        shapes: dict[str, dict[str, Any]] = {}

        for node in doc["nodes"]:
            op = node["op"]
            if not self.supports(op):
                continue
            p = node.get("params", {})
            if op == "sketch.circle":
                radius = self._resolve(p.get("radius"), params)
                if not isinstance(radius, (int, float)) or radius <= 0:
                    raise ValueError(f"节点 {node['id']} 的 radius 不合法：{radius!r}")
                shapes[node["id"]] = {
                    "shape": "circle",
                    "radius": float(radius),
                    "cx": _center_x(node["id"], p, params),
                }
            elif op == "sketch.rectangle":
                width = self._resolve(p.get("width"), params)
                height = self._resolve(p.get("height"), params)
                for label, value in (("width", width), ("height", height)):
                    if not isinstance(value, (int, float)) or value <= 0:
                        raise ValueError(f"节点 {node['id']} 的 {label} 不合法：{value!r}")
                shapes[node["id"]] = {
                    "shape": "rectangle",
                    "width": float(width),
                    "height": float(height),
                    "cx": _center_x(node["id"], p, params),
                }
            elif op == "feature.extrude":
                src = node.get("inputs", [])
                base = shapes.get(src[0], {}) if len(src) == 1 else {}
                if base.get("shape") not in ("circle", "rectangle"):
                    raise ValueError(f"节点 {node['id']} 需要恰好一个圆形或矩形输入")
                depth = self._resolve(p.get("depth"), params)
                if not isinstance(depth, (int, float)) or depth <= 0:
                    raise ValueError(f"节点 {node['id']} 的 depth 不合法：{depth!r}")
                if base["shape"] == "circle":
                    shapes[node["id"]] = {"shape": "cylinder", "radius": base["radius"], "height": float(depth)}
                else:
                    shapes[node["id"]] = {
                        "shape": "box",
                        "width": base["width"],
                        "height": base["height"],
                        "depth": float(depth),
                    }
            elif op == "feature.revolve":
                src = node.get("inputs", [])
                base = shapes.get(src[0], {}) if len(src) == 1 else {}
                if base.get("shape") not in ("circle", "rectangle"):
                    raise ValueError(f"节点 {node['id']} 需要恰好一个圆形或矩形输入")
                axis = p.get("axis", "Z")
                if not isinstance(axis, str) or axis.upper() != "Z":
                    raise ValueError(
                        f"节点 {node['id']} 的 axis 不合法：{axis!r}（演示内核只支持绕 Z 轴旋转）"
                    )
                angle = self._resolve(p.get("angle", 360), params)
                if isinstance(angle, bool) or not isinstance(angle, (int, float)) or angle != 360:
                    raise ValueError(
                        f"节点 {node['id']} 的 angle 不合法：{angle!r}（演示内核只支持整周 360°）"
                    )
                shapes[node["id"]] = _revolve(node["id"], base)
            elif op == "feature.chamfer":
                src = node.get("inputs", [])
                base = shapes.get(src[0], {}) if len(src) == 1 else {}
                if base.get("shape") not in ("cylinder", "box"):
                    raise ValueError(f"节点 {node['id']} 的 feature.chamfer 需要一个圆柱或长方体输入")
                size = self._resolve(p.get("size"), params)
                if isinstance(size, bool) or not isinstance(size, (int, float)) or size <= 0:
                    raise ValueError(f"节点 {node['id']} 的 size 不合法：{size!r}")
                shapes[node["id"]] = _chamfer(node["id"], base, float(size))
            elif op == "feature.fillet":
                src = node.get("inputs", [])
                base = shapes.get(src[0], {}) if len(src) == 1 else {}
                if base.get("shape") not in ("cylinder", "box"):
                    raise ValueError(f"节点 {node['id']} 的 feature.fillet 需要一个圆柱或长方体输入")
                radius = self._resolve(p.get("radius"), params)
                if isinstance(radius, bool) or not isinstance(radius, (int, float)) or radius <= 0:
                    raise ValueError(f"节点 {node['id']} 的 radius 不合法：{radius!r}")
                shapes[node["id"]] = _fillet(node["id"], base, float(radius))
            else:  # bool.union / bool.cut / bool.intersect
                src = node.get("inputs", [])
                if not isinstance(src, list) or len(src) != 2 or src[0] not in shapes or src[1] not in shapes:
                    raise ValueError(f"节点 {node['id']} 的 {op} 需要恰好两个已求值的输入")
                a, b = shapes[src[0]], shapes[src[1]]
                if a["shape"] in ("circle", "rectangle") or b["shape"] in ("circle", "rectangle"):
                    raise ValueError(f"节点 {node['id']} 的 {op} 输入必须是实体（草图要先拉伸或旋转）")
                if op == "bool.union":
                    shapes[node["id"]] = _union(node["id"], a, b)
                elif op == "bool.cut":
                    shapes[node["id"]] = _cut(node["id"], a, b)
                else:
                    shapes[node["id"]] = _intersect(node["id"], a, b)

        output = doc.get("output")
        out_ids = [output] if isinstance(output, str) else list(output or [])
        if not out_ids:
            raise ValueError("缺少 output")
        solids = []
        for oid in out_ids:
            if oid not in shapes:
                raise ValueError(f"输出节点 {oid} 没有可用结果（可能被跳过或类型不符）")
            solids.append(_solid(shapes[oid]))

        result: dict[str, Any] = solids[0] if len(solids) == 1 else {"shape": "compound", "solids": solids}
        return canonical_json(result)

    @staticmethod
    def _resolve(value: Any, params: dict[str, Any]) -> Any:
        if isinstance(value, str) and value.startswith("@"):
            name = value[1:]
            if name not in params:
                raise ValueError(f"未定义参数：{name}")
            return params[name]
        return value


def _solid(spec: dict[str, Any]) -> dict[str, Any]:
    if spec["shape"] == "circle":
        r = spec["radius"]
        return {"shape": "circle", "radius": round(r, 6), "area": round(math.pi * r * r, 6)}
    if spec["shape"] == "rectangle":
        w, h = spec["width"], spec["height"]
        return {"shape": "rectangle", "width": round(w, 6), "height": round(h, 6), "area": round(w * h, 6)}
    if spec["shape"] == "box":
        w, h, d = spec["width"], spec["height"], spec["depth"]
        return {
            "shape": "box",
            "width": round(w, 6),
            "height": round(h, 6),
            "depth": round(d, 6),
            "volume": round(w * h * d, 6),
            "surface_area": round(2 * (w * h + w * d + h * d), 6),
            "bbox": [round(w, 6), round(h, 6), round(d, 6)],
        }
    if spec["shape"] == "sphere":
        r = spec["radius"]
        return {
            "shape": "sphere",
            "radius": round(r, 6),
            "volume": round(4 / 3 * math.pi * r**3, 6),
            "surface_area": round(4 * math.pi * r * r, 6),
            "bbox": [round(2 * r, 6), round(2 * r, 6), round(2 * r, 6)],
        }
    if spec["shape"] == "torus":
        major, minor = spec["major_radius"], spec["minor_radius"]
        return {
            "shape": "torus",
            "major_radius": round(major, 6),
            "minor_radius": round(minor, 6),
            "volume": round(2 * math.pi**2 * major * minor * minor, 6),
            "surface_area": round(4 * math.pi**2 * major * minor, 6),
            "bbox": [round(2 * (major + minor), 6), round(2 * (major + minor), 6), round(2 * minor, 6)],
        }
    if spec["shape"] == "tube":
        outer, inner, height = spec["outer_radius"], spec["inner_radius"], spec["height"]
        return {
            "shape": "tube",
            "outer_radius": round(outer, 6),
            "inner_radius": round(inner, 6),
            "height": round(height, 6),
            "volume": round(math.pi * (outer * outer - inner * inner) * height, 6),
            "surface_area": round(
                2 * math.pi * (outer + inner) * height + 2 * math.pi * (outer * outer - inner * inner), 6
            ),
            "bbox": [round(2 * outer, 6), round(2 * outer, 6), round(height, 6)],
        }
    if spec["shape"] == "cylinder":
        r, h = spec["radius"], spec["height"]
        return {
            "shape": "cylinder",
            "radius": round(r, 6),
            "height": round(h, 6),
            "volume": round(math.pi * r * r * h, 6),
            "surface_area": round(2 * math.pi * r * (r + h), 6),
            "bbox": [round(2 * r, 6), round(2 * r, 6), round(h, 6)],
        }
    if spec["shape"] == "stepped_cylinder":
        # 同轴圆柱叠放：侧面积之和 + 底圆 + 顶圆 + 各级台阶的环形肩面
        steps = spec["steps"]
        radii = [s["radius"] for s in steps]
        volume = math.pi * sum(s["radius"] ** 2 * s["height"] for s in steps)
        area = 2 * math.pi * sum(s["radius"] * s["height"] for s in steps) + math.pi * radii[0] ** 2 + math.pi * radii[-1] ** 2
        area += math.pi * sum(abs(radii[i] ** 2 - radii[i + 1] ** 2) for i in range(len(steps) - 1))
        top = 2 * max(radii)
        return {
            "shape": "stepped_cylinder",
            "steps": [{"radius": round(s["radius"], 6), "height": round(s["height"], 6)} for s in steps],
            "volume": round(volume, 6),
            "surface_area": round(area, 6),
            "bbox": [round(top, 6), round(top, 6), round(sum(s["height"] for s in steps), 6)],
        }
    if spec["shape"] == "stepped_box":
        # 同轴长方体叠放：侧面积之和 + 底面 + 顶面 + 各级台阶的环形（矩形环）肩面
        steps = spec["steps"]
        volume = sum(s["width"] * s["height"] * s["depth"] for s in steps)
        lateral = 2 * sum((s["width"] + s["height"]) * s["depth"] for s in steps)
        faces = steps[0]["width"] * steps[0]["height"] + steps[-1]["width"] * steps[-1]["height"]
        faces += sum(
            abs(steps[i]["width"] * steps[i]["height"] - steps[i + 1]["width"] * steps[i + 1]["height"])
            for i in range(len(steps) - 1)
        )
        return {
            "shape": "stepped_box",
            "steps": [
                {"width": round(s["width"], 6), "height": round(s["height"], 6), "depth": round(s["depth"], 6)}
                for s in steps
            ],
            "volume": round(volume, 6),
            "surface_area": round(lateral + faces, 6),
            "bbox": [
                round(max(s["width"] for s in steps), 6),
                round(max(s["height"] for s in steps), 6),
                round(sum(s["depth"] for s in steps), 6),
            ],
        }
    if spec["shape"] == "box_with_hole":
        # 长方体打通孔：体积 = 长方体 − 孔；表面积 = 长方体外表面积 − 两个孔口 + 孔壁
        w, h, d, r = spec["width"], spec["height"], spec["depth"], spec["hole_radius"]
        return {
            "shape": "box_with_hole",
            "width": round(w, 6),
            "height": round(h, 6),
            "depth": round(d, 6),
            "hole_radius": round(r, 6),
            "volume": round(w * h * d - math.pi * r * r * d, 6),
            "surface_area": round(2 * (w * h + w * d + h * d) - 2 * math.pi * r * r + 2 * math.pi * r * d, 6),
            "bbox": [round(w, 6), round(h, 6), round(d, 6)],
        }
    if spec["shape"] == "chamfered_cylinder":
        # 倒角上圆边：圆柱 − 高 c、半径 r → r − c 的圆台；侧面积 = 直柱段 2πr(h − c) + 圆台 π(r + (r − c))·c√2
        r, h, c = spec["radius"], spec["height"], spec["chamfer"]
        frustum = math.pi * c / 3 * (r * r + r * (r - c) + (r - c) * (r - c))
        return {
            "shape": "chamfered_cylinder",
            "radius": round(r, 6),
            "height": round(h, 6),
            "chamfer": round(c, 6),
            "volume": round(math.pi * r * r * h - frustum, 6),
            "surface_area": round(
                2 * math.pi * r * (h - c) + math.pi * (r - c) * (r - c) + math.pi * r * r + math.pi * (2 * r - c) * c * math.sqrt(2),
                6,
            ),
            "bbox": [round(2 * r, 6), round(2 * r, 6), round(h, 6)],
        }
    if spec["shape"] == "chamfered_box":
        # 倒角四条竖边：横截面是切去四个直角的正八边形；周长 = 2(w + h) − 8c + 4√2 c
        w, h, d, c = spec["width"], spec["height"], spec["depth"], spec["chamfer"]
        area = w * h - 2 * c * c
        perimeter = 2 * (w + h) - 8 * c + 4 * math.sqrt(2) * c
        return {
            "shape": "chamfered_box",
            "width": round(w, 6),
            "height": round(h, 6),
            "depth": round(d, 6),
            "chamfer": round(c, 6),
            "volume": round(area * d, 6),
            "surface_area": round(2 * area + perimeter * d, 6),
            "bbox": [round(w, 6), round(h, 6), round(d, 6)],
        }
    if spec["shape"] == "filleted_cylinder":
        # 圆角上圆边：被去除的是 [r − f, r] × [h − f, h] 正方形减去以 (r − f, h − f) 为圆心的 1/4 圆盘；
        # 体积 = πr²h − 2π(r f²(1 − π/4) + f³(π/4 − 5/6))（2π∫∫x dA）；
        # 表面积 = 直柱段 2πr(h − f) + 底圆 πr² + 顶圆 π(r − f)² + 圆角面 2π∫x ds = π² f(r − f) + 2π f²
        r, h, f = spec["radius"], spec["height"], spec["fillet"]
        removed = 2 * math.pi * (r * f * f * (1 - math.pi / 4) + f**3 * (math.pi / 4 - 5 / 6))
        fillet_face = math.pi * math.pi * f * (r - f) + 2 * math.pi * f * f
        return {
            "shape": "filleted_cylinder",
            "radius": round(r, 6),
            "height": round(h, 6),
            "fillet": round(f, 6),
            "volume": round(math.pi * r * r * h - removed, 6),
            "surface_area": round(
                2 * math.pi * r * (h - f) + math.pi * r * r + math.pi * (r - f) ** 2 + fillet_face, 6
            ),
            "bbox": [round(2 * r, 6), round(2 * r, 6), round(h, 6)],
        }
    if spec["shape"] == "filleted_box":
        # 圆角四条竖边：横截面是四角为半径 f 圆弧的圆角矩形；面积 = wh − (4 − π)f²，周长 = 2(w + h) − 8f + 2πf
        w, h, d, f = spec["width"], spec["height"], spec["depth"], spec["fillet"]
        area = w * h - (4 - math.pi) * f * f
        perimeter = 2 * (w + h) - 8 * f + 2 * math.pi * f
        return {
            "shape": "filleted_box",
            "width": round(w, 6),
            "height": round(h, 6),
            "depth": round(d, 6),
            "fillet": round(f, 6),
            "volume": round(area * d, 6),
            "surface_area": round(2 * area + perimeter * d, 6),
            "bbox": [round(w, 6), round(h, 6), round(d, 6)],
        }
    raise ValueError(f"未知的几何结果类型：{spec.get('shape')!r}")
