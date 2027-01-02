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

离线队列（M8.10）：
    CoordRemote 连接失败 / 超时 → CoordUnreachable（CoordError 子类，可重试）；
    配置了队列的远端管理器（`Repo(coord=...)` 默认启用）把「加锁 / 解锁 / 发起审阅 / 评论 / 结论」
    写入本地 `<repo>/.zcwt/coord-queue.json`（OfflineQueue），并抛 OfflineQueued 告知调用方
    「没有执行、已排队」——离线时不会用本地状态假装成功；
    服务恢复后执行 `zcwt coord flush`（OfflineQueue.flush）按入队顺序重放：成功的移除，
    业务拒绝（403 / 409 / 400）标记 failed 并继续，仍不可达或鉴权 / 服务端错误则停止并保留其余 pending。
    读操作（锁列表 / 审阅列表）离线时仍直接失败。
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import quote, urlsplit

from zcwt.core.cas import _atomic_write
from zcwt.core.locks import Lock, LockError, LockManager
from zcwt.core.permissions import PermissionDenied, Policy
from zcwt.core.reviews import VERDICTS, Review, ReviewError, ReviewManager

TOKEN_ENV = "ZCWT_CAS_TOKEN"  # 与 CAS 端点共用同一个 token 环境变量
ACTOR_HEADER = "X-ZCWT-Actor"
COORD_ENV = "ZCWT_COORD_REMOTE"
_ASSET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
QUEUE_ACTIONS = ("lock.acquire", "lock.release", "review.open", "review.comment", "review.decide")
QUEUE_VERSION = 1


class CoordError(RuntimeError):
    """协调服务不可达、返回异常或协议错误。"""


class CoordUnreachable(CoordError):
    """协调服务不可达（连接失败或超时）：可重试，写操作可进入离线队列。"""


class OfflineQueued(CoordError):
    """协调服务不可达：操作没有执行，已加入本地离线队列。"""

    def __init__(self, message: str, entry: "QueueEntry") -> None:
        super().__init__(message)
        self.entry = entry


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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
            raise CoordUnreachable(f"无法连接协调服务 {self.url}：{exc.reason}") from exc
        except (OSError, ValueError) as exc:  # 超时、连接被重置等
            raise CoordUnreachable(f"无法连接协调服务 {self.url}：{exc}") from exc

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
    """与 LockManager 同接口的远端锁表（读写协调服务）。

    配置 queue（离线队列）时，协调服务不可达的加锁 / 解锁会入队并抛 OfflineQueued；
    未配置 queue 时原样抛 CoordUnreachable。读操作始终直连，离线时不入队。
    """

    def __init__(self, remote: CoordRemote, actor: str, queue: "OfflineQueue | None" = None) -> None:
        self.remote = remote
        self.actor = actor
        self.queue = queue

    def get(self, asset: str) -> Lock | None:
        return self.remote.get_lock(asset)

    def all(self) -> list[Lock]:
        return self.remote.locks()

    def _queued(self, action: str, actor: str, params: dict[str, Any]) -> OfflineQueued | None:
        if self.queue is None:
            return None
        entry = self.queue.enqueue(action, actor, params)
        return OfflineQueued(_offline_message(entry), entry)

    def acquire(self, asset: str, owner: str, reason: str = "") -> Lock:
        try:
            return self.remote.acquire(asset, owner, reason)
        except CoordUnreachable as exc:
            queued = self._queued("lock.acquire", owner, {"asset": asset, "reason": reason})
            if queued is None:
                raise
            raise queued from exc

    def release(self, asset: str) -> Lock:
        try:
            return self.remote.release(asset, self.actor)
        except CoordUnreachable as exc:
            queued = self._queued("lock.release", self.actor, {"asset": asset})
            if queued is None:
                raise
            raise queued from exc


