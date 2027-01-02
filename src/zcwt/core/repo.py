# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""本地仓库：Git 存配方、元数据与指针，CAS 存快照。

仓库工作区布局：
    assets/<asset_id>/recipe.json    配方 IR（文本，可 diff）
    assets/<asset_id>/meta.json      类型元数据（type / facets / identity / lineage）
    assets/<asset_id>/snapshot.zcwt  快照指针（version / oid / size）
    .zcwt/cas/                       本地 CAS（被 .gitignore 忽略）
    .zcwt/locks.json                 本地锁表（指定协调服务后改由服务端持有）
    .zcwt/reviews.json               本地审阅表（指定协调服务后改由服务端持有）
    .zcwt/coord-queue.json           协调服务离线队列（协调服务不可达时排队的写操作）

资产分两种：
- 配方资产（commit_asset）：recipe.json + snapshot.zcwt，diff 走 IR 语义 diff；
- 内容资产（commit_content）：meta.json + snapshot.zcwt，diff 走类型注册表的 facet 语义 diff。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zcwt.core.cas import CasStore, CorruptBlobError
from zcwt.core.coord import (
    COORD_ENV,
    TOKEN_ENV,
    CoordRemote,
    CoordUnreachable,
    OfflineQueue,
    RemoteLockManager,
    RemoteReviewManager,
)
from zcwt.core.locks import Lock, LockError, LockManager
from zcwt.core.permissions import MEMBERS_FILE, Policy
from zcwt.core.registry import TypeRegistry, default_registry
from zcwt.core.replay import rebuild_hash, replay
from zcwt.core.reviews import ReviewManager
from zcwt.ir.diff import diff_documents
from zcwt.ir.validate import ValidationError, validate_document
from zcwt.sdk.kernel import Kernel

ASSET_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
POINTER_VERSION = "zcwt-cas/v1"
_EMAIL_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


class RepoError(RuntimeError):
    """仓库操作失败。"""


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    message: str
    asset: str | None = None
    rebuild_hash: str | None = None
    content_hash: str | None = None
    type: str | None = None


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    rebuild_hash: str
    stored_hash: str
    degraded: tuple[str, ...] = ()
    unresolved: tuple[str, ...] = ()
    kind: str = "recipe"


