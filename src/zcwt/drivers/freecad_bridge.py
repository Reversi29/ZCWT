#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""FreeCAD 进程内桥接脚本（由 FreeCADDriver / FreeCADKernel 调用）。

用法：
    freecadcmd freecad_bridge.py <request.json>
    # 或者设置环境变量 ZCWT_BRIDGE_REQUEST=<request.json>

request.json：
    {"action": "extract", "input": "/abs/a.FCStd", "asset_id": "a"}
    {"action": "execute", "doc": {...配方 IR...}}

响应写到 request.json 同目录下的 response.json：
    {"ok": true, "ir": {...}}      /  {"ok": true, "result": {...}}
    {"ok": false, "error": "..."}

extract 把活文档转成 ObjInfo 列表后交给 zcwt.drivers.freecad_ir.build_ir 映射；
execute 直接用 Part 模块重建 B-rep，输出确定性的测量结果 JSON（体积、面积、包围盒、质心）。
"""

from __future__ import annotations

import json
import math
import os
import sys
import traceback
from pathlib import Path
from typing import Any

_CONTAINERS = {"PartDesign::Body", "App::Part", "App::DocumentObjectGroup"}
_LINK_PROPS = ("Profile", "Base", "BaseFeature", "Tip", "MirrorPlane", "ReferenceAxis")
_SKIP_PROPS = {
    "ExpressionEngine",
    "Geometry",
    "Constraints",
    "Shape",
    "Proxy",
    "Label",
    "Label2",
    "Placement",
    "Group",
    "Tip",
    "Profile",
    "Base",
    "BaseFeature",
    "ReferenceAxis",
    "MirrorPlane",
    "Support",
    "AttachmentSupport",
    "Originals",
    "AddSubShape",
    "BaseShape",
}
_UNIT_SCALE = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4}


def _repo_src() -> Path:
    return Path(__file__).resolve().parents[2] / "src"


if str(_repo_src()) not in sys.path:
    sys.path.insert(0, str(_repo_src()))


def _write_response(request_path: Path, payload: dict[str, Any]) -> None:
    out = request_path.with_name("response.json")
    out.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


# ---- extract：活文档 → ObjInfo ----


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if hasattr(value, "Value"):
            return float(value.Value)
        return float(value)
    except (TypeError, ValueError):
        return default


def _vector(v: Any) -> list[float]:
    return [round(float(v.x), 9), round(float(v.y), 9), round(float(v.z), 9)]


def _placement_of(obj: Any) -> dict[str, Any] | None:
    pl = getattr(obj, "Placement", None)
    if pl is None:
        return None
    q = pl.Rotation.Q
    return {
        "base": _vector(pl.Base),
        "rotation": [round(float(x), 9) for x in q],
    }


def _sketch_geometry(obj: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for g in getattr(obj, "Geometry", []):
        type_id = getattr(g, "TypeId", "")
        if type_id == "Part::GeomCircle":
            out.append(
                {
                    "kind": "circle",
                    "center": [round(float(g.Center.x), 9), round(float(g.Center.y), 9)],
                    "radius": round(float(g.Radius), 9),
                }
            )
        elif type_id == "Part::GeomLineSegment":
            out.append(
                {
                    "kind": "line",
                    "start": [round(float(g.StartPoint.x), 9), round(float(g.StartPoint.y), 9)],
                    "end": [round(float(g.EndPoint.x), 9), round(float(g.EndPoint.y), 9)],
                }
            )
        elif type_id == "Part::GeomArcOfCircle":
            circle = g.Circle
            out.append(
                {
                    "kind": "arc",
                    "center": [round(float(circle.Center.x), 9), round(float(circle.Center.y), 9)],
                    "radius": round(float(circle.Radius), 9),
                    "start_angle": round(math.degrees(float(g.FirstParameter)), 9),
                    "end_angle": round(math.degrees(float(g.LastParameter)), 9),
                }
            )
        else:
            out.append({"kind": "other", "freecad_type": type_id or "Part::GeomUnknown", "attrs": {}})
    return out


def _sketch_constraints(obj: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in getattr(obj, "Constraints", []):
        ctype = getattr(c, "Type", "")
        if not isinstance(ctype, str):
            ctype = str(ctype)
        out.append(
            {
                "type": ctype.lower(),
                "name": getattr(c, "Name", "") or "",
                "value": round(float(getattr(c, "Value", 0.0)), 9),
                "first": int(getattr(c, "First", -1)),
                "first_pos": int(getattr(c, "FirstPos", 0)),
                "second": int(getattr(c, "Second", -1)),
                "second_pos": int(getattr(c, "SecondPos", 0)),
                "third": int(getattr(c, "Third", -1)),
                "third_pos": int(getattr(c, "ThirdPos", 0)),
            }
        )
    return out


def _simple_props(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name in getattr(obj, "PropertiesList", []):
        if name in _SKIP_PROPS or name.startswith("_"):
            continue
        try:
            value = getattr(obj, name)
        except Exception:
            continue
        if isinstance(value, bool):
            out[name] = value
        elif isinstance(value, (int, float, str)):
            out[name] = value
        elif hasattr(value, "Value") and isinstance(getattr(value, "Value"), (int, float)):
            out[name] = round(float(value.Value), 9)
        elif hasattr(value, "x") and hasattr(value, "y") and hasattr(value, "z"):
            out[name] = _vector(value)
    return out


def _link_of(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) == 2 and not isinstance(value[0], str):
        target, subs = value
        name = getattr(target, "Name", None)
        if name:
            return {"name": name, "subs": [str(s) for s in (subs or [])]}
        return None
    name = getattr(value, "Name", None)
    if name:
        return {"name": name, "subs": []}
    return None


def _links(obj: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for prop in _LINK_PROPS:
        if not hasattr(obj, prop):
            continue
        try:
            value = getattr(obj, prop)
        except Exception:
            continue
        if isinstance(value, list):
            names = [getattr(v, "Name", None) for v in value]
            names = [n for n in names if n]
            if names:
                out[prop] = {"name": names[0], "subs": [], "names": names}
            continue
        link = _link_of(value)
        if link:
            out[prop] = link
    return out


def _doc_to_objects(doc: Any) -> list[dict[str, Any]]:
    objects: list[dict[str, Any]] = []
    for obj in doc.Objects:
        type_id = getattr(obj, "TypeId", "")
        info: dict[str, Any] = {
            "name": obj.Name,
            "type": type_id,
            "label": getattr(obj, "Label", obj.Name),
            "props": {},
            "links": {},
            "group": [],
            "geometry": [],
            "constraints": [],
            "placement": None,
        }
        try:
            if type_id == "Sketcher::SketchObject":
                info["geometry"] = _sketch_geometry(obj)
                info["constraints"] = _sketch_constraints(obj)
            if type_id in _CONTAINERS:
                info["group"] = [o.Name for o in getattr(obj, "Group", []) if hasattr(o, "Name")]
            info["props"] = _simple_props(obj)
            info["links"] = _links(obj)
            info["placement"] = _placement_of(obj)
        except Exception:
            info["error"] = traceback.format_exc(limit=2)
        objects.append(info)
    return objects


def _action_extract(request: dict[str, Any]) -> dict[str, Any]:
    import FreeCAD

    path = request["input"]
    doc = FreeCAD.openDocument(path)
    try:
        objects = _doc_to_objects(doc)
        label = getattr(doc, "Label", "") or Path(path).stem
    finally:
        FreeCAD.closeDocument(doc.Name)

    from zcwt.drivers.freecad_ir import build_ir

    ir = build_ir(
        objects,
        asset_id=request.get("asset_id") or Path(path).stem,
        asset_name=label,
    )
    return {"ok": True, "ir": ir}


# ---- execute：IR → B-rep → 确定性测量结果 ----


def _resolve(value: Any, params: dict[str, Any]) -> Any:
    if isinstance(value, str) and value.startswith("@"):
        name = value[1:]
        if name not in params:
            raise ValueError(f"未定义参数：{name}")
        return params[name]
    return value


def _input_shapes(shapes: dict[str, Any], node: dict[str, Any]) -> list[Any]:
    out = []
    for src in node.get("inputs", []) or []:
        if src in shapes and shapes[src] is not None:
            out.append(shapes[src])
    return out


def _single_input(shapes: dict[str, Any], node: dict[str, Any]) -> Any:
    ins = _input_shapes(shapes, node)
    if len(ins) != 1:
        raise ValueError(f"节点 {node['id']} 需要恰好一个输入")
    return ins[0]


def _faces(shapes: dict[str, Any], node: dict[str, Any]) -> list[Any]:
    import FreeCAD
    import Part

    edges: list[Any] = []
    for shape in _input_shapes(shapes, node):
        edges.extend(shape.Edges)
    if not edges:
        raise ValueError("缺少轮廓边")
    faces: list[Any] = []
    for group in Part.sortEdges(edges):
        wire = Part.Wire(group)
        if wire.isClosed():
            faces.append(Part.Face(wire))
    if not faces:
        raise ValueError("轮廓未闭合")
    return faces


def _edges_from_refs(shape: Any, refs: list[dict[str, Any]]) -> list[Any]:
    edges: list[Any] = []
    for ref in refs or []:
        hint = ref.get("hint") or {}
        name = hint.get("freecad")
        if not name:
            continue
        try:
            idx = int(str(name).replace("Edge", "")) - 1
            edges.append(shape.Edges[idx])
        except (ValueError, IndexError) as exc:
            raise ValueError(f"无法绑定边引用 {name!r}") from exc
    if not edges:
        raise ValueError("缺少可绑定的边引用")
    return edges


def _measure(shape: Any, scale: float) -> dict[str, Any]:
    bb = shape.BoundBox
    com = shape.CenterOfMass
    return {
        "shape": "solid" if shape.ShapeType == "Solid" else shape.ShapeType,
        "volume": round(shape.Volume / (scale**3), 6),
        "surface_area": round(shape.Area / (scale**2), 6),
        "bbox": [
            round(bb.XLength / scale, 6),
            round(bb.YLength / scale, 6),
            round(bb.ZLength / scale, 6),
        ],
        "center": [round(com.x / scale, 6), round(com.y / scale, 6), round(com.z / scale, 6)],
    }


def _action_execute(request: dict[str, Any]) -> dict[str, Any]:
    import FreeCAD
    import Part

    doc = request["doc"]
    scale = _UNIT_SCALE.get((doc.get("asset") or {}).get("units", "mm"), 1.0)
    params = {p["name"]: p["value"] for p in doc.get("parameters", [])}
    shapes: dict[str, Any] = {}

    for node in doc["nodes"]:
        op = node["op"]
        nid = node["id"]
        p = {k: _resolve(v, params) for k, v in (node.get("params") or {}).items()}
        try:
            if op == "sketch.circle":
                c = p.get("center", [0, 0])
                circle = Part.Circle(
                    FreeCAD.Vector(float(c[0]) * scale, float(c[1]) * scale, 0.0),
                    FreeCAD.Vector(0, 0, 1),
                    float(p["radius"]) * scale,
                )
                shapes[nid] = circle.toShape()
            elif op == "sketch.line":
                s, e = p["start"], p["end"]
                shapes[nid] = Part.LineSegment(
                    FreeCAD.Vector(float(s[0]) * scale, float(s[1]) * scale, 0.0),
                    FreeCAD.Vector(float(e[0]) * scale, float(e[1]) * scale, 0.0),
                ).toShape()
            elif op == "sketch.arc":
                c = p.get("center", [0, 0])
                circle = Part.Circle(
                    FreeCAD.Vector(float(c[0]) * scale, float(c[1]) * scale, 0.0),
                    FreeCAD.Vector(0, 0, 1),
                    float(p["radius"]) * scale,
                )
                arc = Part.ArcOfCircle(
                    circle,
                    math.radians(float(p["start_angle"])),
                    math.radians(float(p["end_angle"])),
                )
                shapes[nid] = arc.toShape()
            elif op == "sketch.constraint":
                continue  # 约束只影响草图求解，重放时忽略
            elif op == "transform":
                src = _single_input(shapes, node)
                base = p.get("translation", [0, 0, 0])
                rot = p.get("rotation", [0, 0, 0, 1])
                placement = FreeCAD.Placement(
                    FreeCAD.Vector(
                        float(base[0]) * scale,
                        float(base[1]) * scale,
                        float(base[2]) * scale,
                    ),
                    FreeCAD.Rotation(float(rot[0]), float(rot[1]), float(rot[2]), float(rot[3])),
                )
                shapes[nid] = src.transformGeometry(placement.toMatrix())
            elif op == "feature.extrude":
                faces = _faces(shapes, node)
                depth = float(p["depth"]) * scale
                sign = -1.0 if str(p.get("direction", "+Z")).startswith("-") else 1.0
                solids = []
                for face in faces:
                    solid = face.extrude(FreeCAD.Vector(0, 0, sign * depth))
                    if p.get("symmetric"):
                        solid = solid.translated(FreeCAD.Vector(0, 0, -sign * depth / 2.0))
                    solids.append(solid)
                shapes[nid] = solids[0] if len(solids) == 1 else solids[0].fuse(solids[1:])
            elif op == "feature.revolve":
                faces = _faces(shapes, node)
                angle = float(p.get("angle", 360.0))
                axis = p.get("axis", [0, 0, 1])
                axis_vec = FreeCAD.Vector(float(axis[0]), float(axis[1]), float(axis[2]))
                solids = [face.revolve(FreeCAD.Vector(0, 0, 0), axis_vec, angle) for face in faces]
                shapes[nid] = solids[0] if len(solids) == 1 else solids[0].fuse(solids[1:])
            elif op in ("bool.union", "bool.cut", "bool.intersect"):
                ins = _input_shapes(shapes, node)
                if len(ins) < 2:
                    raise ValueError(f"{op} 需要至少两个输入")
                a, b = ins[0], ins[1]
                if op == "bool.union":
                    shapes[nid] = a.fuse(b)
                elif op == "bool.cut":
                    shapes[nid] = a.cut(b)
                else:
                    shapes[nid] = a.common(b)
            elif op in ("feature.fillet", "feature.chamfer"):
                base = _single_input(shapes, node)
                edges = _edges_from_refs(base, node.get("refs", []))
                if op == "feature.fillet":
                    shapes[nid] = base.makeFillet(float(p["radius"]) * scale, edges)
                else:
                    shapes[nid] = base.makeChamfer(float(p.get("size", 0.0)) * scale, edges)
            else:
                continue  # 不支持的算子：跳过，重放引擎记为 degraded
        except Exception as exc:
            raise ValueError(f"节点 {nid}（{op}）执行失败：{exc}") from exc

    output = doc.get("output")
    out_ids = [output] if isinstance(output, str) else list(output or [])
    if not out_ids:
        raise ValueError("缺少 output")
    solids = []
    for oid in out_ids:
        if oid not in shapes:
            raise ValueError(f"输出节点 {oid} 没有可用结果（可能被跳过或类型不符）")
        solids.append(_measure(shapes[oid], scale))
    result: dict[str, Any] = (
        solids[0] if len(solids) == 1 else {"shape": "compound", "solids": solids}
    )
    return {"ok": True, "result": result}


# ---- 入口 ----


def main() -> int:
    raw = os.environ.get("ZCWT_BRIDGE_REQUEST") or (sys.argv[1] if len(sys.argv) > 1 else "")
    request_path = Path(raw)
    if not raw or not request_path.is_file():
        print("用法：freecadcmd freecad_bridge.py <request.json>", file=sys.stderr)
        return 2
    try:
        request = json.loads(request_path.read_text(encoding="utf-8"))
        action = request.get("action")
        if action == "extract":
            response = _action_extract(request)
        elif action == "execute":
            response = _action_execute(request)
        else:
            response = {"ok": False, "error": f"未知 action：{action!r}"}
    except Exception as exc:
        response = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    _write_response(request_path, response)
    return 0 if response.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
