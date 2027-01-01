# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""FreeCAD 文档 → 通用配方 IR 的映射。

两种来源共用这里的映射逻辑：
- freecad_bridge.py 在 FreeCAD 进程内把活文档转成 ObjInfo 列表；
- read_fcstd_objects() 在没有 FreeCAD 时直接解析 .FCStd（zip 内的 Document.xml），作为降级读取。

ObjInfo 是可 JSON 序列化的中间结构：
    {
      "name": "Pad", "type": "PartDesign::Pad", "label": "Pad",
      "props": {"Length": 20.0, ...},
      "links": {"Profile": {"name": "Sketch", "subs": []}, ...},
      "group": ["Sketch", "Pad"],
      "geometry": [{"kind": "circle", "center": [0, 0], "radius": 10}, ...],
      "constraints": [{"type": "radius", "value": 10.0, ...}],
      "placement": {"base": [0, 0, 0], "rotation": [0, 0, 0, 1]}
    }

映射规则（v0.1）：
    Sketcher::SketchObject   → sketch.circle / sketch.line / sketch.arc / sketch.constraint
                               （其他几何体原样保留为 vendor.freecad.<GeomType>）
    PartDesign::Pad          → feature.extrude
    PartDesign::Pocket       → bool.cut(基体, feature.extrude 工具)
    PartDesign::Revolution   → feature.revolve
    PartDesign::Fillet       → feature.fillet（带 refs 绑定提示）
    PartDesign::Chamfer      → feature.chamfer（带 refs 绑定提示）
    PartDesign::LinearPattern / PolarPattern / Mirrored → pattern.linear / polar / mirror
    其他对象                 → vendor.freecad.<TypeId> 不透明节点，参数原样保留
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any

from zcwt.sdk.driver import DriverError

SOURCE = "freecad"

_CONTAINERS = {"PartDesign::Body", "App::Part", "App::DocumentObjectGroup"}
_HELPERS = _CONTAINERS | {
    "App::Origin",
    "App::Plane",
    "App::Line",
    "App::Point",
    "PartDesign::CoordinateSystem",
    "PartDesign::Plane",
    "PartDesign::Line",
    "PartDesign::Point",
}

_CONSTRAINT_TYPES = {
    1: "coincident",
    2: "horizontal",
    3: "vertical",
    4: "parallel",
    5: "tangent",
    6: "distance",
    7: "distance_x",
    8: "distance_y",
    9: "angle",
    10: "perpendicular",
    11: "radius",
    12: "equal",
    13: "point_on_object",
    14: "symmetric",
    15: "internal_alignment",
    16: "snells_law",
    17: "block",
    18: "diameter",
}
_DIMENSIONAL = {"distance", "distance_x", "distance_y", "angle", "radius", "diameter"}


# ---- 通用小工具 ----


def _sanitize(name: str) -> str:
    out = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in name)
    while "__" in out:
        out = out.replace("__", "_")
    out = out.strip("_")
    return out or "unknown"


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _identity_placement(placement: dict[str, Any] | None) -> bool:
    if not placement:
        return True
    base = placement.get("base") or [0, 0, 0]
    rot = placement.get("rotation") or [0, 0, 0, 1]
    identity_rot = [0, 0, 0, 1]
    return all(abs(_num(v)) < 1e-12 for v in base) and all(
        abs(_num(a) - b) < 1e-12 for a, b in zip(rot, identity_rot)
    )


# ---- .FCStd 读取（无 FreeCAD 时的降级路径） ----


