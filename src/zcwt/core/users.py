# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""每用户访问令牌：令牌 → 操作者绑定（仓库服务的登录鉴权）。

令牌文件：默认 <repo>/.zcwt/users.json（在 .gitignore 里，不入库、不随仓库分发）
    {"version": 1, "users": {"alice": {"hash": "sha256:<hex>"}, ...}}

- 只保存令牌的 SHA-256 摘要；令牌本身只在生成时显示一次（zcwt user add / rotate）。
- 令牌要求高熵（缺省用 secrets.token_urlsafe 生成，前缀 zcwt_）；校验时用
  hmac.compare_digest 逐个比对摘要，不提前返回。
- 文件改动（增删用户、轮换令牌）无需重启仓库服务：按 mtime / 大小自动重载；
  文件被改坏时保留上一次成功加载的快照，不会让鉴权整体失效。
- 角色不在这里：成员与角色仍由 members.json（Policy）管理，令牌只回答「你是谁」。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile
from pathlib import Path

USERS_FILE = "users.json"
USERS_ENV = "ZCWT_WEB_USERS"  # 仓库服务（zcwt serve）的用户令牌文件
COORD_USERS_ENV = "ZCWT_COORD_USERS"  # 协调服务（zcwt cas serve）的用户令牌文件
TOKEN_PREFIX = "zcwt_"
HASH_PREFIX = "sha256:"
MAX_NAME_LEN = 128
MIN_TOKEN_LEN = 16

_UNSET = object()


class UserStoreError(RuntimeError):
    """用户令牌文件或用户名 / 令牌不合法。"""


def load_users(default_path: str | Path, users: str | Path | "UserStore" | None = None) -> "UserStore | None":
    """确定每用户令牌存储（仓库服务与协调服务共用）。

    - `users` 是 UserStore：直接用；
    - `users` 是路径：文件必须存在（否则 ValueError），按该文件加载；
    - `users` 为 None：`default_path` 存在时自动启用，否则返回 None（不启用每用户令牌）。
    文件存在但内容不合法时抛 UserStoreError。
    """
    if isinstance(users, UserStore):
        store = users
    elif users is None:
        candidate = UserStore(default_path)
        if not candidate.path.is_file():
            return None
        store = candidate
    else:
        path = Path(users)
        if not path.is_file():
            raise ValueError(f"用户令牌文件不存在：{path}")
        store = UserStore(path)
    if store.error:
        raise UserStoreError(store.error)
    return store


def valid_name(name: str) -> bool:
    """用户名（= 操作者名）规则：非空、不超过 128 字符、不含控制字符。"""
    return bool(name) and len(name) <= MAX_NAME_LEN and not any(ord(ch) < 32 for ch in name)


def hash_token(token: str) -> str:
    return HASH_PREFIX + hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(24)


def _check_token(token: str, taken: dict[str, str], *, skip: str | None = None) -> None:
    if len(token) < MIN_TOKEN_LEN:
        raise UserStoreError(f"令牌太短：至少 {MIN_TOKEN_LEN} 个字符")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in token):
        raise UserStoreError("令牌只能包含可见 ASCII 字符（不含空白）")
    digest = hash_token(token)
    for name, other in taken.items():
        if name != skip and hmac.compare_digest(digest, other):
            raise UserStoreError(f"该令牌已被用户 {name} 使用")


class UserStore:
    """用户令牌文件（.zcwt/users.json）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._stamp: object = _UNSET
        self._users: dict[str, str] = {}
        self._error: str | None = None

    @classmethod
    def default(cls, root: str | Path) -> "UserStore":
        return cls(Path(root) / ".zcwt" / USERS_FILE)

    # ---- 读取 ----

    @property
    def error(self) -> str | None:
        """最近一次加载失败的原因（文件格式不合法等）；成功加载后为 None。"""
        self._refresh()
        return self._error

    def _stamp_now(self) -> tuple[int, int] | None:
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return (stat.st_mtime_ns, stat.st_size)

    def _load(self) -> dict[str, str]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise UserStoreError(f"无法读取用户令牌文件 {self.path}：{exc}") from exc
        raw = data.get("users") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            raise UserStoreError(f"用户令牌文件格式不合法（缺少 users 对象）：{self.path}")
        users: dict[str, str] = {}
        for name, entry in raw.items():
            digest = entry.get("hash") if isinstance(entry, dict) else None
            if not isinstance(name, str) or not valid_name(name):
                raise UserStoreError(f"用户令牌文件中的用户名不合法：{name!r}")
            if not isinstance(digest, str) or not digest.startswith(HASH_PREFIX):
                raise UserStoreError(f"用户 {name!r} 的令牌摘要不合法")
            users[name] = digest
        return users

    def _refresh(self) -> None:
        stamp = self._stamp_now()
        if stamp == self._stamp:
            return
        try:
            users = {} if stamp is None else self._load()
        except UserStoreError as exc:
            # 保留上一次成功加载的快照，下次请求再试
            self._error = str(exc)
            return
        self._stamp = stamp
        self._users = users
        self._error = None

    def names(self) -> list[str]:
        self._refresh()
        return sorted(self._users)

    def has_users(self) -> bool:
        self._refresh()
        return bool(self._users)

    def resolve(self, token: str) -> str | None:
        """按令牌找用户；找不到返回 None。"""
        if not token:
            return None
        self._refresh()
        digest = hash_token(token)
        found: str | None = None
        for name, expected in self._users.items():
            if hmac.compare_digest(digest, expected):
                found = name  # 不提前返回：耗时与用户数量无关
        return found

    # ---- 写入 ----

    def _write(self, users: dict[str, str]) -> None:
        payload = {"version": 1, "users": {name: {"hash": users[name]} for name in sorted(users)}}
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".users-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._stamp = self._stamp_now()
        self._users = dict(users)
        self._error = None

    def add(self, name: str, token: str | None = None) -> str:
        """添加用户；不给 token 时随机生成。返回令牌明文（只此一次）。"""
        self._refresh()
        if not valid_name(name) or name != name.strip():
            raise UserStoreError(f"用户名不合法：{name!r}")
        if name in self._users:
            raise UserStoreError(f"用户已存在：{name}（轮换令牌请用 rotate）")
        chosen = token if token is not None else generate_token()
        _check_token(chosen, self._users)
        self._write({**self._users, name: hash_token(chosen)})
        return chosen

    def rotate(self, name: str, token: str | None = None) -> str:
        """轮换用户令牌：旧令牌立即失效。返回新令牌明文。"""
        self._refresh()
        if name not in self._users:
            raise UserStoreError(f"用户不存在：{name}")
        chosen = token if token is not None else generate_token()
        _check_token(chosen, self._users, skip=name)
        self._write({**self._users, name: hash_token(chosen)})
        return chosen

    def remove(self, name: str) -> None:
        self._refresh()
        if name not in self._users:
            raise UserStoreError(f"用户不存在：{name}")
        users = dict(self._users)
        del users[name]
        self._write(users)
