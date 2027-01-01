# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""facet 接口：资产的一个语义面（文本、结构、时间线……）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class FacetMerge:
    """facet 三路合并结果：ok=True 时 model 为合并后的语义模型。"""

    ok: bool
    model: Any = None
    conflicts: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class AutoMergeResult:
    """按类型生效 facet 做三路合并的结果：ok=True 时 data 为合并后写回的字节。"""

    facet: str
    ok: bool
    data: bytes | None = None
    conflicts: tuple[dict[str, Any], ...] = ()


@runtime_checkable
class Facet(Protocol):
    """一个语义面。"""

    id: str

    def extract(self, data: bytes) -> Any | None:
        """从原始字节提取该面的语义模型；不适用时返回 None。"""
        ...

    def diff(self, before: Any, after: Any) -> list[dict[str, Any]] | None:
        """返回变更列表；无法比较时返回 None（交给下一级回退）。"""
        ...


@runtime_checkable
class MergeableFacet(Facet, Protocol):
    """可选能力：可做三路合并的 facet。

    merge 接收三版原始字节，返回 FacetMerge（model 为合并后的语义模型）；
    返回 None 表示该面不适用，交给下一个可合并 facet。
    serialize 把合并后的模型写回字节。
    """

    def merge(self, base: bytes, ours: bytes, theirs: bytes) -> FacetMerge | None:
        ...

    def serialize(self, model: Any) -> bytes:
        ...


def is_mergeable(facet: Any) -> bool:
    """facet 是否声明了 merge + serialize 能力。"""
    return callable(getattr(facet, "merge", None)) and callable(getattr(facet, "serialize", None))


def facet_identity(facet: Any, model: Any) -> dict[str, str]:
    """若 facet 提供 identity(model)，返回其领域身份；否则返回空字典。"""
    fn = getattr(facet, "identity", None)
    if fn is None or model is None:
        return {}
    result = fn(model)
    return dict(result) if result else {}
