# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""HTTP CAS 端点：把 CasStore 暴露成简单的 HTTP JSON / 二进制接口，供远程同步使用。

服务端（stdlib ThreadingHTTPServer，无第三方依赖）：

    GET  /v1/health                服务探活（不需要 token）
    GET  /v1/auth                  鉴权模式（不需要 token）：是否需要凭证、是否启用共享令牌 / 每用户令牌
    GET  /v1/me                    当前身份（需要凭证）：操作者、凭证类型、角色、权限
    HEAD /v1/blobs/<oid>           blob 清单是否存在
    GET  /v1/blobs/<oid>           读取 blob 清单 JSON
    PUT  /v1/blobs/<oid>           写入清单 {"size": int, "chunks": [h, ...]}
    HEAD /v1/chunks/<h>            块是否存在
    GET  /v1/chunks/<h>            读取块（原始字节）
    PUT  /v1/chunks/<h>            写入块（原始字节，sha256 必须等于 h）

同一个服务端还提供协调层端点（锁与审阅跨机共享，见 coord.py）：

    GET    /v1/locks                  列出全部锁
    GET    /v1/locks/<asset>          读取某个资产的锁（404 表示未锁定）
    PUT    /v1/locks/<asset>          加锁（X-ZCWT-Actor 为持有人；他人持锁 409）
    DELETE /v1/locks/<asset>          解锁（持有人本人，或具备 unlock.any 的成员）
    GET    /v1/reviews[?status=…]     列出审阅
    POST   /v1/reviews                发起审阅 {"asset", "from", "to", "title", "idem"?}
    GET    /v1/reviews/<id>           读取审阅
    POST   /v1/reviews/<id>/comments  添加评论 {"body", "idem"?}
    POST   /v1/reviews/<id>/decisions 给出结论 {"verdict", "note"}

    幂等键（M8.12）：发起审阅与添加评论可带可选的 "idem"（1..128 位字母数字或 . _ -）。同一个键
    再次到达时不再重复发起 / 评论，直接返回已有审阅（响应体额外带 "replayed": true；发起审阅的
    重复请求返回 200，首次创建返回 201），键表由 CoordStore 持久化在协调目录的 idempotency.json。

协调端点的写操作都要带操作者：共享令牌 / 未鉴权时取 `X-ZCWT-Actor` 请求头（当前操作者），
权限按服务端的成员策略判定（`--members` 指向仓库的 members.json；未配置时按单用户模式放行）。

每用户令牌（`--users FILE` / 环境变量 ZCWT_COORD_USERS；缺省 `<coord-root>/users.json` 存在时自动启用）：
与仓库服务（web.py）同一套 `UserStore`。令牌绑定操作者：带个人令牌的请求，操作者就是令牌主人，
`X-ZCWT-Actor` 与令牌主人不同返回 403 `actor_mismatch`；权限仍由服务端 `--members` 判定。
个人令牌可以访问全部端点（CAS 块 / 清单与协调端点）。共享令牌 `--token` 可与每用户令牌并存；
两者都没配时服务端不鉴权（与之前一致）。

服务端只接受自洽的内容：PUT 块时校验 sha256；PUT 清单时校验块齐全、拼接后长度与
sha256 与 oid 一致，不通过返回 422。清单与块都是「先块后清单」写入，且写文件是
临时文件 + 原子替换，并发读不会看到半截内容。

客户端 HttpCasRemote 与本地目录版 CasRemote 接口一致（has_blob / has_chunk / manifest /
write_manifest / put_chunk / get_chunk / exists / require_exists），sync.py 的 push / pull /
fetch 无需改动即可把 http:// 或 https:// 地址当作 CAS 远端。可选 Bearer token 鉴权：
服务端 --token（或 ZCWT_CAS_TOKEN），客户端 ZCWT_CAS_TOKEN。
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import re
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from zcwt.core.cas import CasStore, CorruptBlobError
from zcwt.core.coord import ACTOR_HEADER, CoordStore
from zcwt.core.locks import LockError
from zcwt.core.permissions import PermissionDenied
from zcwt.core.reviews import VERDICTS, ReviewError
from zcwt.core.sync import SyncError
from zcwt.core.users import USERS_FILE, UserStore, load_users

