# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""核心资产对象。

Asset 只有三样东西：配方（recipe）、快照（snapshot）、元数据（meta）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class AssetMeta:
    """类型与身份信息。"""

    type_id: str = "asset"
    facets: tuple[str, ...] = ()
    identity: dict[str, str] = field(default_factory=dict)
    lineage: tuple[str, ...] = ()


@dataclass(frozen=True)
class Asset:
    """一个受版本控制的生产资料。

    recipe   配方 IR 文档；无法重放时为 None。
    snapshot 结果快照的内容哈希；无快照时为 None。
    """

    recipe: dict[str, Any] | None = None
    snapshot: str | None = None
    meta: AssetMeta = field(default_factory=AssetMeta)

    @property
    def mode(self) -> str:
        """按可用性推断模式：recipe / snapshot / hybrid。"""
        if self.recipe is not None and self.snapshot is not None:
            return "hybrid"
        if self.recipe is not None:
            return "recipe"
        return "snapshot"
