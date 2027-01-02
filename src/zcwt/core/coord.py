# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""协调层跨机共享：把锁与审阅放到共享的协调服务上。

默认情况下锁（`.zcwt/locks.json`）与审阅（`.zcwt/reviews.json`）是本地文件。
当指定协调服务（`Repo(coord=...)` / `--coord http://…` / 环境变量 `ZCWT_COORD_REMOTE`）时，
客户端通过 HTTP 读写服务端的协调状态，多台机器看到同一份锁表与审阅表；
服务端由 `zcwt cas serve` 一并提供（同一端口、同一 token）。

客户端：
    CoordRemote             HTTP 客户端（锁 / 审阅的增删查）
    RemoteLockManager       与 LockManager 同接口的远端锁表
    RemoteReviewManager     与 ReviewManager 同接口的远端审阅表

服务端（挂在 CasHttpServer 上，见 cas_http.py）：
    <coord_root>/locks.json     锁表（LockManager）
    <coord_root>/reviews.json   审阅表（ReviewManager）
    members.json                可选：服务端权限表（`--members` 或协调目录下的 members.json）；
                                不存在时服务端按单用户模式放行（与本地模式一致）
    users.json                  可选：每用户登录令牌（`--users`，缺省 <coord_root>/users.json 存在即启用）；
                                令牌绑定操作者，`X-ZCWT-Actor` 与令牌主人不同 → 403 actor_mismatch

鉴权模式（GET /v1/auth）：
    token_required（共享令牌 --token）、user_tokens（每用户令牌）两者都没配时服务端不鉴权（open）。

错误映射（服务端 → 客户端）：
    400 请求不合法（缺 X-ZCWT-Actor、字段不合法…）   → LockError / ReviewError
    401 未通过 token 鉴权                             → CoordError
    403 权限不足（含审阅人不得是发起人）              → PermissionDenied
    403 actor_mismatch（X-ZCWT-Actor 与令牌主人不符） → PermissionDenied
    404 锁 / 审阅不存在                               → LockError / ReviewError
    409 锁被他人持有、审阅已结束                      → LockError / ReviewError
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import quote, urlsplit

from zcwt.core.locks import Lock, LockError, LockManager
from zcwt.core.permissions import PermissionDenied, Policy
from zcwt.core.reviews import VERDICTS, Review, ReviewError, ReviewManager

TOKEN_ENV = "ZCWT_CAS_TOKEN"  # 与 CAS 端点共用同一个 token 环境变量
ACTOR_HEADER = "X-ZCWT-Actor"
COORD_ENV = "ZCWT_COORD_REMOTE"
_ASSET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class CoordError(RuntimeError):
    """协调服务不可达、返回异常或协议错误。"""


def is_coord_url(value: str) -> bool:
    """是否形如 http:// 或 https:// 的协调服务地址。"""
    return isinstance(value, str) and value.startswith(("http://", "https://"))


# ---- 客户端 ----


@dataclass(frozen=True)
class _Resp:
    status: int
    body: bytes


def _error_info(resp: _Resp) -> tuple[str, str]:
    """从错误响应体 {"error", "message"} 里取 (代码, 说明)。"""
    try:
        payload = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "", resp.body.decode("utf-8", "replace")[:200]
    if isinstance(payload, dict):
        return str(payload.get("error", "")), str(payload.get("message", ""))
    return "", str(payload)[:200]


def _message(resp: _Resp) -> str:
    code, message = _error_info(resp)
    return message or code or f"HTTP {resp.status}"