class RemoteReviewManager:
    """与 ReviewManager 同接口的远端审阅表（权限仍先在本地按 repo.policy 判定）。

    配置 queue（离线队列）时，协调服务不可达的发起 / 评论 / 结论会入队并抛 OfflineQueued；
    未配置 queue 时原样抛 CoordUnreachable。读操作始终直连，离线时不入队。
    """

    def __init__(
        self,
        remote: CoordRemote,
        policy: Policy | None = None,
        queue: "OfflineQueue | None" = None,
    ) -> None:
        self.remote = remote
        self.policy = policy
        self.queue = queue

    def _require(self, actor: str, action: str) -> None:
        if self.policy is not None:
            self.policy.require(actor, action)

    def _single_user(self) -> bool:
        return self.policy is None or not self.policy.exists()

    def _queued(self, action: str, actor: str, params: dict[str, Any]) -> OfflineQueued | None:
        if self.queue is None:
            return None
        entry = self.queue.enqueue(action, actor, params)
        return OfflineQueued(_offline_message(entry), entry)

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
        try:
            return self.remote.open_review(actor, asset, rev_from, rev_to, title)
        except CoordUnreachable as exc:
            queued = self._queued(
                "review.open",
                actor,
                {"asset": asset, "from": rev_from, "to": rev_to, "title": title},
            )
            if queued is None:
                raise
            raise queued from exc

    def comment(self, actor: str, review_id: str, body: str) -> Review:
        self._require(actor, "review.comment")
        if not body.strip():
            raise ReviewError("评论内容不能为空")
        try:
            return self.remote.comment_review(actor, review_id, body)
        except CoordUnreachable as exc:
            queued = self._queued("review.comment", actor, {"review_id": review_id, "body": body})
            if queued is None:
                raise
            raise queued from exc

    def decide(self, actor: str, review_id: str, verdict: str, note: str = "") -> Review:
        if verdict not in VERDICTS:
            raise ReviewError(f"未知结论：{verdict!r}（应为 approved 或 rejected）")
        self._require(actor, "review.decide")
        # 本地有成员策略时与本地模式一样先校验「审阅人不得是发起人」，再交给服务端；
        # 离线时跳过这道预检（读不到审阅），重放时服务端仍会校验。
        if not self._single_user():
            try:
                review = self.remote.get_review(review_id)
            except CoordUnreachable:
                review = None
            if review is not None and actor == review.author:
                raise ReviewError("审阅人不能是发起人本人")
        try:
            return self.remote.decide_review(actor, review_id, verdict, note)
        except CoordUnreachable as exc:
            queued = self._queued(
                "review.decide", actor, {"review_id": review_id, "verdict": verdict, "note": note}
            )
            if queued is None:
                raise
            raise queued from exc

    def get(self, review_id: str) -> Review:
        return self.remote.get_review(review_id)

    def list(self, status: str | None = None) -> list[Review]:
        return self.remote.list_reviews(status)


# ---- 离线队列 ----


@dataclass(frozen=True)
class QueueEntry:
    """离线队列里的一条写操作。status：pending（待重放）/ failed（服务端业务拒绝，保留供查看）。"""

    id: str
    action: str
    actor: str
    params: dict[str, Any]
    created: str
    status: str = "pending"
    attempts: int = 0
    last_error: str = ""
    failed_at: str = ""

    def target(self) -> str:
        """操作对象：锁与发起审阅是资产 id，评论与结论是审阅 id。"""
        return str(self.params.get("asset") or self.params.get("review_id") or "")

    def summary(self) -> str:
        """一行可读摘要：对象 + 原因 / 标题。"""
        target = self.target()
        if self.action == "lock.acquire":
            reason = str(self.params.get("reason") or "")
            return f"{target}（{reason}）" if reason else target
        if self.action == "review.open":
            title = str(self.params.get("title") or "")
            return f"{target}（{title}）" if title else target
        return target

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "actor": self.actor,
            "params": dict(self.params),
            "created": self.created,
            "status": self.status,
            "attempts": self.attempts,
            "last_error": self.last_error,
            "failed_at": self.failed_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "QueueEntry":
        params = raw.get("params")
        return cls(
            id=str(raw.get("id", "")),
            action=str(raw.get("action", "")),
            actor=str(raw.get("actor", "")),
            params=dict(params) if isinstance(params, dict) else {},
            created=str(raw.get("created", "")),
            status=str(raw.get("status", "pending")),
            attempts=int(raw.get("attempts", 0) or 0),
            last_error=str(raw.get("last_error", "")),
            failed_at=str(raw.get("failed_at", "")),
        )


