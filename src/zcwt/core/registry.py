# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""类型注册表：类型是插件描述符，继承与 facet 组合两个维度正交。

- 继承：子类型继承父类型的 mode / facets / identity / merge，只声明差异；
- facet 组合：一个资产同时挂多个语义面，各自提取、各自 diff；
- 回退：某个 facet 不可用时跳过并记入 degraded_facets；全部不可用时退回内容级比较。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from zcwt.sdk.plugins import load_entry_points, materialize
from zcwt.facets import builtin_facets
from zcwt.ir.canonical import canonical_hash
from zcwt.sdk.facet import AutoMergeResult, Facet, facet_identity, is_mergeable

VALID_MODES = frozenset({"recipe", "hybrid", "snapshot"})
VALID_MERGE = frozenset({"auto", "manual", "lock"})
VALID_IDENTITY = frozenset({"contentHash", "domainId", "lineage"})
_ID_RE = re.compile(r"^[a-z][a-z0-9-]*$")


class RegistryError(ValueError):
    """注册表校验失败。"""


@dataclass(frozen=True)
class TypeDescriptor:
    id: str
    parent: str | None = None
    mode: str | None = None  # None 表示继承父类型
    facets: tuple[str, ...] = ()
    identity: tuple[str, ...] = ()
    merge: str | None = None  # None 表示继承父类型


