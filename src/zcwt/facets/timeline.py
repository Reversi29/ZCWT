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

from zcwt.sdk.facet import FacetMerge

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

    def merge(self, base: bytes, ours: bytes, theirs: bytes) -> FacetMerge | None:
        models = [self.extract(data) for data in (base, ours, theirs)]
        if any(m is None for m in models):
            return FacetMerge(
                ok=False,
                conflicts=(
                    {
                        "kind": "timeline.base-missing",
                        "message": "三版内容中至少一版无法解析为 timeline 语义模型（基线缺失或格式不合法），无法自动合并",
                    },
                ),
            )
        return merge_timeline(*models)  # type: ignore[arg-type]

    def serialize(self, model: dict[str, Any]) -> bytes:
        return serialize_timeline(model)


# ---- 三路合并 ----

_MISSING = object()
_TRACK = "__track__"


def _eq(a: Any, b: Any) -> bool:
    if a is _MISSING or b is _MISSING:
        return a is b
    return a == b


def _jsonable(value: Any) -> Any:
    return None if value is _MISSING else value


def _three(base: Any, ours: Any, theirs: Any) -> tuple[bool, Any]:
    if _eq(ours, theirs):
        return True, ours
    if _eq(ours, base):
        return True, theirs
    if _eq(theirs, base):
        return True, ours
    return False, None


def _locate(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """clip id → 记录（含所在轨道 __track__）。"""
    out: dict[str, dict[str, Any]] = {}
    for track in doc["tracks"]:
        for clip in track["clips"]:
            rec = dict(clip)
            rec[_TRACK] = track["name"]
            out[clip["id"]] = rec
    return out


def _show(rec: dict[str, Any] | None) -> dict[str, Any] | None:
    if rec is None:
        return None
    return {"track": rec[_TRACK], **{k: v for k, v in rec.items() if k != _TRACK}}


def _merge_record(
    rid: str,
    base: dict[str, Any],
    ours: dict[str, Any],
    theirs: dict[str, Any],
    *,
    kind: str,
    key_name: str,
) -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]]]:
    """记录（clip / 轨道元数据）逐字段三路归并；冲突 kind 为 clip.conflict / track.conflict。"""
    conflicts: list[dict[str, Any]] = []
    merged: dict[str, Any] = {}
    for key in dict.fromkeys([*base, *ours, *theirs]):
        if key == key_name:
            merged[key] = base.get(key, ours.get(key, theirs.get(key)))
            continue
        b = base.get(key, _MISSING)
        o = ours.get(key, _MISSING)
        t = theirs.get(key, _MISSING)
        ok, value = _three(b, o, t)
        if not ok:
            conflicts.append(
                {
                    "kind": kind,
                    key_name: rid,
                    "field": key,
                    "base": _jsonable(b),
                    "ours": _jsonable(o),
                    "theirs": _jsonable(t),
                }
            )
            continue
        if value is not _MISSING:
            merged[key] = value
    if conflicts:
        return False, None, conflicts
    return True, merged, []


