# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""dataset facet：CSV 表格，schema 与行级 diff。"""

from __future__ import annotations

import csv
import difflib
import io
from typing import Any

from zcwt.facets.sequence import merge_sequences
from zcwt.sdk.facet import FacetMerge


class DatasetFacet:
    id = "dataset"

    def extract(self, data: bytes) -> dict[str, Any] | None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        try:
            rows = [row for row in csv.reader(io.StringIO(text)) if row]
        except csv.Error:
            return None
        if len(rows) < 2 or len(rows[0]) < 2:
            return None
        header, body = rows[0], rows[1:]
        if any(len(row) != len(header) for row in body):
            return None
        return {"schema": header, "rows": body}

    def diff(self, before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
        changes: list[dict[str, Any]] = []
        if before["schema"] != after["schema"]:
            changes.append({"kind": "schema.changed", "before": before["schema"], "after": after["schema"]})

        a_rows = ["\x1f".join(row) for row in before["rows"]]
        b_rows = ["\x1f".join(row) for row in after["rows"]]
        matcher = difflib.SequenceMatcher(a=a_rows, b=b_rows)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag == "equal":
                continue
            if tag in ("replace", "delete"):
                for idx in range(i1, i2):
                    changes.append({"kind": "row.removed", "row": idx + 1, "data": before["rows"][idx]})
            if tag in ("replace", "insert"):
                for idx in range(j1, j2):
                    changes.append({"kind": "row.added", "row": idx + 1, "data": after["rows"][idx]})
        return changes

    def merge(self, base: bytes, ours: bytes, theirs: bytes) -> FacetMerge | None:
        models = [self.extract(data) for data in (base, ours, theirs)]
        if any(m is None for m in models):
            return FacetMerge(
                ok=False,
                conflicts=(
                    {
                        "kind": "dataset.base-missing",
                        "message": "三版内容中至少一版无法解析为 dataset 语义模型（基线缺失或格式不合法），无法自动合并",
                    },
                ),
            )
        return merge_dataset(*models)  # type: ignore[arg-type]

    def serialize(self, model: dict[str, Any]) -> bytes:
        return serialize_dataset(model)


def merge_dataset(base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any]) -> FacetMerge:
    """dataset 三路合并。

    - schema：三路归并；两侧改成不同 schema → schema.conflict；
      一侧改 schema、另一侧又改了行数据 → schema.conflict（列含义可能已变，无法自动合并）；
    - rows：按行序列三路合并（行即元素）；重叠且结果不同 → row.conflict；
    - 合并后每行列数必须与 schema 一致，否则 dataset.invalid。
    """
    sb, so, st = base["schema"], ours["schema"], theirs["schema"]
    if so == st:
        schema = so
    elif so == sb:
        schema = st
    elif st == sb:
        schema = so
    else:
        return FacetMerge(
            ok=False,
            conflicts=({"kind": "schema.conflict", "base": sb, "ours": so, "theirs": st},),
        )

    ours_rows_changed = ours["rows"] != base["rows"]
    theirs_rows_changed = theirs["rows"] != base["rows"]
    if schema != sb:
        # 只有一侧改了 schema
        if so != sb and theirs_rows_changed:
            return FacetMerge(
                ok=False,
                conflicts=(
                    {
                        "kind": "schema.conflict",
                        "reason": "ours 改了 schema，theirs 改了行数据",
                        "base": sb,
                        "ours": so,
                        "theirs": st,
                    },
                ),
            )
        if st != sb and ours_rows_changed:
            return FacetMerge(
                ok=False,
                conflicts=(
                    {
                        "kind": "schema.conflict",
                        "reason": "theirs 改了 schema，ours 改了行数据",
                        "base": sb,
                        "ours": so,
                        "theirs": st,
                    },
                ),
            )
        rows = ours["rows"] if so != sb else theirs["rows"]
    else:
        # 行是列表（不可哈希），转成元组做序列比较
        merged = merge_sequences(
            [tuple(r) for r in base["rows"]],
            [tuple(r) for r in ours["rows"]],
            [tuple(r) for r in theirs["rows"]],
        )
        if not merged.ok:
            conflicts = tuple(
                {
                    "kind": "row.conflict",
                    "row": c["start"] + 1,
                    "base": [list(r) for r in c["base"]],
                    "ours": [list(r) for r in c["ours"]],
                    "theirs": [list(r) for r in c["theirs"]],
                }
                for c in merged.conflicts
            )
            return FacetMerge(ok=False, conflicts=conflicts)
        rows = [list(r) for r in (merged.merged or [])]

    width = len(schema)
    for idx, row in enumerate(rows):
        if len(row) != width:
            return FacetMerge(
                ok=False,
                conflicts=(
                    {
                        "kind": "dataset.invalid",
                        "reason": f"第 {idx + 1} 行有 {len(row)} 列，schema 有 {width} 列",
                    },
                ),
            )
    return FacetMerge(ok=True, model={"schema": list(schema), "rows": [list(r) for r in rows]})


def serialize_dataset(model: dict[str, Any]) -> bytes:
    """把 dataset 模型写回 CSV（UTF-8，\\n 换行，标准最小引号规则）。"""
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(model["schema"])
    writer.writerows(model["rows"])
    return buf.getvalue().encode("utf-8")
