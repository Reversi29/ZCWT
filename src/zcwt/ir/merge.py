# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""配方 IR 的三路语义合并：base / ours / theirs 逐节点、逐字段归并。

规则（节点以持久 id 对齐）：
- 只改了一侧 → 取改的那一侧；两侧改成一样 → 取该结果；
- 两侧改了同一节点的不同字段 / 不同参数键 → 字段级合并；
- 两侧把同一字段（或同一参数键）改成不同值 → 冲突（记录 base/ours/theirs）；
- 一侧删除、另一侧未改 → 删除；一侧删除、另一侧修改 → 冲突；
- 两侧各自新增节点 → 都保留；同一 id 两侧新增且内容不同 → 冲突；
- 合并结果通过 IR 校验（引用完整、无环）才返回 ok；否则记 graph.invalid 冲突。

输出 doc 的节点顺序：base 顺序在前，其后是 ours 新增、theirs 新增。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from zcwt.ir.validate import validate_document

_MISSING = object()
_DOC_ORDER = ("irVersion", "asset", "parameters", "nodes", "output", "extensions")


@dataclass(frozen=True)
class MergeResult:
    ok: bool
    doc: dict[str, Any] | None = None
    conflicts: tuple[dict[str, Any], ...] = ()
    stats: dict[str, int] = field(default_factory=dict)


def merge_documents(
    base: dict[str, Any],
    ours: dict[str, Any],
    theirs: dict[str, Any],
) -> MergeResult:
    """三路合并三份 IR 文档。ok=False 时 doc 为 None，conflicts 给出全部冲突。"""
    conflicts: list[dict[str, Any]] = []
    merged_fields: dict[str, Any] = {}

    # ---- 文档级字段 ----
    for key in _DOC_ORDER:
        if key == "nodes":
            continue
        b = base.get(key, _MISSING)
        o = ours.get(key, _MISSING)
        t = theirs.get(key, _MISSING)
        if b is _MISSING and o is _MISSING and t is _MISSING:
            continue
        if key == "parameters":
            ok, value, sub = _merge_named_list(
                _as_list(b), _as_list(o), _as_list(t), key_name="name"
            )
            if not ok:
                for c in sub:
                    conflicts.append({"kind": "paramset.conflict", "field": "parameters", **c})
                continue
            merged_fields[key] = value
        elif key == "asset":
            ok, value, sub = _merge_flat_dict(_as_dict(b), _as_dict(o), _as_dict(t), prefix="asset")
            if not ok:
                conflicts.extend(sub)
                continue
            merged_fields[key] = value
        else:
            ok, value = _three(b, o, t)
            if not ok:
                conflicts.append(
                    {
                        "kind": "doc.conflict",
                        "field": key,
                        "base": _jsonable(b),
                        "ours": _jsonable(o),
                        "theirs": _jsonable(t),
                    }
                )
                continue
            if value is not _MISSING:
                merged_fields[key] = value

    # ---- 节点级 ----
    b_nodes = {n["id"]: n for n in base.get("nodes", [])}
    o_nodes = {n["id"]: n for n in ours.get("nodes", [])}
    t_nodes = {n["id"]: n for n in theirs.get("nodes", [])}
    all_ids = list(dict.fromkeys([*b_nodes, *o_nodes, *t_nodes]))

    merged_nodes: dict[str, dict[str, Any]] = {}
    added = removed = changed = 0
    for nid in all_ids:
        in_b, in_o, in_t = nid in b_nodes, nid in o_nodes, nid in t_nodes
        b, o, t = b_nodes.get(nid), o_nodes.get(nid), t_nodes.get(nid)

        if in_b and in_o and in_t:
            ok, node, sub = _merge_node(nid, b, o, t)  # type: ignore[arg-type]
            if not ok:
                conflicts.extend(sub)
                continue
            merged_nodes[nid] = node  # type: ignore[assignment]
            if not _eq(node, b):
                changed += 1
        elif in_b and not in_o and not in_t:
            removed += 1
        elif in_b and not in_o and in_t:
            if _eq(t, b):
                removed += 1
            else:
                conflicts.append(
                    {
                        "kind": "node.modify-delete",
                        "node": nid,
                        "deleted_by": "ours",
                        "modified_by": "theirs",
                        "base": b,
                        "theirs": t,
                    }
                )
        elif in_b and in_o and not in_t:
            if _eq(o, b):
                removed += 1
            else:
                conflicts.append(
                    {
                        "kind": "node.modify-delete",
                        "node": nid,
                        "deleted_by": "theirs",
                        "modified_by": "ours",
                        "base": b,
                        "ours": o,
                    }
                )
        elif not in_b and in_o and not in_t:
            merged_nodes[nid] = o  # type: ignore[assignment]
            added += 1
        elif not in_b and not in_o and in_t:
            merged_nodes[nid] = t  # type: ignore[assignment]
            added += 1
        elif not in_b and in_o and in_t:
            if _eq(o, t):
                merged_nodes[nid] = o  # type: ignore[assignment]
                added += 1
            else:
                conflicts.append(
                    {
                        "kind": "node.add-add",
                        "node": nid,
                        "ours": o,
                        "theirs": t,
                    }
                )

    if conflicts:
        return MergeResult(ok=False, doc=None, conflicts=tuple(conflicts))

    # 节点顺序：base 顺序在前，ours 新增次之，theirs 新增最后
    order: list[str] = []
    for nid in b_nodes:
        if nid in merged_nodes:
            order.append(nid)
    for nid in o_nodes:
        if nid not in b_nodes and nid in merged_nodes:
            order.append(nid)
    for nid in t_nodes:
        if nid not in b_nodes and nid not in o_nodes and nid in merged_nodes:
            order.append(nid)

    doc: dict[str, Any] = {}
    for key in _DOC_ORDER:
        if key == "nodes":
            doc["nodes"] = [merged_nodes[nid] for nid in order]
        elif key in merged_fields:
            doc[key] = merged_fields[key]
    for key, value in merged_fields.items():
        if key not in doc:
            doc[key] = value

    errors = validate_document(doc)
    if errors:
        return MergeResult(
            ok=False,
            doc=None,
            conflicts=({"kind": "graph.invalid", "errors": errors},),
        )

    return MergeResult(
        ok=True,
        doc=doc,
        stats={"added": added, "removed": removed, "changed": changed},
    )