def merge_timeline(base: dict[str, Any], ours: dict[str, Any], theirs: dict[str, Any]) -> FacetMerge:
    """时间线三路合并。

    - clip 以 id 对齐，逐字段归并（所在轨道视为 clip 的 __track__ 字段）；
    - 轨道以 name 对齐，元数据逐字段归并；一侧删轨道、另一侧改该轨道里的 clip → track.modify-delete；
    - 文档级其他键（如 fps）三路归并；
    - 合并后每个 clip 的轨道必须存在，否则 timeline.invalid。
    """
    conflicts: list[dict[str, Any]] = []

    # 文档级键
    merged_doc: dict[str, Any] = {}
    for key in dict.fromkeys([*base, *ours, *theirs]):
        if key == "tracks":
            continue
        b = base.get(key, _MISSING)
        o = ours.get(key, _MISSING)
        t = theirs.get(key, _MISSING)
        ok, value = _three(b, o, t)
        if not ok:
            conflicts.append(
                {
                    "kind": "timeline.conflict",
                    "field": key,
                    "base": _jsonable(b),
                    "ours": _jsonable(o),
                    "theirs": _jsonable(t),
                }
            )
        elif value is not _MISSING:
            merged_doc[key] = value

    # clip 级
    b_loc, o_loc, t_loc = _locate(base), _locate(ours), _locate(theirs)
    merged_clips: dict[str, dict[str, Any]] = {}
    for cid in dict.fromkeys([*b_loc, *o_loc, *t_loc]):
        in_b, in_o, in_t = cid in b_loc, cid in o_loc, cid in t_loc
        b, o, t = b_loc.get(cid), o_loc.get(cid), t_loc.get(cid)
        if in_b and in_o and in_t:
            ok, rec, sub = _merge_record(cid, b, o, t, kind="clip.conflict", key_name="clip")  # type: ignore[arg-type]
            if ok:
                merged_clips[cid] = rec  # type: ignore[assignment]
            else:
                conflicts.extend(sub)
        elif in_b and not in_o and not in_t:
            continue  # 两侧都删
        elif in_b and not in_o and in_t:
            if _eq(t, b):
                continue
            conflicts.append(
                {
                    "kind": "clip.modify-delete",
                    "clip": cid,
                    "deleted_by": "ours",
                    "modified_by": "theirs",
                    "base": _show(b),
                    "theirs": _show(t),
                }
            )
        elif in_b and in_o and not in_t:
            if _eq(o, b):
                continue
            conflicts.append(
                {
                    "kind": "clip.modify-delete",
                    "clip": cid,
                    "deleted_by": "theirs",
                    "modified_by": "ours",
                    "base": _show(b),
                    "ours": _show(o),
                }
            )
        elif not in_b and in_o and not in_t:
            merged_clips[cid] = o  # type: ignore[assignment]
        elif not in_b and not in_o and in_t:
            merged_clips[cid] = t  # type: ignore[assignment]
        else:  # 两侧新增同一 id
            if _eq(o, t):
                merged_clips[cid] = o  # type: ignore[assignment]
            else:
                conflicts.append(
                    {"kind": "clip.add-add", "clip": cid, "ours": _show(o), "theirs": _show(t)}
                )

    # 轨道级
    b_tracks = {tr["name"]: tr for tr in base["tracks"]}
    o_tracks = {tr["name"]: tr for tr in ours["tracks"]}
    t_tracks = {tr["name"]: tr for tr in theirs["tracks"]}
    merged_track_meta: dict[str, dict[str, Any]] = {}
    for name in dict.fromkeys([*b_tracks, *o_tracks, *t_tracks]):
        in_b, in_o, in_t = name in b_tracks, name in o_tracks, name in t_tracks
        b = b_tracks.get(name)
        o = o_tracks.get(name)
        t = t_tracks.get(name)
        if in_b and not in_o and not in_t:
            continue  # 两侧都删轨道
        if in_b and not in_o and in_t:
            if _same_track_clips(b or {}, t or {}):
                continue
            conflicts.append(
                {
                    "kind": "track.modify-delete",
                    "track": name,
                    "deleted_by": "ours",
                    "modified_by": "theirs",
                }
            )
            continue
        if in_b and in_o and not in_t:
            if _same_track_clips(b or {}, o or {}):
                continue
            conflicts.append(
                {
                    "kind": "track.modify-delete",
                    "track": name,
                    "deleted_by": "theirs",
                    "modified_by": "ours",
                }
            )
            continue
        base_meta = _track_meta(b) if in_b else {}
        ok, meta, sub = _merge_record(
            name, base_meta, _track_meta(o), _track_meta(t), kind="track.conflict", key_name="name"
        )
        if ok:
            merged_track_meta[name] = meta  # type: ignore[assignment]
        else:
            conflicts.extend(sub)

    # clip 的轨道必须存在
    missing = sorted(
        {f"{cid}→{rec[_TRACK]}" for cid, rec in merged_clips.items() if rec[_TRACK] not in merged_track_meta}
    )
    if missing:
        conflicts.append(
            {"kind": "timeline.invalid", "reason": "clip 引用了不存在或已删除的轨道", "clips": missing}
        )

    if conflicts:
        return FacetMerge(ok=False, conflicts=tuple(conflicts))

    # 轨道顺序：base 顺序 → ours 新增 → theirs 新增；clip 顺序：base → ours → theirs（按轨道内出现顺序）
    order: list[str] = []
    for name in b_tracks:
        if name in merged_track_meta:
            order.append(name)
    for name in o_tracks:
        if name not in b_tracks and name in merged_track_meta:
            order.append(name)
    for name in t_tracks:
        if name not in b_tracks and name not in o_tracks and name in merged_track_meta:
            order.append(name)

    tracks_out: list[dict[str, Any]] = []
    for name in order:
        ordered_ids: list[str] = []
        seen: set[str] = set()
        for src in (b_tracks.get(name), o_tracks.get(name), t_tracks.get(name)):
            if not src:
                continue
            for clip in src["clips"]:
                cid = clip["id"]
                if cid in merged_clips and merged_clips[cid][_TRACK] == name and cid not in seen:
                    seen.add(cid)
                    ordered_ids.append(cid)
        for cid, rec in merged_clips.items():
            if rec[_TRACK] == name and cid not in seen:
                seen.add(cid)
                ordered_ids.append(cid)
        clips_out = [{k: v for k, v in merged_clips[cid].items() if k != _TRACK} for cid in ordered_ids]
        track = dict(merged_track_meta[name])
        track["name"] = name
        track["clips"] = clips_out
        tracks_out.append(track)

    doc: dict[str, Any] = {"tracks": tracks_out, **merged_doc}
    if not _valid(doc):
        return FacetMerge(
            ok=False,
            conflicts=({"kind": "timeline.invalid", "reason": "合并结果不符合时间线结构"},),
        )
    return FacetMerge(ok=True, model=doc)


def _track_meta(track: dict[str, Any] | None) -> dict[str, Any]:
    if track is None:
        return {}
    return {k: v for k, v in track.items() if k != "clips"}


def _same_track_clips(base_track: dict[str, Any], other_track: dict[str, Any]) -> bool:
    """轨道内的 clip 集合与内容是否与 base 完全一致（忽略顺序）。"""
    b = {c["id"]: c for c in base_track.get("clips", [])}
    o = {c["id"]: c for c in other_track.get("clips", [])}
    return b == o


def serialize_timeline(model: dict[str, Any]) -> bytes:
    """把时间线模型写回 JSON（UTF-8，两空格缩进，末尾换行）。"""
    return (json.dumps(model, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
