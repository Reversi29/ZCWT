# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""资产独占锁：协作期间防止他人同时修改同一资产。

锁状态保存在本地 .zcwt/locks.json（不入库）：锁是协调状态，不是历史。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


class LockError(RuntimeError):
    """加锁 / 解锁失败。"""


@dataclass(frozen=True)
class Lock:
    asset: str
    owner: str
    reason: str = ""
    created: str = ""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class LockManager:
    """本地锁表（JSON 文件）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict[str, dict[str, str]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict[str, dict[str, str]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    @staticmethod
    def _to_lock(asset: str, raw: dict[str, str]) -> Lock:
        return Lock(
            asset=asset,
            owner=str(raw.get("owner", "")),
            reason=str(raw.get("reason", "")),
            created=str(raw.get("created", "")),
        )

    def get(self, asset: str) -> Lock | None:
        raw = self._load().get(asset)
        return self._to_lock(asset, raw) if raw else None

    def all(self) -> list[Lock]:
        return [self._to_lock(asset, raw) for asset, raw in sorted(self._load().items())]

    def acquire(self, asset: str, owner: str, reason: str = "") -> Lock:
        data = self._load()
        current = data.get(asset)
        if current and current.get("owner") != owner:
            raise LockError(f"资产 {asset} 已被 {current.get('owner')} 锁定")
        raw = {"owner": owner, "reason": reason, "created": _now()}
        data[asset] = raw
        self._save(data)
        return self._to_lock(asset, raw)

    def release(self, asset: str) -> Lock:
        data = self._load()
        raw = data.pop(asset, None)
        if raw is None:
            raise LockError(f"资产 {asset} 未锁定")
        self._save(data)
        return self._to_lock(asset, raw)
