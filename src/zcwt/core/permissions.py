# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""权限：角色 → 动作的 RBAC 策略。

角色：owner > maintainer > contributor > viewer。
策略文件：仓库根目录 members.json（纳入 Git 版本控制）：
    {"version": 1, "members": {"alice": "owner", "bob": "maintainer"}}
没有 members.json 时视为单用户本地模式，所有动作放行。
"""

from __future__ import annotations

import json
from pathlib import Path

ROLES = ("viewer", "contributor", "maintainer", "owner")
ACTIONS = ("read", "commit", "lock", "unlock.any", "review.open", "review.comment", "review.decide", "admin")
MEMBERS_FILE = "members.json"

_ROLE_ACTIONS: dict[str, frozenset[str]] = {
    "viewer": frozenset({"read"}),
    "contributor": frozenset({"read", "commit", "lock", "review.open", "review.comment"}),
    "maintainer": frozenset(
        {
            "read",
            "commit",
            "lock",
            "unlock.any",
            "review.open",
            "review.comment",
            "review.decide",
        }
    ),
    "owner": frozenset(
        {
            "read",
            "commit",
            "lock",
            "unlock.any",
            "review.open",
            "review.comment",
            "review.decide",
            "admin",
        }
    ),
}


class PermissionDenied(RuntimeError):
    """当前用户无权执行该动作。"""


class Policy:
    """仓库级成员策略（members.json）。"""

    def __init__(self, root: Path, members_path: str | Path | None = None) -> None:
        self.root = Path(root)
        # 默认读 <root>/members.json；协调服务端可用 members_path 直接指向仓库里的 members.json
        self._path = Path(members_path) if members_path is not None else self.root / MEMBERS_FILE

    @property
    def path(self) -> Path:
        return self._path

    def exists(self) -> bool:
        return self.path.is_file()

    def members(self) -> dict[str, str]:
        if not self.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        raw = data.get("members") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            return {}
        return {str(name): str(role) for name, role in raw.items() if role in ROLES}

    def role_of(self, actor: str) -> str | None:
        return self.members().get(actor)

    def permissions(self, actor: str) -> list[str]:
        """该操作者允许的全部动作（单用户模式返回全部）。"""
        return [action for action in ACTIONS if self.allowed(actor, action)]

    def allowed(self, actor: str, action: str) -> bool:
        if not self.exists():
            return True  # 单用户本地模式
        role = self.role_of(actor) or "viewer"
        return action in _ROLE_ACTIONS[role]

    def require(self, actor: str, action: str) -> None:
        if self.allowed(actor, action):
            return
        role = self.role_of(actor)
        who = f"{actor!r}（{role}）" if role else f"{actor!r}（未登记）"
        raise PermissionDenied(f"用户 {who} 无权执行 {action}")

    def add_member(self, actor: str, name: str, role: str) -> dict[str, str]:
        if role not in ROLES:
            raise PermissionDenied(f"未知角色：{role!r}")
        members = self.members()
        if self.exists():
            self.require(actor, "admin")
        else:
            # 首次建立策略：调用者自动成为 owner
            members.setdefault(actor, "owner")
        members[name] = role
        self.save(members)
        return members

    def remove_member(self, actor: str, name: str) -> dict[str, str]:
        members = self.members()
        if self.exists():
            self.require(actor, "admin")
        if name not in members:
            raise PermissionDenied(f"成员不存在：{name!r}")
        if members.get(name) == "owner" and sum(1 for r in members.values() if r == "owner") == 1:
            raise PermissionDenied("不能移除最后一位 owner")
        del members[name]
        self.save(members)
        return members

    def save(self, members: dict[str, str]) -> None:
        payload = {"version": 1, "members": dict(sorted(members.items()))}
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