@dataclass
class TypeRegistry:
    _types: dict[str, TypeDescriptor] = field(default_factory=dict)
    _facets: dict[str, Facet] = field(default_factory=dict)

    # ---- 注册 ----

    def register_facet(self, facet: Facet) -> None:
        fid = getattr(facet, "id", None)
        if not isinstance(fid, str) or not _ID_RE.match(fid):
            raise RegistryError(f"facet id 不合法：{fid!r}")
        if fid in self._facets:
            raise RegistryError(f"facet 重复注册：{fid}")
        self._facets[fid] = facet

    def register_type(self, desc: TypeDescriptor) -> None:
        if not _ID_RE.match(desc.id):
            raise RegistryError(f"类型 id 不合法：{desc.id!r}")
        if desc.id in self._types:
            raise RegistryError(f"类型重复注册：{desc.id}")
        if desc.parent is not None and desc.parent not in self._types:
            raise RegistryError(f"父类型不存在：{desc.parent}")
        if desc.mode is not None and desc.mode not in VALID_MODES:
            raise RegistryError(f"mode 不合法：{desc.mode!r}")
        if desc.merge is not None and desc.merge not in VALID_MERGE:
            raise RegistryError(f"merge 不合法：{desc.merge!r}")
        for fid in desc.facets:
            if fid not in self._facets:
                raise RegistryError(f"facet 未注册：{fid}")
        for ident in desc.identity:
            if ident not in VALID_IDENTITY:
                raise RegistryError(f"identity 不合法：{ident!r}")

        self._types[desc.id] = desc
        try:
            chain = self.chain(desc.id)
        except RegistryError:
            del self._types[desc.id]
            raise
        if len(chain) != len(set(chain)):
            del self._types[desc.id]
            raise RegistryError(f"类型继承成环：{desc.id}")

    # ---- 查询 ----

    def get(self, type_id: str) -> TypeDescriptor:
        if type_id not in self._types:
            raise RegistryError(f"未知类型：{type_id}")
        return self._types[type_id]

    def types(self) -> list[str]:
        return list(self._types)

    def facets(self) -> list[str]:
        return list(self._facets)

    def facet(self, facet_id: str) -> Facet:
        if facet_id not in self._facets:
            raise RegistryError(f"未知 facet：{facet_id}")
        return self._facets[facet_id]

    def chain(self, type_id: str) -> tuple[str, ...]:
        """从该类型一路向上到根的类型链。"""
        out: list[str] = []
        cur: str | None = type_id
        while cur is not None:
            if cur in out:
                raise RegistryError(f"类型继承成环：{type_id}")
            if cur not in self._types:
                raise RegistryError(f"未知类型：{cur}")
            out.append(cur)
            cur = self._types[cur].parent
        return tuple(out)

    def effective_facets(self, type_id: str) -> tuple[str, ...]:
        """根 → 该类型累计生效的 facet（去重保序）。"""
        seen: list[str] = []
        for tid in reversed(self.chain(type_id)):
            for fid in self._types[tid].facets:
                if fid not in seen:
                    seen.append(fid)
        return tuple(seen)

    def effective_identity(self, type_id: str) -> tuple[str, ...]:
        """自身在前、父类型在后的身份计算器链（去重保序）。"""
        seen: list[str] = []
        for tid in self.chain(type_id):
            for ident in self._types[tid].identity:
                if ident not in seen:
                    seen.append(ident)
        if "contentHash" not in seen:
            seen.append("contentHash")
        return tuple(seen)

    def effective_mode(self, type_id: str) -> str:
        for tid in self.chain(type_id):
            mode = self._types[tid].mode
            if mode is not None:
                return mode
        return "snapshot"

    def effective_merge(self, type_id: str) -> str:
        for tid in self.chain(type_id):
            merge = self._types[tid].merge
            if merge is not None:
                return merge
        return "manual"

    # ---- 提取 / 差异 / 身份 ----

    def extract(self, type_id: str, data: bytes) -> dict[str, Any] | None:
        """按生效 facet 提取语义模型；没有任何 facet 适用时返回 None（快照兜底）。"""
        models: dict[str, Any] = {}
        for fid in self.effective_facets(type_id):
            model = self._facets[fid].extract(data)
            if model is not None:
                models[fid] = model
        if not models:
            return None
        return {"type": type_id, "facets": models}

    def diff(self, type_id: str, before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
        """按生效 facet 聚合差异；不可用的 facet 记入 degraded_facets；全部不可用则退回内容级比较。"""
        effective = self.effective_facets(type_id)
        changes: list[dict[str, Any]] = []
        used: list[str] = []
        degraded: list[str] = []

        if before is not None and after is not None:
            for fid in reversed(effective):
                if fid not in before.get("facets", {}) or fid not in after.get("facets", {}):
                    degraded.append(fid)
                    continue
                facet_changes = self._facets[fid].diff(before["facets"][fid], after["facets"][fid])
                if facet_changes is None:
                    degraded.append(fid)
                    continue
                used.append(fid)
                changes.extend(facet_changes)

        if not used:
            return self._content_diff(type_id, before, after, effective, degraded)

        return {
            "strategy": "facet",
            "type": type_id,
            "facets": used,
            "degraded_facets": degraded,
            "changes": changes,
            "summary": {"total": len(changes)},
        }

    def identity(self, type_id: str, model: dict[str, Any] | None, content_hash: str) -> dict[str, str]:
        """内容哈希 + facet 提供的领域身份。"""
        out: dict[str, str] = {"contentHash": content_hash}
        if model is None:
            return out
        for fid in reversed(self.effective_facets(type_id)):
            facet_model = model.get("facets", {}).get(fid)
            if facet_model is not None:
                out.update(facet_identity(self._facets[fid], facet_model))
        return out

    # ---- 合并 ----

    def mergeable_facets(self, type_id: str) -> tuple[str, ...]:
        """生效 facet 中声明了 merge + serialize 的 facet（按生效顺序）。"""
        return tuple(fid for fid in self.effective_facets(type_id) if is_mergeable(self._facets[fid]))

    def merge_auto(self, type_id: str, base: bytes, ours: bytes, theirs: bytes) -> AutoMergeResult | None:
        """auto 策略：用第一个可合并的生效 facet 做三路合并；没有可合并 facet 时返回 None。"""
        for fid in self.mergeable_facets(type_id):
            facet = self._facets[fid]
            result = facet.merge(base, ours, theirs)
            if result is None:
                continue
            if not result.ok:
                return AutoMergeResult(facet=fid, ok=False, conflicts=tuple(result.conflicts))
            return AutoMergeResult(facet=fid, ok=True, data=facet.serialize(result.model))
        return None

    @staticmethod
    def _content_diff(
        type_id: str,
        before: dict[str, Any] | None,
        after: dict[str, Any] | None,
        effective: tuple[str, ...],
        degraded: list[str],
    ) -> dict[str, Any]:
        h_before = canonical_hash(before) if before is not None else None
        h_after = canonical_hash(after) if after is not None else None
        changes: list[dict[str, Any]] = []
        if h_before != h_after:
            changes.append({"kind": "content.changed", "before": h_before, "after": h_after})
        return {
            "strategy": "content",
            "type": type_id,
            "facets": [],
            "degraded_facets": degraded or list(effective),
            "changes": changes,
            "summary": {"total": len(changes)},
        }


def default_registry() -> TypeRegistry:
    """内置 facet 与五个基础类型族（Text / StructuredDoc / Image / TimeBasedMedia / Dataset），
    另加载 entry point 插件（zcwt.facets / zcwt.types）。"""
    registry = TypeRegistry()
    for facet in builtin_facets():
        registry.register_facet(facet)
    for name, obj in load_entry_points("zcwt.facets"):
        facet = materialize(obj)
        if not (callable(getattr(facet, "extract", None)) and callable(getattr(facet, "diff", None))):
            raise RegistryError(f"插件 facet zcwt.facets:{name} 不符合 Facet 协议")
        registry.register_facet(facet)

    registry.register_type(TypeDescriptor(id="asset", mode="snapshot", merge="manual", identity=("contentHash",)))
    registry.register_type(
        TypeDescriptor(id="text", parent="asset", mode="recipe", facets=("text",), merge="auto")
    )
    registry.register_type(TypeDescriptor(id="structured-doc", parent="text", facets=("structure",)))
    registry.register_type(
        TypeDescriptor(id="paper", parent="structured-doc", facets=("citation",), identity=("domainId",))
    )
    registry.register_type(TypeDescriptor(id="binary", parent="asset", mode="snapshot", merge="lock"))
    registry.register_type(
        TypeDescriptor(
            id="time-based",
            parent="binary",
            mode="hybrid",
            facets=("timeline",),
            merge="auto",
        )
    )
    registry.register_type(TypeDescriptor(id="audio", parent="time-based"))
    registry.register_type(TypeDescriptor(id="video", parent="time-based"))
    registry.register_type(TypeDescriptor(id="image", parent="binary", merge="manual"))
    registry.register_type(
        TypeDescriptor(id="dataset", parent="asset", mode="recipe", facets=("dataset",), merge="auto")
    )

    for name, obj in load_entry_points("zcwt.types"):
        descs = list(obj) if isinstance(obj, (list, tuple)) else [obj]
        for desc in descs:
            if not isinstance(desc, TypeDescriptor):
                raise RegistryError(f"插件类型 zcwt.types:{name} 不是 TypeDescriptor：{desc!r}")
            registry.register_type(desc)
    return registry
