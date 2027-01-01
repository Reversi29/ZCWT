# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""citation facet：识别 pandoc 风格引用 [@key]，做引用图边增删。

文本里没有任何引用时返回 None。
"""

from __future__ import annotations

import re
from typing import Any

_CITE_RE = re.compile(r"\[@([A-Za-z0-9_:.\-]+)\]")


class CitationFacet:
    id = "citation"

    def extract(self, data: bytes) -> dict[str, Any] | None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        keys = sorted(set(_CITE_RE.findall(text)))
        if not keys:
            return None
        return {"citations": keys}

    def diff(self, before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
        old = set(before["citations"])
        new = set(after["citations"])
        changes: list[dict[str, Any]] = []
        for key in sorted(new - old):
            changes.append({"kind": "citation.added", "key": key})
        for key in sorted(old - new):
            changes.append({"kind": "citation.removed", "key": key})
        return changes
