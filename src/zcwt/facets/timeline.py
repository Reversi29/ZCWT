# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""timeline facet：EDL / OTIO 风格的时间线 JSON，片段级 diff。

输入形如：
    {"tracks": [{"name": "V1", "clips": [{"id": "c1", "start": 0, "duration": 5, "source": "a.mov"}]}]}
结构不符时返回 None。
"""

from __future__ import annotations

import json
from typing import Any

_CLIP_FIELDS = ("start", "duration", "source")


def _valid(doc: Any) -> bool:
    if not isinstance(doc, dict) or not isinstance(doc.get("tracks"), list):
        return False
    for track in doc["tracks"]:
        if not isinstance(track, dict) or not isinstance(track.get("name"), str):
            return False
        if not isinstance(track.get("clips"), list):
            return False
        for clip in track["clips"]:
            if not isinstance(clip, dict) or not isinstance(clip.get("id"), str):
                return False
            if not all(field in clip for field in _CLIP_FIELDS):
                return False
    return True


def _flatten(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for track in doc["tracks"]:
        for clip in track["clips"]:
            out[clip["id"]] = clip
    return out


class TimelineFacet:
    id = "timeline"

    def extract(self, data: bytes) -> dict[str, Any] | None:
        try:
            doc = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return doc if _valid(doc) else None

    def diff(self, before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
        old = _flatten(before)
        new = _flatten(after)
        changes: list[dict[str, Any]] = []
        for clip_id, clip in new.items():
            if clip_id not in old:
                changes.append({"kind": "clip.added", "clip": clip_id})
                continue
            for field in _CLIP_FIELDS:
                if old[clip_id].get(field) != clip.get(field):
                    changes.append(
                        {
                            "kind": "clip.changed",
                            "clip": clip_id,
                            "field": field,
                            "before": old[clip_id].get(field),
                            "after": clip.get(field),
                        }
                    )
        for clip_id in old:
            if clip_id not in new:
                changes.append({"kind": "clip.removed", "clip": clip_id})
        return changes