@dataclass(frozen=True)
class FlushItem:
    """flush 的单条结果。outcome：ok（成功并移除）/ failed（业务拒绝，标记失败）/ pending（未处理，仍待重放）。"""

    entry: QueueEntry
    outcome: str
    detail: str = ""


@dataclass(frozen=True)
class FlushResult:
    items: list[FlushItem]
    ok: int = 0
    failed: int = 0
    pending: int = 0
    stopped: bool = False  # 中途停止（协调服务不可达 / 鉴权或服务端错误），其余保持 pending
    reason: str = ""
    dry_run: bool = False


def _offline_message(entry: QueueEntry) -> str:
    return (
        f"协调服务不可达，已加入离线队列 {entry.id}：{entry.action} {entry.summary()}"
        "（恢复后执行 zcwt coord flush 重放）"
    )


def _replay(remote: CoordRemote, entry: QueueEntry) -> Lock | Review:
    """把一条队列操作发给协调服务；业务拒绝抛 LockError / ReviewError / PermissionDenied。"""
    params = entry.params
    actor = entry.actor
    if entry.action == "lock.acquire":
        return remote.acquire(str(params["asset"]), actor, str(params.get("reason", "")))
    if entry.action == "lock.release":
        return remote.release(str(params["asset"]), actor)
    if entry.action == "review.open":
        return remote.open_review(
            actor,
            str(params["asset"]),
            str(params["from"]),
            str(params["to"]),
            str(params.get("title", "")),
        )
    if entry.action == "review.comment":
        return remote.comment_review(actor, str(params["review_id"]), str(params["body"]))
    if entry.action == "review.decide":
        return remote.decide_review(
            actor, str(params["review_id"]), str(params["verdict"]), str(params.get("note", ""))
        )
    raise CoordError(f"离线队列里有未知操作：{entry.action!r}")


def _replay_detail(result: Lock | Review) -> str:
    if isinstance(result, Lock):
        return f"锁 {result.asset} 持有人 {result.owner}"
    return f"审阅 {result.id}（{result.status}）"


def _failed_entry(entry: QueueEntry, detail: str) -> QueueEntry:
    """把条目标记为 failed（保留在队列里供查看，不再重放）。"""
    return QueueEntry(
        id=entry.id,
        action=entry.action,
        actor=entry.actor,
        params=entry.params,
        created=entry.created,
        status="failed",
        attempts=entry.attempts + 1,
        last_error=detail,
        failed_at=_now(),
    )


