# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""序列（文本行、表格行……）的三路合并：两侧改动不同区间则合并，重叠且结果不同则冲突。"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SequenceMerge:
    ok: bool
    merged: list[Any] | None = None
    conflicts: tuple[dict[str, Any], ...] = ()


def merge_sequences(base: list[Any], ours: list[Any], theirs: list[Any]) -> SequenceMerge:
    """行/元素级三路合并。

    冲突条目：{"start": 起始下标, "end": 结束下标,
              "base": base 片段, "ours": ours 片段, "theirs": theirs 片段}。
    """
    if ours == theirs:
        return SequenceMerge(ok=True, merged=list(ours))
    if ours == base:
        return SequenceMerge(ok=True, merged=list(theirs))
    if theirs == base:
        return SequenceMerge(ok=True, merged=list(ours))

    hunks = _hunks(base, ours, "ours") + _hunks(base, theirs, "theirs")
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

    out: list[Any] = []
    conflicts: list[dict[str, Any]] = []
    pos = 0
    for c in clusters:
        out.extend(base[pos : c["start"]])
        sides = {h["side"] for h in c["hunks"]}
        if len(sides) == 1 or _same_replacement(c["hunks"]):
            out.extend(c["hunks"][0]["lines"])
        else:
            ours_h = next((h for h in c["hunks"] if h["side"] == "ours"), None)
            theirs_h = next((h for h in c["hunks"] if h["side"] == "theirs"), None)
            conflicts.append(
                {
                    "start": c["start"],
                    "end": c["end"],
                    "base": base[c["start"] : c["end"]],
                    "ours": list(ours_h["lines"]) if ours_h else [],
                    "theirs": list(theirs_h["lines"]) if theirs_h else [],
                }
            )
        pos = c["end"]
    out.extend(base[pos:])

    if conflicts:
        return SequenceMerge(ok=False, merged=None, conflicts=tuple(conflicts))
    return SequenceMerge(ok=True, merged=out)


def _hunks(base: list[Any], side: list[Any], name: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    matcher = difflib.SequenceMatcher(a=base, b=side, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        out.append({"side": name, "start": i1, "end": i2, "lines": side[j1:j2]})
    return out


def _overlaps(cluster: dict[str, Any], hunk: dict[str, Any]) -> bool:
    """两个改动是否落在同一区间：区间严格相交，或两侧在同一点插入。

    相邻不算重叠：一侧改某行、另一侧在紧邻处插入，可先后应用（改后插 / 插后改）。
    """
    cs, ce = cluster["start"], cluster["end"]
    hs, he = hunk["start"], hunk["end"]
    if hs == he and cs == ce:
        return hs == cs  # 同点插入
    return hs < ce and he > cs  # 严格相交（插入点落在区间内部）


def _same_replacement(hunks: list[dict[str, Any]]) -> bool:
    first = hunks[0]
    return all(
        h["start"] == first["start"] and h["end"] == first["end"] and h["lines"] == first["lines"]
        for h in hunks
    )
