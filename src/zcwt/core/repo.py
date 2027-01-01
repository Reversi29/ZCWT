# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""本地仓库：Git 存配方与指针，CAS 存快照。

仓库工作区布局：
    assets/<asset_id>/recipe.json    配方 IR（文本，可 diff）
    assets/<asset_id>/snapshot.zcwt  快照指针（version / oid / size）
    .zcwt/cas/                       本地 CAS（被 .gitignore 忽略）
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zcwt.core.cas import CasStore
from zcwt.core.replay import replay
from zcwt.ir.diff import diff_documents
from zcwt.ir.validate import ValidationError, validate_document
from zcwt.sdk.kernel import Kernel

ASSET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
POINTER_VERSION = "zcwt-cas/v1"
_IDENTITY = ("-c", "user.name=zcwt", "-c", "user.email=zcwt@localhost")


class RepoError(RuntimeError):
    """仓库操作失败。"""


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    message: str
    asset: str | None = None
    rebuild_hash: str | None = None


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    rebuild_hash: str
    stored_hash: str
    degraded: tuple[str, ...] = ()
    unresolved: tuple[str, ...] = ()


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RepoError(f"git {' '.join(args)} 失败：{proc.stderr.strip()}")
    return proc.stdout


class Repo:
    """一个本地 ZCWT 仓库（底层是一个普通 Git 仓库）。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        if not (self.root / ".git").exists():
            raise RepoError(f"{self.root} 不是 ZCWT 仓库（缺少 .git）")
        self.cas = CasStore(self.root / ".zcwt" / "cas")

    @classmethod
    def init(cls, root: str | Path) -> "Repo":
        path = Path(root).resolve()
        path.mkdir(parents=True, exist_ok=True)
        _git(path, "init", "-q")
        gitignore = path / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(".zcwt/\n", encoding="utf-8")
        (path / ".zcwt" / "cas").mkdir(parents=True, exist_ok=True)
        return cls(path)

    # ---- 写 ----

    def commit_asset(self, asset_id: str, recipe: dict[str, Any], kernel: Kernel, message: str) -> CommitInfo:
        """重放配方 → 快照入 CAS → 配方与指针写入工作区 → git commit。"""
        if not ASSET_ID_RE.match(asset_id):
            raise RepoError(f"asset id 不合法：{asset_id!r}")
        errors = validate_document(recipe)
        if errors:
            raise ValidationError(errors)
        result = replay(recipe, kernel)
        if not result.ok:
            raise RepoError(f"重放未完成，unresolved 节点：{', '.join(result.unresolved)}")

        blob = self.cas.put_bytes(result.snapshot)
        asset_dir = self.root / "assets" / asset_id
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "recipe.json").write_text(
            json.dumps(recipe, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (asset_dir / "snapshot.zcwt").write_text(
            f"version {POINTER_VERSION}\noid {result.rebuild_hash}\nsize {blob.size}\n",
            encoding="utf-8",
        )

        _git(self.root, "add", "-A", "assets")
        if not _git(self.root, "status", "--porcelain", "--", "assets").strip():
            raise RepoError("没有变更可提交")
        _git(self.root, *_IDENTITY, "commit", "-q", "-m", message)
        sha = _git(self.root, "rev-parse", "HEAD").strip()
        return CommitInfo(sha=sha, message=message, asset=asset_id, rebuild_hash=result.rebuild_hash)

    # ---- 读 ----

    def log(self, asset_id: str | None = None, limit: int = 20) -> list[CommitInfo]:
        args = ["log", f"--format=%H%x1f%s", f"-n{limit}"]
        if asset_id:
            args += ["--", f"assets/{asset_id}"]
        try:
            out = _git(self.root, *args)
        except RepoError:
            return []  # 还没有任何提交
        infos: list[CommitInfo] = []
        for line in out.splitlines():
            if not line.strip():
                continue
            sha, _, message = line.partition("\x1f")
            infos.append(CommitInfo(sha=sha, message=message, asset=asset_id))
        return infos

    def read_recipe(self, asset_id: str, rev: str = "HEAD") -> dict[str, Any]:
        text = _git(self.root, "show", f"{rev}:assets/{asset_id}/recipe.json")
        return json.loads(text)

    def read_pointer(self, asset_id: str, rev: str = "HEAD") -> dict[str, str]:
        text = _git(self.root, "show", f"{rev}:assets/{asset_id}/snapshot.zcwt")
        info: dict[str, str] = {}
        for line in text.splitlines():
            if " " in line:
                key, _, value = line.partition(" ")
                info[key] = value.strip()
        return info

    def read_snapshot(self, asset_id: str, rev: str = "HEAD") -> bytes:
        oid = self.read_pointer(asset_id, rev)["oid"].removeprefix("sha256:")
        return self.cas.get_bytes(oid)

    # ---- 比较与校验 ----

    def diff(self, asset_id: str, rev_a: str = "HEAD~1", rev_b: str = "HEAD") -> dict[str, Any]:
        before = self.read_recipe(asset_id, rev_a)
        after = self.read_recipe(asset_id, rev_b)
        result = diff_documents(before, after)
        ptr_a = self.read_pointer(asset_id, rev_a)
        ptr_b = self.read_pointer(asset_id, rev_b)
        result["revs"] = {"from": rev_a, "to": rev_b}
        result["snapshot"] = {
            "before": ptr_a.get("oid"),
            "after": ptr_b.get("oid"),
            "changed": ptr_a.get("oid") != ptr_b.get("oid"),
        }
        return result

    def verify(self, asset_id: str, rev: str, kernel: Kernel) -> VerifyResult:
        recipe = self.read_recipe(asset_id, rev)
        pointer = self.read_pointer(asset_id, rev)
        result = replay(recipe, kernel)
        stored = pointer.get("oid", "")
        return VerifyResult(
            ok=(result.rebuild_hash == stored) and not result.unresolved,
            rebuild_hash=result.rebuild_hash,
            stored_hash=stored,
            degraded=result.degraded,
            unresolved=result.unresolved,
        )