class OfflineQueue:
    """本地离线队列（JSON 文件，不入库）：协调服务不可达时排队的锁 / 审阅写操作。

    文件结构：{"version": 1, "next_id": N, "entries": [QueueEntry, ...]}；
    先写临时文件再原子替换；进程内用互斥锁串行化。
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._mutex = threading.Lock()

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"version": QUEUE_VERSION, "next_id": 1, "entries": []}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CoordError(f"离线队列文件无法读取：{self.path}（{exc}）") from exc
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise CoordError(f"离线队列文件格式不合法：{self.path}")
        data.setdefault("version", QUEUE_VERSION)
        data.setdefault("next_id", len(data["entries"]) + 1)
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        _atomic_write(self.path, payload.encode("utf-8"))

    def entries(self) -> list[QueueEntry]:
        with self._mutex:
            return [QueueEntry.from_dict(raw) for raw in self._load()["entries"] if isinstance(raw, dict)]

    def pending(self) -> list[QueueEntry]:
        return [entry for entry in self.entries() if entry.status == "pending"]

    def enqueue(self, action: str, actor: str, params: dict[str, Any]) -> QueueEntry:
        """追加一条 pending 操作，返回入队后的条目（id 形如 q-0001）。"""
        if action not in QUEUE_ACTIONS:
            raise CoordError(f"未知的离线队列操作：{action!r}")
        with self._mutex:
            data = self._load()
            number = int(data.get("next_id", 1) or 1)
            entry = QueueEntry(
                id=f"q-{number:04d}",
                action=action,
                actor=actor,
                params=dict(params),
                created=_now(),
            )
            data["next_id"] = number + 1
            data["entries"].append(entry.to_dict())
            self._save(data)
            return entry

    def clear(self, failed_only: bool = False) -> int:
        """清空队列（failed_only 只清 failed 条目），返回清除的条数。"""
        with self._mutex:
            data = self._load()
            entries = data["entries"]
            if failed_only:
                kept = [
                    raw
                    for raw in entries
                    if not (isinstance(raw, dict) and raw.get("status") == "failed")
                ]
            else:
                kept = []
            removed = len(entries) - len(kept)
            if removed:
                data["entries"] = kept
                self._save(data)
            return removed

    def flush(self, remote: CoordRemote, *, dry_run: bool = False) -> FlushResult:
        """按入队顺序重放 pending 条目。

        - 成功：移除条目；
        - 业务拒绝（PermissionDenied / LockError / ReviewError / 缺参数）：标记 failed，继续后面的条目；
        - 协调服务不可达或鉴权 / 服务端 / 协议错误（CoordUnreachable / CoordError）：停止，
          该条与其余 pending 保持原样，修好后可再次 flush；
        - dry_run：只列出将重放的条目，不改动队列。
        """
        with self._mutex:
            data = self._load()
            raw_entries = [raw for raw in data["entries"] if isinstance(raw, dict)]
            entries = [QueueEntry.from_dict(raw) for raw in raw_entries]
            if dry_run:
                items = [
                    FlushItem(entry, "pending", "（dry-run，未执行）")
                    for entry in entries
                    if entry.status == "pending"
                ]
                pending = sum(1 for entry in entries if entry.status == "pending")
                return FlushResult(items=items, pending=pending, dry_run=True)
            items: list[FlushItem] = []
            remaining: list[dict[str, Any]] = []
            ok = failed = 0
            stopped = False
            reason = ""
            changed = False
            for raw, entry in zip(raw_entries, entries):
                if entry.status != "pending" or stopped:
                    remaining.append(raw)
                    continue
                try:
                    result = _replay(remote, entry)
                except CoordUnreachable as exc:
                    stopped, reason = True, str(exc)
                    items.append(FlushItem(entry, "pending", reason))
                    remaining.append(raw)
                    continue
                except (PermissionDenied, LockError, ReviewError, KeyError) as exc:
                    failed += 1
                    detail = f"条目缺少参数 {exc}" if isinstance(exc, KeyError) else str(exc)
                    updated = _failed_entry(entry, detail)
                    items.append(FlushItem(updated, "failed", detail))
                    remaining.append(updated.to_dict())
                    changed = True
                    continue
                except CoordError as exc:
                    # 401 / 5xx / 协议错误 / 未知操作：环境或数据问题，停止并保留 pending
                    stopped, reason = True, str(exc)
                    items.append(FlushItem(entry, "pending", reason))
                    remaining.append(raw)
                    continue
                ok += 1
                items.append(FlushItem(entry, "ok", _replay_detail(result)))
                changed = True
            data["entries"] = remaining
            if changed:
                self._save(data)
            pending = sum(1 for raw in remaining if raw.get("status") == "pending")
            return FlushResult(
                items=items, ok=ok, failed=failed, pending=pending, stopped=stopped, reason=reason
            )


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
