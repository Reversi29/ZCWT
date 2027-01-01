# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""重放内核注册表：按显式 id、环境变量或配方线索选择重放内核。

选择优先级：
1. 调用方显式传入的 kernel_id；
2. 环境变量 ZCWT_KERNEL；
3. 配方节点 meta.source 命中的内核（如 freecad）；
4. 默认内核（能覆盖配方全部算子时）；
5. 唯一能覆盖配方全部算子的内核；
6. 兜底回到默认内核（不认识的算子由重放引擎标记 degraded / unresolved）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from zcwt.sdk.plugins import load_entry_points, materialize
from zcwt.core.repo import RepoError
from zcwt.drivers.cylinder import CylinderKernel
from zcwt.drivers.freecad import FreeCADKernel
from zcwt.sdk.kernel import Kernel

KERNEL_ENV = "ZCWT_KERNEL"


class KernelRegistryError(RepoError):
    """无法确定或构造重放内核。"""


@dataclass(frozen=True)
class KernelEntry:
    id: str
    factory: Callable[[], Kernel]
    source: str | None = None


def _node_sources(recipe: dict[str, Any]) -> set[str]:
    sources: set[str] = set()
    for node in recipe.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        meta = node.get("meta")
        if isinstance(meta, dict):
            source = meta.get("source")
            if isinstance(source, str) and source:
                sources.add(source)
    return sources


def _node_ops(recipe: dict[str, Any]) -> set[str]:
    ops: set[str] = set()
    for node in recipe.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        op = node.get("op")
        if isinstance(op, str) and op:
            ops.add(op)
    return ops


class KernelRegistry:
    """内核 id → 工厂 的注册表。"""

    def __init__(self) -> None:
        self._entries: dict[str, KernelEntry] = {}
        self._default: str | None = None

    def register(
        self,
        id: str,
        factory: Callable[[], Kernel],
        *,
        source: str | None = None,
        default: bool = False,
    ) -> None:
        if not isinstance(id, str) or not id.strip():
            raise KernelRegistryError(f"内核 id 不合法：{id!r}")
        if id in self._entries:
            raise KernelRegistryError(f"内核已注册：{id}")
        if not callable(factory):
            raise KernelRegistryError(f"内核工厂必须可调用：{id}")
        self._entries[id] = KernelEntry(id=id, factory=factory, source=source)
        if default:
            if self._default is not None:
                raise KernelRegistryError(f"已有默认内核：{self._default}")
            self._default = id

    def ids(self) -> tuple[str, ...]:
        return tuple(self._entries)

    def has(self, id: str) -> bool:
        return id in self._entries

    def entries(self) -> tuple[KernelEntry, ...]:
        return tuple(self._entries.values())

    def create(self, id: str) -> Kernel:
        entry = self._entries.get(id)
        if entry is None:
            available = ", ".join(self.ids()) or "（无）"
            raise KernelRegistryError(f"未知内核：{id}（可用：{available}）")
        return entry.factory()

    def default(self) -> Kernel:
        if self._default is None:
            raise KernelRegistryError("没有默认内核")
        return self.create(self._default)

    def resolve(self, recipe: dict[str, Any] | None = None, kernel_id: str | None = None) -> Kernel:
        """按优先级为配方选择重放内核。"""
        chosen = kernel_id or os.environ.get(KERNEL_ENV, "").strip()
        if chosen:
            return self.create(chosen)
        if recipe is None:
            return self.default()

        sources = _node_sources(recipe)
        matched = [e.id for e in self._entries.values() if e.source and e.source in sources]
        if len(matched) == 1:
            return self.create(matched[0])
        if len(matched) > 1:
            raise KernelRegistryError(
                f"配方来源 {sorted(sources)} 对应多个内核（{', '.join(matched)}），请设置 {KERNEL_ENV} 指定"
            )

        ops = _node_ops(recipe)
        if not ops:
            return self.default()
        if self._default is not None and all(self.create(self._default).supports(op) for op in ops):
            return self.create(self._default)
        candidates = [
            e.id for e in self._entries.values() if all(self.create(e.id).supports(op) for op in ops)
        ]
        if len(candidates) == 1:
            return self.create(candidates[0])
        if candidates:
            raise KernelRegistryError(
                f"配方算子 {sorted(ops)} 可由多个内核重放（{', '.join(candidates)}），请设置 {KERNEL_ENV} 指定"
            )
        return self.default()


def _plugin_kernels() -> list[tuple[str, Kernel]]:
    """entry point 组 zcwt.kernels 的内核；不符合 Kernel 协议的插件直接报错。"""
    out: list[tuple[str, Kernel]] = []
    for name, obj in load_entry_points("zcwt.kernels"):
        kernel = materialize(obj)
        if not (callable(getattr(kernel, "supports", None)) and callable(getattr(kernel, "execute", None))):
            raise KernelRegistryError(f"插件内核 zcwt.kernels:{name} 不符合 Kernel 协议")
        out.append((name, kernel))
    return out


def default_kernels() -> KernelRegistry:
    """内置内核：cylinder（默认演示内核）、freecad（来源标记 freecad），外加 entry point 插件。"""
    registry = KernelRegistry()
    registry.register("cylinder", CylinderKernel, default=True)
    registry.register("freecad", FreeCADKernel, source="freecad")
    for name, kernel in _plugin_kernels():
        registry.register(name, lambda k=kernel: k, source=getattr(kernel, "source", None))
    return registry


def kernel_for(recipe: dict[str, Any] | None = None, kernel_id: str | None = None) -> Kernel:
    """用内置注册表为配方选择重放内核。"""
    return default_kernels().resolve(recipe, kernel_id=kernel_id)