API_VERSION = "0.1"
TOKEN_ENV = "ZCWT_CAS_TOKEN"
DEFAULT_PORT = 8787
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_MAX_MANIFEST_CHUNKS = 1_000_000
_DEFAULT_MAX_CHUNK_BYTES = 1 << 20  # 单个块请求体上限（分块最大 16 KiB）
_DEFAULT_MAX_MANIFEST_BYTES = 16 << 20  # 清单请求体上限（1 GB 内容约 4 MB 清单）
_DRAIN_LIMIT = 64 << 20  # 超限但不超过此值的请求体会先读掉再回 413，避免客户端写一半被重置
_DEFAULT_MAX_COORD_BYTES = 1 << 20  # 协调端点（锁 / 审阅）JSON 请求体上限
_ASSET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_IDEM_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def is_http_url(value: str) -> bool:
    """是否形如 http:// 或 https:// 的远端地址。"""
    return isinstance(value, str) and value.startswith(("http://", "https://"))


# ---- 客户端 ----


@dataclass(frozen=True)
class _Resp:
    status: int
    body: bytes
    headers: dict[str, str]


def _error_text(resp: _Resp) -> str:
    """从错误响应体里取可读信息：{"error", "message"} → "error: message"。"""
    try:
        payload = json.loads(resp.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return resp.body.decode("utf-8", "replace")[:200]
    if isinstance(payload, dict):
        code = payload.get("error")
        message = payload.get("message")
        if code and message:
            return f"{code}: {message}"
        if code:
            return str(code)
    return str(payload)[:200]


class HttpCasRemote:
    """HTTP CAS 远端客户端（接口与 CasRemote 一致）。"""

    def __init__(self, url: str, token: str | None = None, timeout: float = 30.0) -> None:
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"CAS 远端地址不合法（需要 http:// 或 https://）：{url!r}")
        self.url = url.rstrip("/")
        self.token = token or None
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"HttpCasRemote({self.url!r})"

    # ---- 底层请求 ----

    def _request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> _Resp:
        req_headers = dict(headers or {})
        if self.token:
            req_headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url + path, data=body, method=method, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return _Resp(status=int(resp.status), body=resp.read(), headers=dict(resp.headers.items()))
        except urllib.error.HTTPError as exc:
            try:
                payload = exc.read()
            except OSError:
                payload = b""
            return _Resp(status=int(exc.code), body=payload, headers=dict(exc.headers.items()) if exc.headers else {})
        except urllib.error.URLError as exc:
            raise SyncError(f"无法连接 CAS 远端 {self.url}：{exc.reason}") from exc
        except (OSError, ValueError) as exc:  # 超时、连接被重置等
            raise SyncError(f"无法连接 CAS 远端 {self.url}：{exc}") from exc

    def _unexpected(self, resp: _Resp, what: str) -> SyncError:
        if resp.status == 401:
            return SyncError(f"CAS 远端 {self.url} 拒绝访问（401）：{what}；请检查 {TOKEN_ENV} 或 --token")
        return SyncError(f"CAS 远端 {what} 失败（HTTP {resp.status}）：{_error_text(resp)}")

    # ---- 与 CasRemote 一致的接口 ----

    @property
    def exists(self) -> bool:
        try:
            resp = self._request("GET", "/v1/health")
        except SyncError:
            return False
        return resp.status == 200

    def require_exists(self) -> None:
        resp = self._request("GET", "/v1/health")
        if resp.status != 200:
            raise SyncError(f"CAS 远端不可用：{self.url}（HTTP {resp.status}）")

    def has_blob(self, oid: str) -> bool:
        resp = self._request("HEAD", f"/v1/blobs/{oid}")
        if resp.status == 200:
            return True
        if resp.status == 404:
            return False
        raise self._unexpected(resp, f"查询 blob {oid}")

    def has_chunk(self, h: str) -> bool:
        resp = self._request("HEAD", f"/v1/chunks/{h}")
        if resp.status == 200:
            return True
        if resp.status == 404:
            return False
        raise self._unexpected(resp, f"查询块 {h}")

    def manifest(self, oid: str) -> dict | None:
        resp = self._request("GET", f"/v1/blobs/{oid}")
        if resp.status == 404:
            return None
        if resp.status != 200:
            raise self._unexpected(resp, f"读取 blob {oid} 清单")
        try:
            payload = json.loads(resp.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SyncError(f"CAS 远端返回的 blob {oid} 清单不是合法 JSON：{exc}") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("chunks"), list):
            raise SyncError(f"CAS 远端返回的 blob {oid} 清单格式不合法")
        return payload

    def write_manifest(self, oid: str, size: int, chunks: list[str]) -> None:
        body = json.dumps({"size": int(size), "chunks": list(chunks)}).encode("utf-8")
        resp = self._request("PUT", f"/v1/blobs/{oid}", body, {"Content-Type": "application/json"})
        if resp.status not in (200, 201):
            raise self._unexpected(resp, f"写入 blob {oid} 清单")

    def put_chunk(self, h: str, data: bytes) -> bool:
        resp = self._request("PUT", f"/v1/chunks/{h}", data, {"Content-Type": "application/octet-stream"})
        if resp.status not in (200, 201):
            raise self._unexpected(resp, f"上传块 {h}")
        try:
            return bool(json.loads(resp.body.decode("utf-8")).get("created"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return resp.status == 201

    def get_chunk(self, h: str) -> bytes:
        resp = self._request("GET", f"/v1/chunks/{h}")
        if resp.status == 404:
            raise FileNotFoundError(f"远端块不存在：{h}")
        if resp.status != 200:
            raise self._unexpected(resp, f"读取块 {h}")
        data = resp.body
        digest = hashlib.sha256(data).hexdigest()
        if digest != h:
            raise CorruptBlobError(f"块 {h} 校验失败（收到内容的 sha256 为 {digest}）")
        return data


# ---- 服务端 ----


@dataclass
class _ServerState:
    store: CasStore
    coord: CoordStore
    token: str | None
    users: UserStore | None
    max_chunk_bytes: int
    max_manifest_bytes: int
    max_coord_bytes: int
    verbose: bool


@dataclass(frozen=True)
class _Auth:
    """请求凭证的解析结果。kind：open（未设鉴权）/ none（未带）/ invalid / shared / user。"""

    kind: str
    actor: str | None = None  # 用户令牌绑定的操作者
    token: str | None = None

    @property
    def ok(self) -> bool:
        return self.kind in ("open", "shared", "user")


def _validate_manifest(payload: Any) -> str | None:
    """校验清单 JSON 的字段形状；通过返回 None。"""
    if not isinstance(payload, dict):
        return "清单必须是 JSON 对象"
    size = payload.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return "size 必须是非负整数"
    chunks = payload.get("chunks")
    if not isinstance(chunks, list):
        return "chunks 必须是列表"
    if len(chunks) > _MAX_MANIFEST_CHUNKS:
        return f"chunks 数量超过上限 {_MAX_MANIFEST_CHUNKS}"
    if not chunks and size != 0:
        return "空内容（size=0）的 chunks 才允许为空"
    for h in chunks:
        if not isinstance(h, str) or not _HEX64.match(h):
            return f"chunks 含非法块哈希：{h!r}"
    return None


class _CasHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "zcwt-cas/" + API_VERSION

    def __init__(self, *args: Any, state: _ServerState, **kwargs: Any) -> None:
        self.state = state
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖基类签名
        if self.state.verbose:
            super().log_message(format, *args)

    # ---- 响应 ----

    def _send(
        self,
        status: int,
        body: bytes = b"",
        content_type: str = "application/json; charset=utf-8",
        *,
        head_only: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body and not head_only:
            self.wfile.write(body)
        if status >= 400:
            # 错误响应可能没读完请求体，不复用连接
            self.close_connection = True

    def _json(
        self,
        status: int,
        payload: Any,
        *,
        head_only: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, head_only=head_only, headers=headers)

    def _error(
        self,
        status: int,
        code: str,
        message: str,
        *,
        head_only: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._json(status, {"error": code, "message": message}, head_only=head_only, headers=headers)

    def _read_body(self, limit: int) -> bytes | None:
        raw = self.headers.get("Content-Length")
        if raw is None:
            self._error(411, "length_required", "缺少 Content-Length")
            return None
        try:
            length = int(raw)
        except ValueError:
            length = -1
        if length < 0:
            self._error(400, "invalid_length", f"Content-Length 不合法：{raw!r}")
            return None
        if length > limit:
            if length <= _DRAIN_LIMIT:
                remaining = length
                while remaining > 0:
                    piece = self.rfile.read(min(65536, remaining))
                    if not piece:
                        break
                    remaining -= len(piece)
            self._error(413, "too_large", f"请求体 {length} 字节超过上限 {limit}")
            return None
        data = self.rfile.read(length)
        if len(data) != length:
            self._error(400, "incomplete_body", "请求体不完整")
            return None
        return data

    def _authorized(self) -> bool:
        return self._credential().ok

    def _bearer(self) -> str | None:
        scheme, _, value = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            return None
        token = value.strip()
        return token or None

    def _auth_required(self) -> bool:
        st = self.state
        return bool(st.token or st.users is not None)

    def _credential(self) -> _Auth:
        """解析请求凭证：用户令牌 → 绑定操作者；共享令牌 → 通过；未设鉴权 → 放行。"""
        st = self.state
        if not self._auth_required():
            return _Auth("open")
        raw = self._bearer()
        if raw is None:
            return _Auth("none")
        if st.users is not None:
            name = st.users.resolve(raw)
            if name is not None:
                return _Auth("user", actor=name, token=raw)
        if st.token and hmac.compare_digest(raw, st.token):
            return _Auth("shared", token=raw)
        return _Auth("invalid")

    # ---- 路由 ----

    def _handle(self, method: str) -> None:
        head_only = method == "HEAD"
        path = urlsplit(self.path).path
        if path == "/v1/health":
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._json(
                200,
                {"ok": True, "service": "zcwt-cas", "version": API_VERSION},
                head_only=head_only,
            )
            return
        if path == "/v1/auth":
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            st = self.state
            self._json(
                200,
                {
                    "service": "zcwt-cas",
                    "version": API_VERSION,
                    "auth_required": self._auth_required(),
                    "token_required": st.token is not None,
                    "user_tokens": st.users is not None,
                },
                head_only=head_only,
            )
            return
        self._cred = self._credential()
        if not self._cred.ok:
            self._error(
                401,
                "unauthorized",
                "需要有效的 Bearer token",
                head_only=head_only,
                headers={"WWW-Authenticate": "Bearer"},
            )
            return
        if path == "/v1/me":
            self._me(method, head_only)
            return
        if path.startswith("/v1/chunks/"):
            self._chunks(method, path[len("/v1/chunks/") :], head_only)
        elif path.startswith("/v1/blobs/"):
            self._blobs(method, path[len("/v1/blobs/") :], head_only)
        elif path == "/v1/locks" or path.startswith("/v1/locks/"):
            self._locks(method, path, head_only)
        elif path == "/v1/reviews" or path.startswith("/v1/reviews/"):
            self._reviews(method, path, head_only)
        else:
            self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)

    def _me(self, method: str, head_only: bool) -> None:
        """当前身份：用户令牌 → 令牌主人；共享令牌 / 未鉴权 → X-ZCWT-Actor（可缺省）。"""
        if method not in ("GET", "HEAD"):
            self._method_not_allowed("GET, HEAD", head_only=head_only)
            return
        cred = self._cred
        actor: str | None
        if cred.kind == "user":
            actor = cred.actor
        else:
            claimed = (self.headers.get(ACTOR_HEADER) or "").strip()
            if claimed and (len(claimed) > 128 or any(ord(ch) < 32 for ch in claimed)):
                self._error(400, "invalid_actor", "操作者名称不合法", head_only=head_only)
                return
            actor = claimed or None
        policy = self.state.coord.policy
        self._json(
            200,
            {
                "actor": actor,
                "kind": cred.kind,
                "role": policy.role_of(actor) if actor else None,
                "single_user": not policy.exists(),
                "permissions": policy.permissions(actor) if actor else [],
            },
            head_only=head_only,
        )

    def _method_not_allowed(self, allow: str, *, head_only: bool = False) -> None:
        self._error(
            405,
            "method_not_allowed",
            f"不支持的方法 {self.command}",
            head_only=head_only,
            headers={"Allow": allow},
        )

    def _chunks(self, method: str, h: str, head_only: bool) -> None:
        if not _HEX64.match(h):
            self._error(400, "invalid_hash", f"块哈希必须是 64 位小写十六进制：{h!r}", head_only=head_only)
            return
        if method in ("GET", "HEAD"):
            try:
                data = self.state.store.get_chunk(h)
            except FileNotFoundError:
                self._error(404, "chunk_not_found", f"块不存在：{h}", head_only=head_only)
                return
            except CorruptBlobError as exc:
                self._error(500, "corrupt_chunk", str(exc), head_only=head_only)
                return
            self._send(200, data, "application/octet-stream", head_only=head_only)
            return
        if method == "PUT":
            body = self._read_body(self.state.max_chunk_bytes)
            if body is None:
                return
            digest = hashlib.sha256(body).hexdigest()
            if digest != h:
                self._error(400, "chunk_mismatch", f"块内容 sha256 为 {digest}，与路径 {h} 不一致")
                return
            try:
                created = self.state.store.put_chunk(h, body)
            except CorruptBlobError as exc:  # 理论上不会发生（上面已校验）
                self._error(400, "chunk_mismatch", str(exc))
                return
            self._json(201 if created else 200, {"hash": h, "created": created, "size": len(body)})
            return
        self._method_not_allowed("GET, HEAD, PUT", head_only=head_only)

    def _blobs(self, method: str, oid: str, head_only: bool) -> None:
        if not _HEX64.match(oid):
            self._error(400, "invalid_hash", f"blob oid 必须是 64 位小写十六进制：{oid!r}", head_only=head_only)
            return
        if method in ("GET", "HEAD"):
            manifest = self.state.store.manifest(oid)
            if manifest is None:
                self._error(404, "blob_not_found", f"blob 不存在：{oid}", head_only=head_only)
                return
            self._json(200, manifest, head_only=head_only)
            return
        if method == "PUT":
            body = self._read_body(self.state.max_manifest_bytes)
            if body is None:
                return
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._error(400, "invalid_json", f"清单不是合法 JSON：{exc}")
                return
            problem = _validate_manifest(payload)
            if problem is not None:
                self._error(400, "invalid_manifest", problem)
                return
            size = int(payload["size"])
            chunks = list(payload["chunks"])
            err = self.state.store.check_manifest(oid, size, chunks)
            if err is not None:
                self._error(422, "manifest_invalid", err)
                return
            self.state.store.write_manifest(oid, size, chunks)
            self._json(201, {"oid": oid, "size": size, "chunks": len(chunks)})
            return
        self._method_not_allowed("GET, HEAD, PUT", head_only=head_only)

    # ---- 协调层：锁与审阅 ----

    def _actor(self, head_only: bool = False) -> str | None:
        """操作者：用户令牌绑定的人（X-ZCWT-Actor 不得改成别人）；否则请求头 X-ZCWT-Actor。

        缺失或不合法时已回错误响应并返回 None。
        """
        cred = getattr(self, "_cred", None)
        if cred is not None and cred.kind == "user":
            claimed = (self.headers.get(ACTOR_HEADER) or "").strip()
            if claimed and claimed != cred.actor:
                self._error(
                    403,
                    "actor_mismatch",
                    f"令牌绑定用户 {cred.actor!r}，不能以 {claimed!r} 的身份操作",
                    head_only=head_only,
                )
                return None
            return cred.actor
        actor = (self.headers.get(ACTOR_HEADER) or "").strip()
        if not actor:
            self._error(
                400, "actor_required", f"缺少请求头 {ACTOR_HEADER}（当前操作者）", head_only=head_only
            )
            return None
        if len(actor) > 128 or any(ord(ch) < 32 for ch in actor):
            self._error(400, "invalid_actor", "操作者名称不合法", head_only=head_only)
            return None
        return actor

    def _json_body(self, limit: int, head_only: bool = False) -> dict | None:
        """读取 JSON 对象请求体；空请求体视为 {}；失败时已回错误响应并返回 None。"""
        body = self._read_body(limit)
        if body is None:
            return None
        if not body:
            return {}
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._error(400, "invalid_json", f"请求体不是合法 JSON：{exc}", head_only=head_only)
            return None
        if not isinstance(payload, dict):
            self._error(400, "invalid_request", "请求体必须是 JSON 对象", head_only=head_only)
            return None
        return payload

    def _locks(self, method: str, path: str, head_only: bool) -> None:
        rest = path[len("/v1/locks") :]
        if rest in ("", "/"):
            if method != "GET":
                self._method_not_allowed("GET", head_only=head_only)
                return
            locks = self.state.coord.locks_all()
            self._json(200, {"locks": [lock.to_dict() for lock in locks]}, head_only=head_only)
            return
        asset = unquote(rest[1:])
        if not _ASSET_ID_RE.match(asset):
            self._error(400, "invalid_asset", f"资产 id 不合法：{asset!r}", head_only=head_only)
            return
        if method == "GET":
            lock = self.state.coord.get_lock(asset)
            if lock is None:
                self._error(404, "lock_not_found", f"资产 {asset} 未锁定", head_only=head_only)
                return
            self._json(200, lock.to_dict(), head_only=head_only)
            return
        if method == "PUT":
            actor = self._actor(head_only)
            if actor is None:
                return
            payload = self._json_body(self.state.max_coord_bytes, head_only)
            if payload is None:
                return
            reason = payload.get("reason", "")
            if not isinstance(reason, str):
                self._error(400, "invalid_request", "reason 必须是字符串", head_only=head_only)
                return
            try:
                created, lock = self.state.coord.acquire(asset, actor, reason)
            except PermissionDenied as exc:
                self._error(403, "forbidden", str(exc), head_only=head_only)
                return
            except LockError as exc:
                self._error(409, "lock_held", str(exc), head_only=head_only)
                return
            self._json(201 if created else 200, lock.to_dict(), head_only=head_only)
            return
        if method == "DELETE":
            actor = self._actor(head_only)
            if actor is None:
                return
            try:
                lock = self.state.coord.release(asset, actor)
            except PermissionDenied as exc:
                self._error(403, "forbidden", str(exc), head_only=head_only)
                return
            except LockError as exc:
                self._error(404, "lock_not_found", str(exc), head_only=head_only)
                return
            self._json(200, lock.to_dict(), head_only=head_only)
            return
        self._method_not_allowed("GET, PUT, DELETE", head_only=head_only)

    def _reviews(self, method: str, path: str, head_only: bool) -> None:
        parts = [unquote(part) for part in path[len("/v1/reviews") :].split("/") if part]
        if not parts:
            self._reviews_collection(method, head_only)
            return
        review_id = parts[0]
        if len(parts) == 1:
            if method != "GET":
                self._method_not_allowed("GET", head_only=head_only)
                return
            try:
                review = self.state.coord.get_review(review_id)
            except ReviewError as exc:
                self._error(404, "review_not_found", str(exc), head_only=head_only)
                return
            self._json(200, review.to_dict(), head_only=head_only)
            return
        if len(parts) == 2 and parts[1] in ("comments", "decisions"):
            self._review_action(method, review_id, parts[1], head_only)
            return
        self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)

    def _reviews_collection(self, method: str, head_only: bool) -> None:
        if method == "GET":
            status = (parse_qs(urlsplit(self.path).query).get("status") or [None])[0]
            reviews = self.state.coord.reviews_list(status)
            self._json(200, {"reviews": [review.to_dict() for review in reviews]}, head_only=head_only)
            return
        if method != "POST":
            self._method_not_allowed("GET, POST", head_only=head_only)
            return
        actor = self._actor(head_only)
        if actor is None:
            return
        payload = self._json_body(self.state.max_coord_bytes, head_only)
        if payload is None:
            return
        asset = payload.get("asset")
        rev_from = payload.get("from")
        rev_to = payload.get("to")
        title = payload.get("title", "")
        for name, value in (("asset", asset), ("from", rev_from), ("to", rev_to), ("title", title)):
            if not isinstance(value, str):
                self._error(400, "review_invalid", f"发起审阅需要字符串字段 {name}", head_only=head_only)
                return
        idem = payload.get("idem", "")
        if not isinstance(idem, str) or (idem and not _IDEM_KEY_RE.match(idem)):
            self._error(400, "invalid_request", "idem 必须是 1..128 位字母、数字或 . _ -", head_only=head_only)
            return
        if not asset or not rev_from or not rev_to:
            self._error(400, "review_invalid", "发起审阅需要 asset、from、to", head_only=head_only)
            return
        if not _ASSET_ID_RE.match(asset):
            self._error(400, "invalid_asset", f"资产 id 不合法：{asset!r}", head_only=head_only)
            return
        try:
            review, replayed = self.state.coord.open_review(actor, asset, rev_from, rev_to, title, idem=idem)
        except PermissionDenied as exc:
            self._error(403, "forbidden", str(exc), head_only=head_only)
            return
        except ReviewError as exc:
            self._error(409, "review_conflict", str(exc), head_only=head_only)
            return
        body = review.to_dict()
        if replayed:
            body["replayed"] = True
        self._json(200 if replayed else 201, body, head_only=head_only)

    def _review_action(self, method: str, review_id: str, action: str, head_only: bool) -> None:
        if method != "POST":
            self._method_not_allowed("POST", head_only=head_only)
            return
        actor = self._actor(head_only)
        if actor is None:
            return
        payload = self._json_body(self.state.max_coord_bytes, head_only)
        if payload is None:
            return
        if not self.state.coord.has_review(review_id):
            self._error(404, "review_not_found", f"审阅 {review_id} 不存在", head_only=head_only)
            return
        try:
            if action == "comments":
                body = payload.get("body", "")
                if not isinstance(body, str):
                    self._error(400, "review_invalid", "body 必须是字符串", head_only=head_only)
                    return
                if not body.strip():
                    self._error(400, "review_invalid", "评论内容不能为空", head_only=head_only)
                    return
                idem = payload.get("idem", "")
                if not isinstance(idem, str) or (idem and not _IDEM_KEY_RE.match(idem)):
                    self._error(400, "invalid_request", "idem 必须是 1..128 位字母、数字或 . _ -", head_only=head_only)
                    return
                review, replayed = self.state.coord.comment_review(actor, review_id, body, idem=idem)
            else:
                verdict = payload.get("verdict")
                note = payload.get("note", "")
                if verdict not in VERDICTS:
                    self._error(
                        400,
                        "review_invalid",
                        f"未知结论：{verdict!r}（应为 approved 或 rejected）",
                        head_only=head_only,
                    )
                    return
                if not isinstance(note, str):
                    self._error(400, "review_invalid", "note 必须是字符串", head_only=head_only)
                    return
                review, replayed = self.state.coord.decide_review(actor, review_id, verdict, note), False
        except PermissionDenied as exc:
            self._error(403, "forbidden", str(exc), head_only=head_only)
            return
        except ReviewError as exc:
            self._error(409, "review_conflict", str(exc), head_only=head_only)
            return
        body = review.to_dict()
        if replayed:
            body["replayed"] = True
        self._json(200, body, head_only=head_only)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._handle("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("HEAD")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle("PUT")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle("PATCH")


class CasHttpServer:
    """把本地目录（CasStore）暴露为 HTTP CAS 远端。"""

    def __init__(
        self,
        root: str | Path,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        *,
        token: str | None = None,
        users: str | Path | UserStore | None = None,
        coord_root: str | Path | None = None,
        members: str | Path | None = None,
        max_chunk_bytes: int = _DEFAULT_MAX_CHUNK_BYTES,
        max_manifest_bytes: int = _DEFAULT_MAX_MANIFEST_BYTES,
        max_coord_bytes: int = _DEFAULT_MAX_COORD_BYTES,
        verbose: bool = False,
    ) -> None:
        self.store = CasStore(root)
        self.store.root.mkdir(parents=True, exist_ok=True)
        # 协调状态（锁表 / 审阅表）默认放在 CAS 根目录下的 coord/；members 可指向仓库的 members.json
        self.coord_root = Path(coord_root) if coord_root is not None else self.store.root / "coord"
        self.coord = CoordStore(self.coord_root, members=members)
        # 每用户登录令牌：显式传入的用户文件 / UserStore，或 <coord-root>/users.json 存在时自动启用
        store = load_users(self.coord_root / USERS_FILE, users)
        self._state = _ServerState(
            store=self.store,
            coord=self.coord,
            token=token or None,
            users=store,
            max_chunk_bytes=max_chunk_bytes,
            max_manifest_bytes=max_manifest_bytes,
            max_coord_bytes=max_coord_bytes,
            verbose=verbose,
        )
        self._host = host
        self._port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def users_store(self) -> UserStore | None:
        """每用户令牌存储；未启用时为 None。"""
        return self._state.users

    @property
    def user_tokens(self) -> bool:
        """是否启用每用户登录令牌。"""
        return self._state.users is not None

    @property
    def auth_required(self) -> bool:
        """是否需要凭证（共享令牌或每用户令牌任意一种）。"""
        return bool(self._state.token or self._state.users is not None)

    def _build(self) -> ThreadingHTTPServer:
        handler = functools.partial(_CasHandler, state=self._state)
        httpd = ThreadingHTTPServer((self._host, self._port), handler)
        httpd.daemon_threads = True
        return httpd

    @property
    def host(self) -> str:
        if self._httpd is not None:
            return str(self._httpd.server_address[0])
        return self._host

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._port

    @property
    def url(self) -> str:
        host = self.host
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return f"http://{host}:{self.port}"

    def start(self) -> "CasHttpServer":
        """后台线程启动（测试 / 嵌入用）；绑定端口后立即可用。"""
        if self._httpd is not None:
            return self
        self._httpd = self._build()
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name="zcwt-cas-http",
        )
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        """在当前线程阻塞服务（CLI `zcwt cas serve` 用）。"""
        if self._httpd is None:
            self._httpd = self._build()
        self._httpd.serve_forever(poll_interval=0.2)

    def wait(self) -> None:
        """等待后台线程结束（配合 start() 使用）。"""
        if self._thread is not None:
            self._thread.join()

    def stop(self) -> None:
        """停止后台线程并关闭监听（配合 start() 使用）。"""
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def close(self) -> None:
        """只关闭监听套接字（serve_forever 退出后调用）。"""
        if self._httpd is not None:
            self._httpd.server_close()
            self._httpd = None