def _git(root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RepoError(f"git {' '.join(args)} 失败：{proc.stderr.strip()}")
    return proc.stdout


def _git_ok(root: Path, *args: str) -> bool:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    return proc.returncode == 0


class Repo:
    """一个本地 ZCWT 仓库（底层是一个普通 Git 仓库）。"""

    def __init__(
        self,
        root: str | Path,
        registry: TypeRegistry | None = None,
        actor: str | None = None,
        coord: str | None = None,
        offline: bool = True,
    ) -> None:
        """offline：协调服务不可达时是否把锁 / 审阅写操作加入本地离线队列（.zcwt/coord-queue.json）。
        共享进程（如仓库服务）传 False，离线时直接报错而不是写入服务器上的队列文件。
        """
        self.root = Path(root).resolve()
        if not (self.root / ".git").exists():
            raise RepoError(f"{self.root} 不是 ZCWT 仓库（缺少 .git）")
        self.cas = CasStore(self.root / ".zcwt" / "cas")
        self.registry = registry if registry is not None else default_registry()
        self.actor = actor or os.environ.get("ZCWT_USER") or "local"
        self.policy = Policy(self.root)
        # 协调服务：指定后锁与审阅读写远端共享状态；未指定时用本地 .zcwt/*.json
        coord_url = coord or os.environ.get(COORD_ENV) or None
        self.coord_remote: CoordRemote | None = None
        self.offline_queue: OfflineQueue | None = None
        self.locks_store: LockManager | RemoteLockManager
        if coord_url:
            self.coord_remote = CoordRemote(coord_url, token=os.environ.get(TOKEN_ENV) or None)
            if offline:
                self.offline_queue = OfflineQueue(self.root / ".zcwt" / "coord-queue.json")
            self.locks_store = RemoteLockManager(self.coord_remote, self.actor, self.offline_queue)
        else:
            self.locks_store = LockManager(self.root / ".zcwt" / "locks.json")

    @classmethod
    def init(
        cls,
        root: str | Path,
        registry: TypeRegistry | None = None,
        actor: str | None = None,
    ) -> "Repo":
        path = Path(root).resolve()
        path.mkdir(parents=True, exist_ok=True)
        _git(path, "init", "-q")
        gitignore = path / ".gitignore"
        if not gitignore.exists():
            gitignore.write_text(".zcwt/\n", encoding="utf-8")
        (path / ".zcwt" / "cas").mkdir(parents=True, exist_ok=True)
        return cls(path, registry=registry, actor=actor)

    # ---- 写 ----

    @staticmethod
    def _write_pointer(asset_dir: Path, oid: str, size: int) -> None:
        (asset_dir / "snapshot.zcwt").write_text(
            f"version {POINTER_VERSION}\noid {oid}\nsize {size}\n",
            encoding="utf-8",
        )

    def _ident(self) -> tuple[str, ...]:
        """提交身份：作者名即 actor，邮箱由 actor 派生（非安全字符折叠为 -）。"""
        local = _EMAIL_SAFE_RE.sub("-", self.actor).strip("-") or "local"
        return ("-c", f"user.name={self.actor}", "-c", f"user.email={local}@zcwt.local")

    def commit_paths(self, paths: list[str], message: str) -> str:
        """只提交指定路径（相对仓库根）的变更，返回 commit sha；其他已暂存改动不随本次提交。"""
        _git(self.root, "add", "-A", "--", *paths)
        if not _git(self.root, "status", "--porcelain", "--", *paths).strip():
            raise RepoError("没有变更可提交")
        _git(self.root, *self._ident(), "commit", "-q", "-m", message, "--", *paths)
        return _git(self.root, "rev-parse", "HEAD").strip()

    def _commit(self, asset_id: str, message: str) -> str:
        return self.commit_paths(["assets"], message)

    def _ensure_unlocked(self, asset_id: str) -> None:
        lock = self.locks_store.get(asset_id)
        if lock is not None and lock.owner != self.actor:
            suffix = f"（{lock.reason}）" if lock.reason else ""
            raise RepoError(f"资产 {asset_id} 已被 {lock.owner} 锁定{suffix}")

    # ---- 锁 ----

    def lock_asset(self, asset_id: str, reason: str = "") -> Lock:
        self.policy.require(self.actor, "lock")
        return self.locks_store.acquire(asset_id, self.actor, reason)

    def unlock_asset(self, asset_id: str) -> Lock:
        try:
            lock = self.locks_store.get(asset_id)
        except CoordUnreachable:
            # 离线：读不到锁表，跳过本地预检（持有人 / unlock.any），由 release 入队、重放时服务端校验
            return self.locks_store.release(asset_id)
        if lock is None:
            raise LockError(f"资产 {asset_id} 未锁定")
        if lock.owner != self.actor:
            self.policy.require(self.actor, "unlock.any")
        return self.locks_store.release(asset_id)

    def locks(self) -> list[Lock]:
        return self.locks_store.all()

    def reviews(self) -> ReviewManager | RemoteReviewManager:
        """审阅表：默认本地 .zcwt/reviews.json；配置了协调服务时读写远端共享审阅。"""
        if self.coord_remote is not None:
            return RemoteReviewManager(self.coord_remote, self.policy, self.offline_queue)
        return ReviewManager(self.root / ".zcwt" / "reviews.json", self.policy)

    def commit_asset(self, asset_id: str, recipe: dict[str, Any], kernel: Kernel, message: str) -> CommitInfo:
        """重放配方 → 快照入 CAS → 配方与指针写入工作区 → git commit。"""
        if not ASSET_ID_RE.match(asset_id):
            raise RepoError(f"asset id 不合法：{asset_id!r}")
        self.policy.require(self.actor, "commit")
        self._ensure_unlocked(asset_id)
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
        self._write_pointer(asset_dir, result.rebuild_hash, blob.size)
        stale = asset_dir / "meta.json"
        if stale.exists():
            stale.unlink()

        sha = self._commit(asset_id, message)
        return CommitInfo(sha=sha, message=message, asset=asset_id, rebuild_hash=result.rebuild_hash)

    def _write_content(self, asset_id: str, data: bytes, type_id: str) -> str:
        """写入一个内容资产的 CAS、meta 与指针，返回内容哈希（不提交 git）。"""
        blob = self.cas.put_bytes(data)
        content_hash = rebuild_hash(data)
        model = self.registry.extract(type_id, data)
        meta = {
            "type": type_id,
            "facets": list(self.registry.effective_facets(type_id)),
            "identity": self.registry.identity(type_id, model, content_hash),
            "lineage": [],
        }

        asset_dir = self.root / "assets" / asset_id
        asset_dir.mkdir(parents=True, exist_ok=True)
        (asset_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self._write_pointer(asset_dir, content_hash, blob.size)
        stale = asset_dir / "recipe.json"
        if stale.exists():
            stale.unlink()
        return content_hash

    def commit_content(self, asset_id: str, data: bytes, type_id: str, message: str) -> CommitInfo:
        """按类型提交原始内容：内容入 CAS，meta 记录类型与身份，diff 走类型注册表。"""
        if not ASSET_ID_RE.match(asset_id):
            raise RepoError(f"asset id 不合法：{asset_id!r}")
        self.policy.require(self.actor, "commit")
        self._ensure_unlocked(asset_id)
        self.registry.get(type_id)  # 未知类型由注册表抛 RegistryError

        content_hash = self._write_content(asset_id, data, type_id)
        sha = self._commit(asset_id, message)
        return CommitInfo(
            sha=sha,
            message=message,
            asset=asset_id,
            content_hash=content_hash,
            type=type_id,
        )

    def commit_contents(
        self, items: list[tuple[str, bytes, str]], message: str
    ) -> list[CommitInfo]:
        """批量提交多个内容资产到同一个 commit。items 为 (asset_id, data, type_id)。"""
        self.policy.require(self.actor, "commit")
        if not items:
            raise RepoError("没有可提交的内容")
        results: list[CommitInfo] = []
        for asset_id, data, type_id in items:
            if not ASSET_ID_RE.match(asset_id):
                raise RepoError(f"asset id 不合法：{asset_id!r}")
            self._ensure_unlocked(asset_id)
            self.registry.get(type_id)
            content_hash = self._write_content(asset_id, data, type_id)
            results.append(
                CommitInfo(
                    sha="",
                    message=message,
                    asset=asset_id,
                    content_hash=content_hash,
                    type=type_id,
                )
            )
        sha = self._commit("", message)
        return [
            CommitInfo(
                sha=sha,
                message=info.message,
                asset=info.asset,
                content_hash=info.content_hash,
                type=info.type,
            )
            for info in results
        ]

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

    def has_rev(self, rev: str) -> bool:
        """版本是否可解析为一个 commit。"""
        return _git_ok(self.root, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}")

    def _require_rev(self, rev: str) -> None:
        if not self.has_rev(rev):
            raise RepoError(f"未知版本：{rev}")

    def has_commits(self) -> bool:
        """仓库是否已有至少一个提交。"""
        return self.has_rev("HEAD")

    def head(self) -> str | None:
        """当前 HEAD 的 commit sha；还没有任何提交时返回 None。"""
        if not self.has_commits():
            return None
        return _git(self.root, "rev-parse", "HEAD").strip()

    def branch(self) -> str | None:
        """当前分支名；分离头指针或还没有提交时返回 None。"""
        proc = subprocess.run(
            ["git", "-C", str(self.root), "symbolic-ref", "--short", "-q", "HEAD"],
            capture_output=True,
            text=True,
        )
        name = proc.stdout.strip()
        return name if proc.returncode == 0 and name else None

    def assets(self, rev: str = "HEAD") -> list[str]:
        """列出某个版本下存在的资产 id（升序）。

        只认带 recipe.json 或 meta.json 的 assets/<id>/ 目录；还没有任何提交且 rev 为 HEAD 时返回空列表。
        """
        if not self.has_rev(rev):
            if rev == "HEAD":
                return []
            raise RepoError(f"未知版本：{rev}")
        try:
            out = _git(self.root, "ls-tree", "--name-only", rev, "assets/")
        except RepoError:
            return []  # 该版本下还没有 assets/ 目录
        ids: list[str] = []
        for line in out.splitlines():
            name = line.strip().rstrip("/")
            if not name.startswith("assets/"):
                continue
            asset_id = name[len("assets/") :]
            if "/" in asset_id or not ASSET_ID_RE.match(asset_id):
                continue
            if self._has_path(rev, f"assets/{asset_id}/recipe.json") or self._has_path(
                rev, f"assets/{asset_id}/meta.json"
            ):
                ids.append(asset_id)
        return sorted(ids)

    def _has_path(self, rev: str, relpath: str) -> bool:
        return _git_ok(self.root, "cat-file", "-e", f"{rev}:{relpath}")

    def kind(self, asset_id: str, rev: str = "HEAD") -> str:
        """资产种类：recipe（配方）或 content（按类型提交的内容）。"""
        if self._has_path(rev, f"assets/{asset_id}/recipe.json"):
            return "recipe"
        if self._has_path(rev, f"assets/{asset_id}/meta.json"):
            return "content"
        raise RepoError(f"资产 {asset_id} 在 {rev} 不存在，或没有配方/元数据")

    def read_recipe(self, asset_id: str, rev: str = "HEAD") -> dict[str, Any]:
        text = _git(self.root, "show", f"{rev}:assets/{asset_id}/recipe.json")
        return json.loads(text)

    def read_meta(self, asset_id: str, rev: str = "HEAD") -> dict[str, Any] | None:
        """读取内容资产的类型元数据；配方资产返回 None。"""
        if not self._has_path(rev, f"assets/{asset_id}/meta.json"):
            return None
        text = _git(self.root, "show", f"{rev}:assets/{asset_id}/meta.json")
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

    def export_snapshot(self, asset_id: str, path: str | Path, rev: str = "HEAD") -> int:
        """把版本的快照流式导出为文件：逐块校验、写入临时文件、校验通过后原子替换，不整份读入内存。"""
        oid = self.read_pointer(asset_id, rev)["oid"].removeprefix("sha256:")
        return self.cas.get_to_file(oid, path)

    # ---- 比较与校验 ----

    def diff(self, asset_id: str, rev_a: str = "HEAD~1", rev_b: str = "HEAD") -> dict[str, Any]:
        self._require_rev(rev_a)
        self._require_rev(rev_b)
        kind_a = self.kind(asset_id, rev_a)
        kind_b = self.kind(asset_id, rev_b)

        if kind_a != kind_b:
            # 配方资产与内容资产之间切换：退化为快照级比较
            result = self._diff_by_snapshot(asset_id, rev_a, rev_b)
        elif kind_b == "recipe":
            result = diff_documents(
                self.read_recipe(asset_id, rev_a),
                self.read_recipe(asset_id, rev_b),
            )
        else:
            result = self._diff_content(asset_id, rev_a, rev_b)

        ptr_a = self.read_pointer(asset_id, rev_a)
        ptr_b = self.read_pointer(asset_id, rev_b)
        result["revs"] = {"from": rev_a, "to": rev_b}
        result["snapshot"] = {
            "before": ptr_a.get("oid"),
            "after": ptr_b.get("oid"),
            "changed": ptr_a.get("oid") != ptr_b.get("oid"),
        }
        return result

    def _diff_by_snapshot(
        self,
        asset_id: str,
        rev_a: str,
        rev_b: str,
        type_id: str | None = None,
        degraded: tuple[str, ...] | list[str] = (),
    ) -> dict[str, Any]:
        """内容级比较：只比较两版快照的内容哈希。"""
        oid_a = self.read_pointer(asset_id, rev_a).get("oid")
        oid_b = self.read_pointer(asset_id, rev_b).get("oid")
        changes: list[dict[str, Any]] = []
        if oid_a != oid_b:
            changes.append({"kind": "content.changed", "before": oid_a, "after": oid_b})
        return {
            "strategy": "content",
            "type": type_id,
            "facets": [],
            "degraded_facets": list(degraded),
            "changes": changes,
            "summary": {"total": len(changes)},
        }

    def _diff_content(self, asset_id: str, rev_a: str, rev_b: str) -> dict[str, Any]:
        meta_a = self.read_meta(asset_id, rev_a)
        meta_b = self.read_meta(asset_id, rev_b)
        meta = meta_b or meta_a
        if meta is None:
            raise RepoError(f"资产 {asset_id} 缺少类型元数据")
        type_id = meta["type"]

        data_a = self.read_snapshot(asset_id, rev_a)
        data_b = self.read_snapshot(asset_id, rev_b)
        model_a = self.registry.extract(type_id, data_a)
        model_b = self.registry.extract(type_id, data_b)

        if model_a is not None and model_b is not None:
            result = self.registry.diff(type_id, model_a, model_b)
            if result["strategy"] == "content":
                result = self._diff_by_snapshot(
                    asset_id, rev_a, rev_b, type_id, self.registry.effective_facets(type_id)
                )
        else:
            # 任一侧没有可用语义模型：快照兜底
            result = self._diff_by_snapshot(
                asset_id, rev_a, rev_b, type_id, self.registry.effective_facets(type_id)
            )

        if meta_a is not None and meta_a.get("type") != type_id:
            result["changes"].insert(
                0, {"kind": "type.changed", "before": meta_a.get("type"), "after": type_id}
            )
            result["summary"]["total"] = len(result["changes"])
        return result

    def verify(self, asset_id: str, rev: str, kernel: Kernel | None = None) -> VerifyResult:
        self._require_rev(rev)
        kind = self.kind(asset_id, rev)
        if kind == "content":
            pointer = self.read_pointer(asset_id, rev)
            stored = pointer.get("oid", "")
            try:
                # 流式校验：逐块校验并边读边算整体 sha256，不把整份内容拼进内存
                actual = self.cas.verify_blob(stored.removeprefix("sha256:"))
            except (FileNotFoundError, CorruptBlobError):
                return VerifyResult(ok=False, rebuild_hash="", stored_hash=stored, kind="content")
            digest = "sha256:" + actual
            return VerifyResult(ok=digest == stored, rebuild_hash=digest, stored_hash=stored, kind="content")

        if kernel is None:
            raise RepoError("配方资产校验需要内核")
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
            kind="recipe",
        )
