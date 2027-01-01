# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""审阅：对一个资产的两个版本之间发起审阅请求，评论并给出批准 / 驳回决定。

审阅状态保存在本地 .zcwt/reviews.json（与锁一样属于协调状态，不入库）。
指定协调服务（`Repo(coord=...)` / `--coord` / `ZCWT_COORD_REMOTE`）时，审阅表由服务端持有，
多台机器共享同一份审阅；见 coord.py。
动作权限由 Policy 判定：
- review.open    contributor 及以上
- review.comment contributor 及以上
- review.decide  maintainer 及以上（且审阅人不得是发起人；单用户本地模式除外）
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from zcwt.core.cas import _atomic_write
from zcwt.core.permissions import Policy

VERDICTS = ("approved", "rejected")


class ReviewError(RuntimeError):
    """审阅操作失败。"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class Comment:
    author: str
    body: str
    created: str


@dataclass(frozen=True)
class Review:
    id: str
    asset: str
    rev_from: str
    rev_to: str
    title: str
    author: str
    status: str = "open"  # open | approved | rejected
    created: str = ""
    comments: tuple[Comment, ...] = ()
    decided_by: str = ""
    decision_note: str = ""
    decided_at: str = ""

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "asset": self.asset,
            "from": self.rev_from,
            "to": self.rev_to,
            "title": self.title,
            "author": self.author,
            "status": self.status,
            "created": self.created,
            "comments": [
                {"author": c.author, "body": c.body, "created": c.created} for c in self.comments
            ],
            "decided_by": self.decided_by,
            "decision_note": self.decision_note,
            "decided_at": self.decided_at,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Review":
        comments = tuple(
            Comment(
                author=str(c.get("author", "")),
                body=str(c.get("body", "")),
                created=str(c.get("created", "")),
            )
            for c in raw.get("comments", [])
            if isinstance(c, dict)
        )
        return cls(
            id=str(raw["id"]),
            asset=str(raw["asset"]),
            rev_from=str(raw.get("from", "")),
            rev_to=str(raw.get("to", "")),
            title=str(raw.get("title", "")),
            author=str(raw.get("author", "")),
            status=str(raw.get("status", "open")),
            created=str(raw.get("created", "")),
            comments=comments,
            decided_by=str(raw.get("decided_by", "")),
            decision_note=str(raw.get("decision_note", "")),
            decided_at=str(raw.get("decided_at", "")),
        )


class ReviewManager:
    """本地审阅表（JSON 文件）。"""

    def __init__(self, path: str | Path, policy: Policy | None = None) -> None:
        self.path = Path(path)
        self.policy = policy

    # ---- 存储 ----

    def _load(self) -> dict[str, dict]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        raw = data.get("reviews") if isinstance(data, dict) else None
        return raw if isinstance(raw, dict) else {}

    def _save(self, reviews: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "reviews": dict(sorted(reviews.items()))}
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        _atomic_write(self.path, text.encode("utf-8"))

    @staticmethod
    def _next_id(reviews: dict[str, dict]) -> str:
        nums = [int(k[2:]) for k in reviews if k.startswith("r-") and k[2:].isdigit()]
        return f"r-{(max(nums, default=0) + 1):04d}"

    def _require(self, actor: str, action: str) -> None:
        if self.policy is not None:
            self.policy.require(actor, action)

    def _single_user(self) -> bool:
        return self.policy is None or not self.policy.exists()

    # ---- 操作 ----

    def open(
        self,
        actor: str,
        asset: str,
        rev_from: str = "HEAD~1",
        rev_to: str = "HEAD",
        title: str = "",
    ) -> Review:
        self._require(actor, "review.open")
        if not asset or not rev_from or not rev_to:
            raise ReviewError("发起审阅需要 asset、from、to")
        reviews = self._load()
        rid = self._next_id(reviews)
        review = Review(
            id=rid,
            asset=asset,
            rev_from=rev_from,
            rev_to=rev_to,
            title=title,
            author=actor,
            created=_now(),
        )
        reviews[rid] = review.to_dict()
        self._save(reviews)
        return review

    def comment(self, actor: str, review_id: str, body: str) -> Review:
        self._require(actor, "review.comment")
        if not body.strip():
            raise ReviewError("评论内容不能为空")
        reviews = self._load()
        raw = reviews.get(review_id)
        if raw is None:
            raise ReviewError(f"审阅 {review_id} 不存在")
        review = Review.from_dict(raw)
        if review.status != "open":
            raise ReviewError(f"审阅 {review_id} 已结束（{review.status}），不能再评论")
        updated = Review(
            **{
                **review.__dict__,
                "comments": review.comments + (Comment(actor, body, _now()),),
            }
        )
        reviews[review_id] = updated.to_dict()
        self._save(reviews)
        return updated

    def decide(self, actor: str, review_id: str, verdict: str, note: str = "") -> Review:
        if verdict not in VERDICTS:
            raise ReviewError(f"未知结论：{verdict!r}（应为 approved 或 rejected）")
        self._require(actor, "review.decide")
        reviews = self._load()
        raw = reviews.get(review_id)
        if raw is None:
            raise ReviewError(f"审阅 {review_id} 不存在")
        review = Review.from_dict(raw)
        if review.status != "open":
            raise ReviewError(f"审阅 {review_id} 已结束（{review.status}）")
        if actor == review.author and not self._single_user():
            raise ReviewError("审阅人不能是发起人本人")
        updated = Review(
            **{
                **review.__dict__,
                "status": verdict,
                "decided_by": actor,
                "decision_note": note,
                "decided_at": _now(),
            }
        )
        reviews[review_id] = updated.to_dict()
        self._save(reviews)
        return updated

    def get(self, review_id: str) -> Review:
        raw = self._load().get(review_id)
        if raw is None:
            raise ReviewError(f"审阅 {review_id} 不存在")
        return Review.from_dict(raw)

    def list(self, status: str | None = None) -> list[Review]:
        out = [Review.from_dict(raw) for raw in self._load().values()]
        if status:
            out = [r for r in out if r.status == status]
        return out
