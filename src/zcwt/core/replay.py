# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""重放引擎：按配方重建结果并计算 rebuild_hash。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any

from zcwt.ir.validate import ValidationError, validate_document
from zcwt.sdk.kernel import Kernel


@dataclass(frozen=True)
class ReplayResult:
    ok: bool
    rebuild_hash: str
    snapshot: bytes
    degraded: tuple[str, ...] = ()
    unresolved: tuple[str, ...] = ()


def rebuild_hash(snapshot: bytes) -> str:
    """结果字节串的哈希，形如 sha256:<hex>。"""
    return "sha256:" + hashlib.sha256(snapshot).hexdigest()


def replay(doc: dict[str, Any], kernel: Kernel) -> ReplayResult:
    """执行配方。

    - 内核不支持的算子：跳过，节点 id 记入 degraded；
    - 带 refs 的已执行节点：演示内核不做拓扑重绑定，记入 unresolved，ok=False。
    """
    errors = validate_document(doc)
    if errors:
        raise ValidationError(errors)

    degraded = tuple(n["id"] for n in doc["nodes"] if not kernel.supports(n["op"]))
    if getattr(kernel, "rebind_refs", False):
        # 内核自行按 refs.hint 重绑定；绑定失败会在 execute 时抛错
        unresolved: tuple[str, ...] = ()
    else:
        unresolved = tuple(n["id"] for n in doc["nodes"] if kernel.supports(n["op"]) and n.get("refs"))

    snapshot = kernel.execute(doc)
    return ReplayResult(
        ok=not unresolved,
        rebuild_hash=rebuild_hash(snapshot),
        snapshot=snapshot,
        degraded=degraded,
        unresolved=unresolved,
    )
