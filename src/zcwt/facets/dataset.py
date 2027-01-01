# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""dataset facet：CSV 表格，schema 与行级 diff。"""

from __future__ import annotations

import csv
import difflib
import io
from typing import Any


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
