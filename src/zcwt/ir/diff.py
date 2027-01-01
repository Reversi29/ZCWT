# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""配方 IR 的语义 diff：以节点为单位比较两份 IR 文档。"""

from __future__ import annotations

from typing import Any

from zcwt.ir.canonical import canonical_hash
from zcwt.ir.validate import is_vendor_op

_DOC_FIELDS = ("irVersion", "asset", "parameters", "output", "extensions")


def diff_documents(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """返回 {from, to, changes, summary}。空 changes 表示两份配方等价。"""
    changes: list[dict[str, Any]] = []
    changes.extend(_diff_doc_fields(before, after))
    changes.extend(_diff_nodes(before, after))

    added = sum(1 for c in changes if c["kind"] == "node.added")
    removed = sum(1 for c in changes if c["kind"] == "node.removed")
    return {
        "from": canonical_hash(before),
        "to": canonical_hash(after),
        "changes": changes,
        "summary": {
            "added": added,
            "removed": removed,
            "changed": len(changes) - added - removed,
            "total": len(changes),
        },
    }


def _diff_doc_fields(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for field in _DOC_FIELDS:
        if before.get(field) != after.get(field):
            out.append(
                {
                    "kind": "doc.changed",
                    "field": field,
                    "before": before.get(field),
                    "after": after.get(field),
                }
            )
    return out


def _diff_nodes(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    b_nodes = {n["id"]: n for n in before.get("nodes", [])}
    a_nodes = {n["id"]: n for n in after.get("nodes", [])}
    out: list[dict[str, Any]] = []

    for nid, node in a_nodes.items():
        if nid not in b_nodes:
            out.append({"kind": "node.added", "node": nid, "op": node["op"]})
            continue
        old = b_nodes[nid]
        if is_vendor_op(node["op"]) or is_vendor_op(old["op"]):
            if old != node:
                out.append({"kind": "vendor.opaque.changed", "node": nid})
            continue
        out.extend(_diff_node(nid, old, node))

    for nid, node in b_nodes.items():
        if nid not in a_nodes:
            out.append({"kind": "node.removed", "node": nid, "op": node["op"]})
    return out


def _diff_node(nid: str, old: dict[str, Any], new: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if old.get("op") != new.get("op"):
        out.append({"kind": "node.op.changed", "node": nid, "before": old.get("op"), "after": new.get("op")})
    if old.get("inputs", []) != new.get("inputs", []):
        out.append(
            {
                "kind": "inputs.changed",
                "node": nid,
                "before": old.get("inputs", []),
                "after": new.get("inputs", []),
            }
        )
    b_params = old.get("params", {})
    a_params = new.get("params", {})
    for key in sorted(set(b_params) | set(a_params)):
        if b_params.get(key) != a_params.get(key):
            out.append(
                {
                    "kind": "param.changed",
                    "node": nid,
                    "param": key,
                    "before": b_params.get(key),
                    "after": a_params.get(key),
                }
            )
    if old.get("refs") != new.get("refs"):
        out.append({"kind": "ref.changed", "node": nid, "before": old.get("refs"), "after": new.get("refs")})
    return out
