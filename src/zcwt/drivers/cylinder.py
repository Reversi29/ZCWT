# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""圆柱演示驱动与演示内核。

原生源文件（演示用 JSON）：
    {"radius": 10, "height": 20}

提取为通用配方 IR：sketch.circle(radius) + feature.extrude(depth)，
重放内核把配方执行为确定性的圆柱结果 JSON。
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


class CylinderKernel:
    """纯 Python 演示内核：只支持 sketch.circle 与 feature.extrude。"""

    name = "zcwt.kernel.cylinder"
    _OPS = frozenset({"sketch.circle", "feature.extrude"})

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
            else:  # feature.extrude
                src = node.get("inputs", [])
                if len(src) != 1 or shapes.get(src[0], {}).get("shape") != "circle":
                    raise ValueError(f"节点 {node['id']} 需要恰好一个圆形输入")
                depth = self._resolve(p.get("depth"), params)
                if not isinstance(depth, (int, float)) or depth <= 0:
                    raise ValueError(f"节点 {node['id']} 的 depth 不合法：{depth!r}")
                shapes[node["id"]] = {
                    "shape": "cylinder",
                    "radius": shapes[src[0]]["radius"],
                    "height": float(depth),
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
    r, h = spec["radius"], spec["height"]
    return {
        "shape": "cylinder",
        "radius": round(r, 6),
        "height": round(h, 6),
        "volume": round(math.pi * r * r * h, 6),
        "surface_area": round(2 * math.pi * r * (r + h), 6),
        "bbox": [round(2 * r, 6), round(2 * r, 6), round(h, 6)],
    }
