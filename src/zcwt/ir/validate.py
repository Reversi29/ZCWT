# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""配方 IR v0.1 的结构校验。

只依赖标准库。校验规则与 docs/ir-spec.md、spec/ir-0.1.schema.json 保持一致。
"""

from __future__ import annotations

import re
from typing import Any

CORE_OPS = frozenset(
    {
        "sketch.circle",
        "sketch.rectangle",
        "sketch.line",
        "sketch.arc",
        "sketch.constraint",
        "feature.extrude",
        "feature.revolve",
        "feature.sweep",
        "feature.loft",
        "feature.fillet",
        "feature.chamfer",
        "feature.shell",
        "bool.union",
        "bool.cut",
        "bool.intersect",
        "pattern.linear",
        "pattern.polar",
        "pattern.mirror",
        "transform",
        "assembly.instance",
        "assembly.mate",
        "param.set",
        "param.expression",
    }
)

SUPPORTED_VERSIONS = frozenset({"0.1"})
SUPPORTED_UNITS = frozenset({"mm", "cm", "m", "in"})

_CORE_OP_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_VENDOR_OP_RE = re.compile(r"^vendor\.[A-Za-z0-9_]+\.[A-Za-z0-9_]+$")
_PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class ValidationError(ValueError):
    """校验失败，携带全部错误信息。"""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors))


def is_vendor_op(op: str) -> bool:
    """是否为方言算子（vendor.<vendor>.<name>）。"""
    return bool(_VENDOR_OP_RE.match(op))


def _is_core_op(op: str) -> bool:
    return bool(_CORE_OP_RE.match(op))


def validate_document(doc: Any) -> list[str]:
    """校验 IR 文档，返回错误列表；空列表表示通过。"""
    errors: list[str] = []

    if not isinstance(doc, dict):
        return ["document 必须是 JSON 对象"]

    version = doc.get("irVersion")
    if version not in SUPPORTED_VERSIONS:
        errors.append(f"irVersion 必须是 {sorted(SUPPORTED_VERSIONS)} 之一，实际为 {version!r}")

    asset = doc.get("asset")
    if not isinstance(asset, dict):
        errors.append("asset 必须是对象")
    else:
        asset_id = asset.get("id")
        if not isinstance(asset_id, str) or not asset_id:
            errors.append("asset.id 必须是非空字符串")
        units = asset.get("units", "mm")
        if units not in SUPPORTED_UNITS:
            errors.append(f"asset.units 必须是 {sorted(SUPPORTED_UNITS)} 之一，实际为 {units!r}")

    errors.extend(_validate_parameters(doc.get("parameters", [])))

    nodes = doc.get("nodes")
    node_ids: list[str] = []
    if not isinstance(nodes, list) or not nodes:
        errors.append("nodes 必须是非空数组")
        nodes = []
    else:
        node_ids = _validate_nodes(nodes, errors)
        errors.extend(_detect_cycles(nodes, node_ids))

    output = doc.get("output")
    outputs = [output] if isinstance(output, str) else output
    if not isinstance(outputs, list) or not outputs:
        errors.append("output 必须是节点 id 或节点 id 数组")
    else:
        known = set(node_ids)
        for out in outputs:
            if not isinstance(out, str) or out not in known:
                errors.append(f"output 引用了不存在的节点 {out!r}")

    return errors


def _validate_parameters(parameters: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(parameters, list):
        return ["parameters 必须是数组"]
    seen: set[str] = set()
    for i, param in enumerate(parameters):
        if not isinstance(param, dict):
            errors.append(f"parameters[{i}] 必须是对象")
            continue
        name = param.get("name")
        if not isinstance(name, str) or not _PARAM_NAME_RE.match(name):
            errors.append(f"parameters[{i}].name 不合法：{name!r}")
            continue
        if name in seen:
            errors.append(f"参数名重复：{name}")
        seen.add(name)
        if "value" not in param:
            errors.append(f"parameters[{i}] 缺少 value")
    return errors


def _validate_nodes(nodes: list[Any], errors: list[str]) -> list[str]:
    node_ids: list[str] = []
    for i, node in enumerate(nodes):
        if not isinstance(node, dict):
            errors.append(f"nodes[{i}] 必须是对象")
            continue
        node_id = node.get("id")
        if not isinstance(node_id, str) or not node_id:
            errors.append(f"nodes[{i}].id 必须是非空字符串")
            continue
        if node_id in node_ids:
            errors.append(f"节点 id 重复：{node_id}")
        node_ids.append(node_id)

        op = node.get("op")
        if not isinstance(op, str) or not (_is_core_op(op) or is_vendor_op(op)):
            errors.append(f"节点 {node_id} 的 op 不合法：{op!r}")

        inputs = node.get("inputs", [])
        if not isinstance(inputs, list) or not all(isinstance(x, str) for x in inputs):
            errors.append(f"节点 {node_id} 的 inputs 必须是字符串数组")

        params = node.get("params", {})
        if not isinstance(params, dict):
            errors.append(f"节点 {node_id} 的 params 必须是对象")

    known = set(node_ids)
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str):
            continue
        for src in node.get("inputs", []) or []:
            if isinstance(src, str) and src not in known:
                errors.append(f"节点 {node['id']} 的 inputs 引用了不存在的节点 {src!r}")
    return node_ids


def _detect_cycles(nodes: list[Any], node_ids: list[str]) -> list[str]:
    """Kahn 拓扑排序检测环。"""
    edges: dict[str, list[str]] = {nid: [] for nid in node_ids}
    indegree: dict[str, int] = {nid: 0 for nid in node_ids}
    for node in nodes:
        if not isinstance(node, dict) or not isinstance(node.get("id"), str):
            continue
        dst = node["id"]
        for src in node.get("inputs", []) or []:
            if src in edges:
                edges[src].append(dst)
                indegree[dst] += 1

    queue = [nid for nid in node_ids if indegree[nid] == 0]
    visited = 0
    while queue:
        cur = queue.pop()
        visited += 1
        for nxt in edges[cur]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)

    if visited != len(node_ids):
        return ["nodes 存在循环依赖"]
    return []