def read_fcstd_objects(path: str | Path) -> tuple[list[dict[str, Any]], str]:
    """从 .FCStd（zip）的 Document.xml 读取对象列表与文档标签。"""
    p = Path(path)
    if not p.is_file():
        raise DriverError(f"文件不存在：{p}")
    try:
        with zipfile.ZipFile(p) as zf:
            xml = zf.read("Document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise DriverError(f"{p.name} 不是有效的 FCStd 文档：{exc}") from exc
    try:
        root = ET.fromstring(xml)
    except ET.ParseError as exc:
        raise DriverError(f"{p.name} 的 Document.xml 无法解析：{exc}") from exc

    label = ""
    top_props = root.find("./Properties")
    if top_props is not None:
        for prop in top_props.findall("./Property"):
            if prop.get("name") == "Label":
                child = _first_child(prop)
                if child is not None and child.get("value"):
                    label = child.get("value") or ""

    data_by_name: dict[str, ET.Element] = {}
    for obj_el in root.findall("./ObjectData/Object"):
        name = obj_el.get("name")
        if name:
            data_by_name[name] = obj_el

    objects: list[dict[str, Any]] = []
    for obj_el in root.findall("./Objects/Object"):
        name = obj_el.get("name") or ""
        type_id = obj_el.get("type") or ""
        if not name:
            continue
        info: dict[str, Any] = {
            "name": name,
            "type": type_id,
            "label": name,
            "props": {},
            "links": {},
            "group": [],
            "geometry": [],
            "constraints": [],
            "placement": None,
        }
        data_el = data_by_name.get(name)
        if data_el is not None:
            props_container = data_el.find("./Properties")
            if props_container is not None:
                _read_properties(props_container, info)
        objects.append(info)
    return objects, label


def _first_child(el: ET.Element) -> ET.Element | None:
    for child in el:
        return child
    return None


def _read_properties(container: ET.Element, info: dict[str, Any]) -> None:
    for prop in container.findall("./Property"):
        name = prop.get("name") or ""
        ptype = prop.get("type") or ""
        if not name:
            continue
        if ptype == "Part::PropertyGeometryList":
            info["geometry"] = _parse_geometry_list(prop)
        elif ptype == "Sketcher::PropertyConstraintList":
            info["constraints"] = _parse_constraint_list(prop)
        elif ptype == "App::PropertyPlacement":
            info["placement"] = _parse_placement(prop)
        elif ptype in (
            "App::PropertyLink",
            "App::PropertyLinkSub",
            "App::PropertyLinkList",
            "App::PropertyLinkSubList",
            "App::PropertyXLink",
            "App::PropertyXLinkSub",
            "App::PropertyXLinkList",
            "App::PropertyXLinkSubList",
        ):
            _read_link(prop, name, ptype, info)
        elif name == "Label":
            child = _first_child(prop)
            if child is not None and child.get("value"):
                info["label"] = child.get("value")
        else:
            value = _parse_scalar(prop)
            if value is not None:
                info["props"][name] = value


def _parse_scalar(prop: ET.Element) -> Any:
    child = _first_child(prop)
    if child is None:
        return None
    tag = child.tag
    raw = child.get("value")
    if tag == "String":
        return raw
    if tag == "Float":
        return _num(raw)
    if tag == "Integer":
        try:
            return int(raw or "")
        except ValueError:
            return None
    if tag == "Bool":
        return str(raw).lower() in ("true", "1")
    if tag == "Vector":
        return [_num(child.get("x")), _num(child.get("y")), _num(child.get("z"))]
    if tag in ("StringList", "IntegerList", "FloatList"):
        items: list[Any] = []
        for item in child:
            value = item.get("value")
            if item.tag == "Integer":
                try:
                    items.append(int(value or ""))
                except ValueError:
                    items.append(value)
            elif item.tag == "Float":
                items.append(_num(value))
            else:
                items.append(value)
        return items
    return raw


def _read_link(prop: ET.Element, name: str, ptype: str, info: dict[str, Any]) -> None:
    child = _first_child(prop)
    if child is None:
        return
    if ptype in ("App::PropertyLink", "App::PropertyXLink"):
        target = child.get("value")
        if target:
            info["links"][name] = {"name": target, "subs": []}
        return
    if ptype in ("App::PropertyLinkSub", "App::PropertyXLinkSub"):
        target = child.get("value")
        subs = [s.get("value") for s in child.findall("./SubList/Sub") if s.get("value")]
        if target:
            info["links"][name] = {"name": target, "subs": subs}
        return
    # 列表类：LinkList / LinkSubList / XLink*
    entries: list[str] = []
    for link in child.findall("./Link"):
        if link.get("value"):
            entries.append(link.get("value") or "")
    if not entries:
        for sub in child.findall("./LinkSub"):
            if sub.get("value"):
                entries.append(sub.get("value") or "")
    if not entries:
        return
    if name == "Group":
        info["group"] = entries
    else:
        info["links"][name] = {"name": entries[0], "subs": [], "names": entries}


def _parse_placement(prop: ET.Element) -> dict[str, Any] | None:
    child = _first_child(prop)
    if child is None or child.tag not in ("Placement", "PropertyPlacement"):
        return None
    return {
        "base": [_num(child.get("Px")), _num(child.get("Py")), _num(child.get("Pz"))],
        "rotation": [
            _num(child.get("Q0")),
            _num(child.get("Q1")),
            _num(child.get("Q2")),
            _num(child.get("Q3"), 1.0),
        ],
    }


def _parse_geometry_list(prop: ET.Element) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    gl = prop.find("./GeometryList")
    if gl is None:
        return out
    for geom in gl.findall("./Geometry"):
        type_id = geom.get("type") or ""
        attrs: dict[str, Any] = {}
        child = _first_child(geom)
        if child is not None:
            for key, value in child.attrib.items():
                try:
                    attrs[key] = float(value)
                except ValueError:
                    attrs[key] = value
        out.append(_canonical_geometry(type_id, attrs))
    return out


def _canonical_geometry(type_id: str, attrs: dict[str, Any]) -> dict[str, Any]:
    if type_id == "Part::GeomCircle":
        return {
            "kind": "circle",
            "center": [_num(attrs.get("CenterX")), _num(attrs.get("CenterY"))],
            "radius": _num(attrs.get("Radius")),
        }
    if type_id == "Part::GeomLineSegment":
        return {
            "kind": "line",
            "start": [_num(attrs.get("StartX")), _num(attrs.get("StartY"))],
            "end": [_num(attrs.get("EndX")), _num(attrs.get("EndY"))],
        }
    if type_id == "Part::GeomArcOfCircle":
        return {
            "kind": "arc",
            "center": [_num(attrs.get("CenterX")), _num(attrs.get("CenterY"))],
            "radius": _num(attrs.get("Radius")),
            "start_angle": round(math.degrees(_num(attrs.get("StartAngle"))), 9),
            "end_angle": round(math.degrees(_num(attrs.get("EndAngle"))), 9),
        }
    return {"kind": "other", "freecad_type": type_id, "attrs": attrs}


def _parse_constraint_list(prop: ET.Element) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    cl = prop.find("./ConstraintList")
    if cl is None:
        return out
    entries = cl.findall("./Constrain") or cl.findall("./Constraint")
    for c in entries:
        raw_type = c.get("Type") or ""
        ctype: Any
        try:
            ctype = _CONSTRAINT_TYPES.get(int(raw_type), int(raw_type))
        except ValueError:
            ctype = raw_type.lower()
        out.append(
            {
                "type": ctype,
                "name": c.get("Name") or "",
                "value": _num(c.get("Value")),
                "first": int(_num(c.get("First"), -1)),
                "first_pos": int(_num(c.get("FirstPos"))),
                "second": int(_num(c.get("Second"), -1)),
                "second_pos": int(_num(c.get("SecondPos"))),
                "third": int(_num(c.get("Third"), -1)),
                "third_pos": int(_num(c.get("ThirdPos"))),
            }
        )
    return out


# ---- ObjInfo → IR ----


def _geometry_node(gid: str, geom: dict[str, Any], label: str) -> dict[str, Any]:
    meta = {"source": SOURCE, "label": f"{label} 几何"}
    kind = geom.get("kind")
    if kind == "circle":
        return {
            "id": gid,
            "op": "sketch.circle",
            "inputs": [],
            "params": {"center": geom.get("center", [0, 0]), "radius": geom.get("radius", 0)},
            "meta": meta,
        }
    if kind == "line":
        return {
            "id": gid,
            "op": "sketch.line",
            "inputs": [],
            "params": {"start": geom.get("start", [0, 0]), "end": geom.get("end", [0, 0])},
            "meta": meta,
        }
    if kind == "arc":
        return {
            "id": gid,
            "op": "sketch.arc",
            "inputs": [],
            "params": {
                "center": geom.get("center", [0, 0]),
                "radius": geom.get("radius", 0),
                "start_angle": geom.get("start_angle", 0),
                "end_angle": geom.get("end_angle", 0),
            },
            "meta": meta,
        }
    # 不认识的几何体：原样保留
    freecad_type = geom.get("freecad_type") or "geometry"
    return {
        "id": gid,
        "op": f"vendor.freecad.{_sanitize(str(freecad_type))}",
        "inputs": [],
        "params": {"attrs": geom.get("attrs", {})},
        "meta": meta,
    }


def _edge_refs(link: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not link:
        return []
    return [{"kind": "edge", "hint": {"freecad": sub}} for sub in (link.get("subs") or [])]


def build_ir(
    objects: list[dict[str, Any]],
    asset_id: str = "asset",
    asset_name: str | None = None,
    units: str = "mm",
) -> dict[str, Any]:
    """把 ObjInfo 列表映射成通用配方 IR。"""
    nodes: list[dict[str, Any]] = []
    node_ids: set[str] = set()
    by_name = {o["name"]: o for o in objects if o.get("name")}
    type_of = {name: (o.get("type") or "") for name, o in by_name.items()}

    sketch_geom: dict[str, list[str]] = {}
    sketch_transform: dict[str, str | None] = {}
    node_of: dict[str, str | None] = {}

    # Body 内的特征链：前一个特征作为当前特征的基体
    prev_feature: dict[str, str | None] = {}
    body_tips: list[str] = []
    for o in objects:
        if o.get("type") != "PartDesign::Body":
            continue
        prev: str | None = None
        for child in o.get("group") or []:
            ctype = type_of.get(child, "")
            if ctype == "Sketcher::SketchObject":
                continue
            if ctype.startswith("PartDesign::") and ctype not in _HELPERS:
                prev_feature[child] = prev
                prev = child
        tip = ((o.get("links") or {}).get("Tip") or {}).get("name")
        if tip and tip in by_name:
            body_tips.append(tip)

    def emit(node: dict[str, Any]) -> None:
        if node["id"] in node_ids:
            return
        node_ids.add(node["id"])
        nodes.append(node)

    def meta(label: str) -> dict[str, str]:
        return {"source": SOURCE, "label": label}

    def link_target(links: dict[str, Any], key: str) -> str | None:
        link = links.get(key) or {}
        target = link.get("name")
        return str(target) if target else None

    def base_input(name: str, links: dict[str, Any]) -> str | None:
        prev = prev_feature.get(name)
        if prev and node_of.get(prev):
            return node_of[prev]
        target = link_target(links, "Base")
        if target and node_of.get(target):
            return node_of[target]
        return None

    def sketch_inputs(links: dict[str, Any]) -> list[str]:
        sketch = link_target(links, "Profile")
        if not sketch:
            return []
        transform = sketch_transform.get(sketch)
        if transform:
            return [transform]
        return list(sketch_geom.get(sketch, []))

    for o in objects:
        name = o.get("name") or ""
        if not name:
            continue
        otype = o.get("type") or ""
        label = o.get("label") or name
        props = o.get("props") or {}
        links = o.get("links") or {}

        if otype == "Sketcher::SketchObject":
            geom_ids: list[str] = []
            for i, geom in enumerate(o.get("geometry") or []):
                gid = f"{name}.g{i}"
                emit(_geometry_node(gid, geom, label))
                geom_ids.append(gid)
            for j, c in enumerate(o.get("constraints") or []):
                cid = f"{name}.c{j}"
                inputs: list[str] = []
                for key in ("first", "second", "third"):
                    idx = c.get(key, -1)
                    if isinstance(idx, int) and 0 <= idx < len(geom_ids) and geom_ids[idx] not in inputs:
                        inputs.append(geom_ids[idx])
                params: dict[str, Any] = {"type": c.get("type")}
                value = c.get("value")
                if c.get("name"):
                    params["name"] = c["name"]
                if value not in (None, 0, 0.0) or c.get("type") in _DIMENSIONAL:
                    params["value"] = value
                emit(
                    {
                        "id": cid,
                        "op": "sketch.constraint",
                        "inputs": inputs,
                        "params": params,
                        "meta": meta(f"{label} 约束"),
                    }
                )
            sketch_geom[name] = geom_ids
            placement = o.get("placement")
            if geom_ids and not _identity_placement(placement):
                tid = f"{name}.placement"
                emit(
                    {
                        "id": tid,
                        "op": "transform",
                        "inputs": list(geom_ids),
                        "params": {
                            "translation": placement["base"],
                            "rotation": placement["rotation"],
                        },
                        "meta": meta(f"{label} 放置"),
                    }
                )
                sketch_transform[name] = tid
            else:
                sketch_transform[name] = None
            node_of[name] = None
            continue

        if otype in _HELPERS:
            continue

        if otype == "PartDesign::Pad":
            params = {
                "depth": _num(props.get("Length")),
                "direction": "-Z" if props.get("Reversed") else "+Z",
            }
            if props.get("Midplane"):
                params["symmetric"] = True
            taper = _num(props.get("TaperAngle"))
            if taper:
                params["taper_angle"] = taper
            emit(
                {
                    "id": name,
                    "op": "feature.extrude",
                    "inputs": sketch_inputs(links),
                    "params": params,
                    "meta": meta(label),
                }
            )
            node_of[name] = name
            continue

        if otype == "PartDesign::Pocket":
            tool_id = f"{name}.tool"
            emit(
                {
                    "id": tool_id,
                    "op": "feature.extrude",
                    "inputs": sketch_inputs(links),
                    "params": {
                        "depth": _num(props.get("Length")),
                        "direction": "-Z" if props.get("Reversed") else "+Z",
                    },
                    "meta": meta(f"{label} 工具"),
                }
            )
            base = base_input(name, links)
            emit(
                {
                    "id": name,
                    "op": "bool.cut",
                    "inputs": ([base] if base else []) + [tool_id],
                    "params": {},
                    "meta": meta(label),
                }
            )
            node_of[name] = name
            continue

        if otype == "PartDesign::Revolution":
            params: dict[str, Any] = {"angle": _num(props.get("Angle"), 360.0)}
            axis_ref = links.get("ReferenceAxis")
            if axis_ref and axis_ref.get("name"):
                params["axis_ref"] = {"object": axis_ref.get("name"), "subs": axis_ref.get("subs", [])}
            else:
                params["axis"] = [0, 0, 1]
            if props.get("Reversed"):
                params["reversed"] = True
            if props.get("Midplane"):
                params["symmetric"] = True
            emit(
                {
                    "id": name,
                    "op": "feature.revolve",
                    "inputs": sketch_inputs(links),
                    "params": params,
                    "meta": meta(label),
                }
            )
            node_of[name] = name
            continue

        if otype in ("PartDesign::Fillet", "PartDesign::Chamfer"):
            base = base_input(name, links)
            refs = _edge_refs(links.get("Base"))
            if otype == "PartDesign::Fillet":
                op = "feature.fillet"
                params = {"radius": _num(props.get("Radius"))}
            else:
                op = "feature.chamfer"
                params = {"size": _num(props.get("Size", props.get("ChamferSize")))}
            node: dict[str, Any] = {
                "id": name,
                "op": op,
                "inputs": [base] if base else [],
                "params": params,
                "meta": meta(label),
            }
            if refs:
                node["refs"] = refs
            emit(node)
            node_of[name] = name
            continue

        if otype == "PartDesign::LinearPattern":
            base = base_input(name, links)
            params = {
                "occurrences": int(_num(props.get("Occurrences"), 1)),
                "length": _num(props.get("Length")),
            }
            direction = props.get("Direction")
            if isinstance(direction, list) and len(direction) == 3:
                params["direction"] = direction
            emit(
                {
                    "id": name,
                    "op": "pattern.linear",
                    "inputs": [base] if base else [],
                    "params": params,
                    "meta": meta(label),
                }
            )
            node_of[name] = name
            continue

        if otype == "PartDesign::PolarPattern":
            base = base_input(name, links)
            params = {
                "occurrences": int(_num(props.get("Occurrences"), 1)),
                "angle": _num(props.get("Angle"), 360.0),
            }
            emit(
                {
                    "id": name,
                    "op": "pattern.polar",
                    "inputs": [base] if base else [],
                    "params": params,
                    "meta": meta(label),
                }
            )
            node_of[name] = name
            continue

        if otype == "PartDesign::Mirrored":
            base = base_input(name, links)
            params = {}
            plane = link_target(links, "MirrorPlane")
            if plane:
                params["plane"] = plane
            emit(
                {
                    "id": name,
                    "op": "pattern.mirror",
                    "inputs": [base] if base else [],
                    "params": params,
                    "meta": meta(label),
                }
            )
            node_of[name] = name
            continue

        # 其他对象：原样保留为方言不透明节点
        vparams: dict[str, Any] = {}
        for key, value in props.items():
            if isinstance(value, (str, int, float, bool)):
                vparams[key] = value
            elif isinstance(value, list) and all(isinstance(v, (str, int, float, bool)) for v in value):
                vparams[key] = value
        vinputs: list[str] = []
        base = base_input(name, links)
        if base:
            vinputs.append(base)
        for key in ("Profile", "BaseFeature"):
            target = link_target(links, key)
            if target and node_of.get(target) and node_of[target] not in vinputs:
                vinputs.append(node_of[target] or "")
        emit(
            {
                "id": name,
                "op": f"vendor.freecad.{_sanitize(otype)}",
                "inputs": vinputs,
                "params": vparams,
                "meta": meta(label),
            }
        )
        node_of[name] = name

    tips = [node_of[t] for t in body_tips if node_of.get(t)]
    if tips:
        output: str | list[str] = tips[0] if len(tips) == 1 else tips
    else:
        last: str | None = None
        for o in reversed(objects):
            nid = node_of.get(o.get("name") or "")
            if nid:
                last = nid
                break
        if last is None:
            raise DriverError("文档里没有可提取的几何特征")
        output = last

    return {
        "irVersion": "0.1",
        "asset": {"id": asset_id, "name": asset_name or asset_id, "units": units},
        "nodes": nodes,
        "output": output,
    }
