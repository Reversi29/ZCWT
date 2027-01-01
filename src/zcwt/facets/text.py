# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""text facet：任何 UTF-8 文本都适用，字符/行级 diff。"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Any

from zcwt.facets.sequence import merge_sequences
from zcwt.sdk.facet import FacetMerge


class TextFacet:
    id = "text"

    def extract(self, data: bytes) -> str | None:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            return None

    def diff(self, before: str, after: str) -> list[dict[str, Any]] | None:
        if before == after:
            return []
        a_lines = before.splitlines()
        b_lines = after.splitlines()
        changes: list[dict[str, Any]] = []
        matcher = difflib.SequenceMatcher(a=a_lines, b=b_lines)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            if tag in ("replace", "delete"):
                for idx in range(i1, i2):
                    changes.append({"kind": "text.line.removed", "line": idx + 1, "text": a_lines[idx]})
            if tag in ("replace", "insert"):
                for idx in range(j1, j2):
                    changes.append({"kind": "text.line.added", "line": idx + 1, "text": b_lines[idx]})
        return changes

    def merge(self, base: bytes, ours: bytes, theirs: bytes) -> FacetMerge | None:
        try:
            base_text, ours_text, theirs_text = (d.decode("utf-8") for d in (base, ours, theirs))
        except UnicodeDecodeError:
            return FacetMerge(
                ok=False,
                conflicts=({"kind": "text.invalid", "message": "内容不是合法 UTF-8，无法自动合并"},),
            )
        result = merge_text(base_text, ours_text, theirs_text)
        if not result.ok:
            return FacetMerge(ok=False, conflicts=result.conflicts)
        return FacetMerge(ok=True, model=result.text)

    def serialize(self, model: str) -> bytes:
        return model.encode("utf-8")


@dataclass(frozen=True)
class TextMerge:
    ok: bool
    text: str | None = None
    conflicts: tuple[dict[str, Any], ...] = ()


def merge_text(base: str, ours: str, theirs: str) -> TextMerge:
    """行级三路合并（保留行尾换行）。

    - 只有一侧改动的行区间：取该侧；
    - 两侧改动同一区间且结果相同：取一次；
    - 两侧改动同一区间且结果不同：冲突，记录 base / ours / theirs 片段。
    """
    result = merge_sequences(
        base.splitlines(keepends=True),
        ours.splitlines(keepends=True),
        theirs.splitlines(keepends=True),
    )
    if result.ok:
        return TextMerge(ok=True, text="".join(result.merged or []))
    conflicts = tuple(
        {
            "kind": "text.conflict",
            "line": c["start"] + 1,
            "base": "".join(c["base"]),
            "ours": "".join(c["ours"]),
            "theirs": "".join(c["theirs"]),
        }
        for c in result.conflicts
    )
    return TextMerge(ok=False, text=None, conflicts=conflicts)