class CoordRemote:
    """协调服务 HTTP 客户端。"""

    def __init__(self, url: str, token: str | None = None, timeout: float = 30.0) -> None:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"协调服务地址不合法（需要 http:// 或 https://）：{url!r}")
        self.url = url.rstrip("/")
        self.token = token or None
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"CoordRemote({self.url!r})"

    # ---- 底层请求 ----

    def _request(self, method: str, path: str, payload: dict | None = None, actor: str | None = None) -> _Resp:
        headers: dict[str, str] = {}
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if actor:
            headers[ACTOR_HEADER] = actor
        req = urllib.request.Request(self.url + path, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return _Resp(status=int(resp.status), body=resp.read())
        except urllib.error.HTTPError as exc:
            try:
                data = exc.read()
            except OSError:
                data = b""
            return _Resp(status=int(exc.code), body=data)
        except urllib.error.URLError as exc:
            raise CoordError(f"无法连接协调服务 {self.url}：{exc.reason}") from exc
        except (OSError, ValueError) as exc:  # 超时、连接被重置等
            raise CoordError(f"无法连接协调服务 {self.url}：{exc}") from exc

    def _fail(self, resp: _Resp, what: str) -> NoReturn:
        code, message = _error_info(resp)
        if resp.status == 401:
            raise CoordError(
                f"协调服务 {self.url} 拒绝访问（401）：{what}；请检查 {TOKEN_ENV} 或 --token"
                "（若使用个人令牌，请确认该用户已在协调服务登记）"
            )
        detail = f"{code}: {message}" if code or message else f"HTTP {resp.status}"
        raise CoordError(f"协调服务{what}失败（HTTP {resp.status}）：{detail}")

    @staticmethod
    def _decode(resp: _Resp, what: str) -> dict:
        try:
            payload = json.loads(resp.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise CoordError(f"协调服务返回的{what}不是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise CoordError(f"协调服务返回的{what}格式不合法")
        return payload

    def _lock_path(self, asset: str) -> str:
        return f"/v1/locks/{quote(asset, safe='')}"

    def _review_path(self, review_id: str, suffix: str = "") -> str:
        return f"/v1/reviews/{quote(review_id, safe='')}{suffix}"

    # ---- 鉴权与身份 ----

    def auth_info(self) -> dict:
        """协调服务的鉴权模式（GET /v1/auth，免鉴权）：auth_required / token_required / user_tokens。"""
        resp = self._request("GET", "/v1/auth")
        if resp.status != 200:
            self._fail(resp, "读取鉴权模式")
        return self._decode(resp, "鉴权模式")

    def me(self, actor: str | None = None) -> dict:
        """当前凭证对应的身份（GET /v1/me）：actor / kind / role / single_user / permissions。"""
        resp = self._request("GET", "/v1/me", actor=actor)
        if resp.status != 200:
            self._fail(resp, "读取当前身份")
        return self._decode(resp, "身份")

    # ---- 锁 ----

    def locks(self) -> list[Lock]:
        resp = self._request("GET", "/v1/locks")
        if resp.status != 200:
            self._fail(resp, "读取锁列表")
        raw = self._decode(resp, "锁列表").get("locks", [])
        return [Lock.from_dict(item) for item in raw if isinstance(item, dict)]

    def get_lock(self, asset: str) -> Lock | None:
        resp = self._request("GET", self._lock_path(asset))
        if resp.status == 404:
            return None
        if resp.status != 200:
            self._fail(resp, f"读取锁 {asset}")
        return Lock.from_dict(self._decode(resp, "锁"))

    def acquire(self, asset: str, owner: str, reason: str = "") -> Lock:
        resp = self._request("PUT", self._lock_path(asset), {"reason": reason}, actor=owner)
        if resp.status in (200, 201):
            return Lock.from_dict(self._decode(resp, "锁"))
        if resp.status == 403:
            raise PermissionDenied(_message(resp))
        if resp.status in (400, 409):
            raise LockError(_message(resp))
        self._fail(resp, f"锁定 {asset}")

    def release(self, asset: str, actor: str) -> Lock:
        resp = self._request("DELETE", self._lock_path(asset), actor=actor)
        if resp.status == 200:
            return Lock.from_dict(self._decode(resp, "锁"))
        if resp.status == 403:
            raise PermissionDenied(_message(resp))
        if resp.status == 404:
            raise LockError(f"资产 {asset} 未锁定")
        if resp.status in (400, 409):
            raise LockError(_message(resp))
        self._fail(resp, f"解锁 {asset}")

    # ---- 审阅 ----

    def open_review(
        self,
        actor: str,
        asset: str,
        rev_from: str = "HEAD~1",
        rev_to: str = "HEAD",
        title: str = "",
    ) -> Review:
        payload = {"asset": asset, "from": rev_from, "to": rev_to, "title": title}
        resp = self._request("POST", "/v1/reviews", payload, actor=actor)
        if resp.status == 201:
            return Review.from_dict(self._decode(resp, "审阅"))
        if resp.status == 403:
            raise PermissionDenied(_message(resp))
        if resp.status in (400, 409):
            raise ReviewError(_message(resp))
        self._fail(resp, "发起审阅")

    def list_reviews(self, status: str | None = None) -> list[Review]:
        path = "/v1/reviews" + (f"?status={quote(status, safe='')}" if status else "")
        resp = self._request("GET", path)
        if resp.status != 200:
            self._fail(resp, "读取审阅列表")
        raw = self._decode(resp, "审阅列表").get("reviews", [])
        return [Review.from_dict(item) for item in raw if isinstance(item, dict)]

    def get_review(self, review_id: str) -> Review:
        resp = self._request("GET", self._review_path(review_id))
        if resp.status == 200:
            return Review.from_dict(self._decode(resp, "审阅"))
        if resp.status == 404:
            raise ReviewError(f"审阅 {review_id} 不存在")
        self._fail(resp, f"读取审阅 {review_id}")

    def comment_review(self, actor: str, review_id: str, body: str) -> Review:
        resp = self._request("POST", self._review_path(review_id, "/comments"), {"body": body}, actor=actor)
        if resp.status == 200:
            return Review.from_dict(self._decode(resp, "审阅"))
        if resp.status == 404:
            raise ReviewError(f"审阅 {review_id} 不存在")
        if resp.status == 403:
            raise PermissionDenied(_message(resp))
        if resp.status in (400, 409):
            raise ReviewError(_message(resp))
        self._fail(resp, f"评论审阅 {review_id}")

    def decide_review(self, actor: str, review_id: str, verdict: str, note: str = "") -> Review:
        payload = {"verdict": verdict, "note": note}
        resp = self._request("POST", self._review_path(review_id, "/decisions"), payload, actor=actor)
        if resp.status == 200:
            return Review.from_dict(self._decode(resp, "审阅"))
        if resp.status == 404:
            raise ReviewError(f"审阅 {review_id} 不存在")
        if resp.status == 403:
            raise PermissionDenied(_message(resp))
        if resp.status in (400, 409):
            raise ReviewError(_message(resp))
        self._fail(resp, f"给出审阅 {review_id} 的结论")


class RemoteLockManager:
    """与 LockManager 同接口的远端锁表（读写协调服务）。"""

    def __init__(self, remote: CoordRemote, actor: str) -> None:
        self.remote = remote
        self.actor = actor

    def get(self, asset: str) -> Lock | None:
        return self.remote.get_lock(asset)

    def all(self) -> list[Lock]:
        return self.remote.locks()

    def acquire(self, asset: str, owner: str, reason: str = "") -> Lock:
        return self.remote.acquire(asset, owner, reason)

    def release(self, asset: str) -> Lock:
        return self.remote.release(asset, self.actor)


class RemoteReviewManager:
    """与 ReviewManager 同接口的远端审阅表（权限仍先在本地按 repo.policy 判定）。"""

    def __init__(self, remote: CoordRemote, policy: Policy | None = None) -> None:
        self.remote = remote
        self.policy = policy

    def _require(self, actor: str, action: str) -> None:
        if self.policy is not None:
            self.policy.require(actor, action)

    def _single_user(self) -> bool:
        return self.policy is None or not self.policy.exists()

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
        return self.remote.open_review(actor, asset, rev_from, rev_to, title)

    def comment(self, actor: str, review_id: str, body: str) -> Review:
        self._require(actor, "review.comment")
        if not body.strip():
            raise ReviewError("评论内容不能为空")
        return self.remote.comment_review(actor, review_id, body)

    def decide(self, actor: str, review_id: str, verdict: str, note: str = "") -> Review:
        if verdict not in VERDICTS:
            raise ReviewError(f"未知结论：{verdict!r}（应为 approved 或 rejected）")
        self._require(actor, "review.decide")
        # 本地有成员策略时与本地模式一样先校验「审阅人不得是发起人」，再交给服务端
        if not self._single_user():
            review = self.remote.get_review(review_id)
            if actor == review.author:
                raise ReviewError("审阅人不能是发起人本人")
        return self.remote.decide_review(actor, review_id, verdict, note)

    def get(self, review_id: str) -> Review:
        return self.remote.get_review(review_id)

    def list(self, status: str | None = None) -> list[Review]:
        return self.remote.list_reviews(status)


# ---- 服务端 ----


class CoordStore:
    """服务端协调状态：锁表、审阅表与权限表；所有操作串行执行，避免并发读改写互相覆盖。"""

    def __init__(self, root: str | Path, members: str | Path | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.policy = Policy(self.root, members_path=members)
        self.locks = LockManager(self.root / "locks.json")
        self.reviews = ReviewManager(self.root / "reviews.json", self.policy)
        self._mutex = threading.Lock()

    # ---- 锁 ----

    def locks_all(self) -> list[Lock]:
        with self._mutex:
            return self.locks.all()

    def get_lock(self, asset: str) -> Lock | None:
        with self._mutex:
            return self.locks.get(asset)

    def acquire(self, asset: str, actor: str, reason: str = "") -> tuple[bool, Lock]:
        """加锁，返回 (是否新建, 锁)；他人持锁抛 LockError，无权限抛 PermissionDenied。"""
        with self._mutex:
            self.policy.require(actor, "lock")
            existing = self.locks.get(asset)
            if existing is not None and existing.owner != actor:
                raise LockError(f"资产 {asset} 已被 {existing.owner} 锁定")
            created = existing is None
            return created, self.locks.acquire(asset, actor, reason)

    def release(self, asset: str, actor: str) -> Lock:
        """解锁：持有人本人，或具备 unlock.any 的成员；未锁定抛 LockError。"""
        with self._mutex:
            existing = self.locks.get(asset)
            if existing is None:
                raise LockError(f"资产 {asset} 未锁定")
            if existing.owner != actor:
                self.policy.require(actor, "unlock.any")
            return self.locks.release(asset)

    # ---- 审阅 ----

    def reviews_list(self, status: str | None = None) -> list[Review]:
        with self._mutex:
            return self.reviews.list(status)

    def has_review(self, review_id: str) -> bool:
        with self._mutex:
            return any(review.id == review_id for review in self.reviews.list())

    def get_review(self, review_id: str) -> Review:
        with self._mutex:
            return self.reviews.get(review_id)

    def open_review(self, actor: str, asset: str, rev_from: str, rev_to: str, title: str = "") -> Review:
        with self._mutex:
            return self.reviews.open(actor, asset, rev_from, rev_to, title)

    def comment_review(self, actor: str, review_id: str, body: str) -> Review:
        with self._mutex:
            return self.reviews.comment(actor, review_id, body)

    def decide_review(self, actor: str, review_id: str, verdict: str, note: str = "") -> Review:
        with self._mutex:
            return self.reviews.decide(actor, review_id, verdict, note)
