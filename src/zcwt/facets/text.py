# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""text facet：任何 UTF-8 文本都适用，字符/行级 diff。"""

from __future__ import annotations

import difflib
from typing import Any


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
