# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""圆柱演示驱动与演示内核。

原生源文件（演示用 JSON）：
    {"radius": 10, "height": 20}

提取为通用配方 IR：sketch.circle(radius) + feature.extrude(depth)，
重放内核把配方执行为确定性的圆柱结果 JSON。

演示内核还支持矩形拉伸（长方体）：sketch.rectangle(width, height) + feature.extrude(depth)，
对应 box_ir() 构造的配方，结果为 {"shape": "box", width, height, depth, ...}。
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


class CylinderKernel:
    """纯 Python 演示内核：支持 sketch.circle / sketch.rectangle 与 feature.extrude（圆柱、长方体）。"""

    name = "zcwt.kernel.cylinder"
    _OPS = frozenset({"sketch.circle", "sketch.rectangle", "feature.extrude"})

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
                shapes[node["id"]] = {"shape": "circle", "radius": float(radius)}
            elif op == "sketch.rectangle":
                width = self._resolve(p.get("width"), params)
                height = self._resolve(p.get("height"), params)
                for label, value in (("width", width), ("height", height)):
                    if not isinstance(value, (int, float)) or value <= 0:
                        raise ValueError(f"节点 {node['id']} 的 {label} 不合法：{value!r}")
                shapes[node["id"]] = {"shape": "rectangle", "width": float(width), "height": float(height)}
            else:  # feature.extrude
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
    r, h = spec["radius"], spec["height"]
    return {
        "shape": "cylinder",
        "radius": round(r, 6),
        "height": round(h, 6),
        "volume": round(math.pi * r * r * h, 6),
        "surface_area": round(2 * math.pi * r * (r + h), 6),
        "bbox": [round(2 * r, 6), round(2 * r, 6), round(h, 6)],
    }
