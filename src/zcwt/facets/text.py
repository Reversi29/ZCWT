# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""text facet：任何 UTF-8 文本都适用，字符/行级 diff。"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Any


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
    if ours == theirs:
        return TextMerge(ok=True, text=ours)
    if ours == base:
        return TextMerge(ok=True, text=theirs)
    if theirs == base:
        return TextMerge(ok=True, text=ours)

    b_lines = base.splitlines(keepends=True)
    o_lines = ours.splitlines(keepends=True)
    t_lines = theirs.splitlines(keepends=True)

    hunks = _hunks(b_lines, o_lines, "ours") + _hunks(b_lines, t_lines, "theirs")
    hunks.sort(key=lambda h: (h["start"], h["end"], h["side"]))

    # 将重叠或相邻的改动聚类
    clusters: list[dict[str, Any]] = []
    for h in hunks:
        if clusters and _overlaps(clusters[-1], h):
            c = clusters[-1]
            c["hunks"].append(h)
            c["end"] = max(c["end"], h["end"])
        else:
            clusters.append({"start": h["start"], "end": h["end"], "hunks": [h]})

    out: list[str] = []
    conflicts: list[dict[str, Any]] = []
    pos = 0
    for c in clusters:
        out.extend(b_lines[pos : c["start"]])
        sides = {h["side"] for h in c["hunks"]}
        if len(sides) == 1 or _same_replacement(c["hunks"]):
            out.extend(c["hunks"][0]["lines"])
        else:
            ours_h = next((h for h in c["hunks"] if h["side"] == "ours"), None)
            theirs_h = next((h for h in c["hunks"] if h["side"] == "theirs"), None)
            conflicts.append(
                {
                    "kind": "text.conflict",
                    "line": c["start"] + 1,
                    "base": "".join(b_lines[c["start"] : c["end"]]),
                    "ours": "".join(ours_h["lines"]) if ours_h else "",
                    "theirs": "".join(theirs_h["lines"]) if theirs_h else "",
                }
            )
        pos = c["end"]
    out.extend(b_lines[pos:])

    if conflicts:
        return TextMerge(ok=False, text=None, conflicts=tuple(conflicts))
    return TextMerge(ok=True, text="".join(out))


def _hunks(base: list[str], side: list[str], name: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    matcher = difflib.SequenceMatcher(a=base, b=side, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        out.append({"side": name, "start": i1, "end": i2, "lines": side[j1:j2]})
    return out


def _overlaps(cluster: dict[str, Any], hunk: dict[str, Any]) -> bool:
    """区间重叠，或同点插入（零长度区间起点落在聚类范围内）。"""
    if hunk["start"] < cluster["end"]:
        return True
    if hunk["start"] == cluster["end"] and (hunk["start"] == hunk["end"] or cluster["start"] == cluster["end"]):
        return True
    return False


def _same_replacement(hunks: list[dict[str, Any]]) -> bool:
    first = hunks[0]
    return all(h["start"] == first["start"] and h["end"] == first["end"] and h["lines"] == first["lines"] for h in hunks)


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