# ---- 基础三路归并 ----


def _eq(a: Any, b: Any) -> bool:
    if a is _MISSING or b is _MISSING:
        return a is b
    return a == b


def _jsonable(value: Any) -> Any:
    return None if value is _MISSING else value


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _three(base: Any, ours: Any, theirs: Any) -> tuple[bool, Any]:
    """三路选值：返回 (ok, value)。冲突时 ok=False。"""
    if _eq(ours, theirs):
        return True, ours
    if _eq(ours, base):
        return True, theirs
    if _eq(theirs, base):
        return True, ours
    return False, None


def _merge_flat_dict(
    base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any], prefix: str
) -> tuple[bool, dict[str, Any], list[dict[str, Any]]]:
    conflicts: list[dict[str, Any]] = []
    out: dict[str, Any] = {}
    for key in dict.fromkeys([*base, *ours, *theirs]):
        b = base.get(key, _MISSING)
        o = ours.get(key, _MISSING)
        t = theirs.get(key, _MISSING)
        ok, value = _three(b, o, t)
        if not ok:
            conflicts.append(
                {
                    "kind": f"{prefix}.conflict",
                    "field": key,
                    "base": _jsonable(b),
                    "ours": _jsonable(o),
                    "theirs": _jsonable(t),
                }
            )
            continue
        if value is not _MISSING:
            out[key] = value
    return (not conflicts), out, conflicts


def _merge_named_list(
    base: list[Any], ours: list[Any], theirs: list[Any], key_name: str
) -> tuple[bool, list[Any], list[dict[str, Any]]]:
    """按名字键归并对象列表（如 parameters 按 name）。"""
    b_map = {item[key_name]: item for item in base if isinstance(item, dict) and key_name in item}
    o_map = {item[key_name]: item for item in ours if isinstance(item, dict) and key_name in item}
    t_map = {item[key_name]: item for item in theirs if isinstance(item, dict) and key_name in item}
    # 非对象/缺键的条目退化为整表比较
    if sum(len(x) for x in (b_map, o_map, t_map)) != len(base) + len(ours) + len(theirs):
        ok, value = _three(base, ours, theirs)
        if ok:
            return True, value, []
        return False, [], [{"kind": "list.conflict", "base": base, "ours": ours, "theirs": theirs}]

    conflicts: list[dict[str, Any]] = []
    out: dict[str, Any] = {}
    for name in dict.fromkeys([*b_map, *o_map, *t_map]):
        b = b_map.get(name, _MISSING)
        o = o_map.get(name, _MISSING)
        t = t_map.get(name, _MISSING)
        ok, value = _three(b, o, t)
        if not ok:
            conflicts.append(
                {
                    "kind": "item.conflict",
                    "name": name,
                    "base": _jsonable(b),
                    "ours": _jsonable(o),
                    "theirs": _jsonable(t),
                }
            )
            continue
        if value is not _MISSING:
            out[name] = value
    if conflicts:
        return False, [], conflicts
    order = list(dict.fromkeys([*b_map, *o_map, *t_map]))
    return True, [out[name] for name in order if name in out], []


def _merge_node(
    nid: str, base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any]
) -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]]]:
    conflicts: list[dict[str, Any]] = []
    merged: dict[str, Any] = {"id": nid}
    keys = list(dict.fromkeys([*base, *ours, *theirs]))
    for key in keys:
        if key == "id":
            continue
        b = base.get(key, _MISSING)
        o = ours.get(key, _MISSING)
        t = theirs.get(key, _MISSING)
        if key == "params":
            ok, value, sub = _merge_flat_dict(
                _as_dict(b), _as_dict(o), _as_dict(t), prefix="param"
            )
            if not ok:
                for c in sub:
                    conflicts.append({"node": nid, **c})
                continue
            if value or b is not _MISSING or o is not _MISSING or t is not _MISSING:
                merged["params"] = value
            continue
        ok, value = _three(b, o, t)
        if not ok:
            conflicts.append(
                {
                    "kind": "field.conflict",
                    "node": nid,
                    "field": key,
                    "base": _jsonable(b),
                    "ours": _jsonable(o),
                    "theirs": _jsonable(t),
                }
            )
            continue
        if value is not _MISSING:
            merged[key] = value
    if conflicts:
        return False, None, conflicts
    return True, merged, []
