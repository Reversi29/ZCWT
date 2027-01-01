# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""structure facet：Markdown 标题构成的章节树，章节级 diff。

文本里没有任何标题行时返回 None（不适用，交给父类型回退）。
"""

from __future__ import annotations

import re
from typing import Any

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")


class StructureFacet:
    id = "structure"

    def extract(self, data: bytes) -> dict[str, Any] | None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None

        sections: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        for line in text.splitlines():
            match = _HEADING_RE.match(line)
            if match:
                current = {"level": len(match.group(1)), "title": match.group(2).strip(), "body": []}
                sections.append(current)
            elif current is not None:
                current["body"].append(line)

        if not sections:
            return None
        return {
            "sections": [
                {"level": s["level"], "title": s["title"], "body": "\n".join(s["body"]).strip()}
                for s in sections
            ]
        }

    def diff(self, before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
        old = {(s["level"], s["title"]): s["body"] for s in before["sections"]}
        new = {(s["level"], s["title"]): s["body"] for s in after["sections"]}
        changes: list[dict[str, Any]] = []
        for key, body in new.items():
            if key not in old:
                changes.append({"kind": "section.added", "section": key[1], "level": key[0]})
            elif old[key] != body:
                changes.append({"kind": "section.changed", "section": key[1], "before": old[key], "after": body})
        for key in old:
            if key not in new:
                changes.append({"kind": "section.removed", "section": key[1], "level": key[0]})
        return changes
