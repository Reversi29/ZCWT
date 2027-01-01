# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""CAS 远程同步：把 Git 提交引用的快照块推到远端 / 从远端补齐本地。

协调层（提交、分支、权限、审阅）仍由 Git 远端作为权威；本模块只负责内容层：
- 每个资产提交的 snapshot.zcwt 记录 blob oid（整份内容的 sha256）；
- blob 由内容定义分块的块组成，块哈希即 sha256，天然可做缺块协商与块级去重；
- push：对指定版本引用的每个 blob，先问远端缺哪些块，只上传缺的块，再补清单；
- pull / fetch：对版本引用的每个 blob，本地没有就从远端取清单与缺的块，校验后落盘；
- gc：删除不被任何 ref 历史引用的 blob 与块。

远端有两种形态，上层逻辑不变：
- 本地目录（网络盘 / 挂载点），布局与本地 CAS 相同，由 CasRemote 封装；
- HTTP 端点（http:// 或 https:// 地址），由 cas_http.HttpCasRemote 封装，服务端为 `zcwt cas serve`。
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

from zcwt.core.cas import CasStore, CorruptBlobError
from zcwt.core.repo import Repo, RepoError, _git

if TYPE_CHECKING:  # 运行时按需导入，避免与 cas_http 循环引用
    from zcwt.core.cas_http import HttpCasRemote


class SyncError(RuntimeError):
    """远程同步失败。"""


@dataclass(frozen=True)
class TransferStats:
    """一次块传输的统计。"""

    blobs: int = 0  # 涉及的 blob 数（去重）
    blobs_sent: int = 0  # 实际传输的 blob 数
    blobs_skipped: int = 0  # 对方/本地已有完整 blob 而跳过的数量
    chunks: int = 0  # 涉及的块引用总数
    chunks_sent: int = 0
    chunks_skipped: int = 0  # 对方/本地已有而省掉的块
    bytes_sent: int = 0
    oids: tuple[str, ...] = ()


@dataclass(frozen=True)
class GcStats:
    keep_oids: int
    blobs_removed: int
    chunks_removed: int
    bytes_freed: int
    chunks_kept: int
    dry_run: bool = False


@dataclass(frozen=True)
class PushResult:
    branch: str
    stats: TransferStats
    git_output: str = ""
    git_pushed: bool = False


@dataclass(frozen=True)
class PullResult:
    branch: str
    stats: TransferStats
    git_output: str = ""
    git_pulled: bool = False


@dataclass(frozen=True)
class FetchResult:
    branch: str
    stats: TransferStats
    git_output: str = ""
    git_fetched: bool = False


class CasRemote:
    """远端 CAS（v0.1：本地目录，布局与 CasStore 相同）。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.store = CasStore(self.root)

    @property
    def exists(self) -> bool:
        return self.root.is_dir()

    def require_exists(self) -> None:
        if not self.exists:
            raise SyncError(f"CAS 远端不存在：{self.root}")

    def has_blob(self, oid: str) -> bool:
        return self.store.has(oid)

    def has_chunk(self, h: str) -> bool:
        return self.store.has_chunk(h)

    def manifest(self, oid: str) -> dict | None:
        return self.store.manifest(oid)

    def write_manifest(self, oid: str, size: int, chunks: list[str]) -> None:
        self.store.write_manifest(oid, size, chunks)

    def put_chunk(self, h: str, data: bytes) -> bool:
        return self.store.put_chunk(h, data)

    def get_chunk(self, h: str) -> bytes:
        return self.store.get_chunk(h)


def _as_remote(remote: CasRemote | HttpCasRemote | str | Path) -> CasRemote | HttpCasRemote:
    """把远端描述归一为远端对象：CasRemote 原样、http(s):// 地址转 HttpCasRemote、其余当本地目录。"""
    if isinstance(remote, CasRemote):
        return remote
    from zcwt.core.cas_http import HttpCasRemote, is_http_url

    if isinstance(remote, HttpCasRemote):
        return remote
    if isinstance(remote, str) and is_http_url(remote):
        return HttpCasRemote(remote, token=os.environ.get("ZCWT_CAS_TOKEN") or None)
    return CasRemote(remote)


def _pointers_at(repo: Repo, rev: str) -> dict[str, str]:
    """版本 rev 下所有资产的指针：asset_id → oid（不含 sha256: 前缀）。"""
    try:
        out = _git(repo.root, "ls-tree", "-r", "--name-only", rev, "assets")
    except RepoError as exc:
        raise SyncError(f"无法读取版本 {rev} 的资产列表：{exc}") from exc
    oids: dict[str, str] = {}
    for line in out.splitlines():
        parts = line.split("/")
        if len(parts) != 3 or parts[0] != "assets" or parts[2] != "snapshot.zcwt":
            continue
        text = _git(repo.root, "show", f"{rev}:{line}")
        for pl in text.splitlines():
            if pl.startswith("oid "):
                oid = pl[4:].strip().removeprefix("sha256:")
                if oid:
                    oids[parts[1]] = oid
    return oids


def oids_at(repo: Repo, rev: str = "HEAD") -> list[str]:
    """版本 rev 下所有资产引用的 blob oid（去重排序）。"""
    return sorted(set(_pointers_at(repo, rev).values()))


# ---- 块级传输 ----


def push_cas(repo: Repo, remote: CasRemote | HttpCasRemote | str | Path, rev: str = "HEAD") -> TransferStats:
    """把版本 rev 引用的所有 blob 推到远端：只上传远端缺的块。"""
    rem = _as_remote(remote)
    wanted: dict[str, str] = {}
    for asset_id, oid in sorted(_pointers_at(repo, rev).items()):
        wanted.setdefault(oid, asset_id)

    blobs = len(wanted)
    blobs_sent = blobs_skipped = 0
    chunks = chunks_sent = chunks_skipped = bytes_sent = 0
    for oid, asset_id in sorted(wanted.items()):
        manifest = repo.cas.manifest(oid)
        if manifest is None:
            raise SyncError(f"本地缺少 blob {oid}（资产 {asset_id} 的指针指向它）")
        chunk_list = list(manifest["chunks"])
        chunks += len(chunk_list)
        missing = [h for h in chunk_list if not rem.has_chunk(h)]
        chunks_skipped += len(chunk_list) - len(missing)
        if not missing and rem.has_blob(oid):
            blobs_skipped += 1
            continue
        for h in missing:
            try:
                data = repo.cas.get_chunk(h)
            except (FileNotFoundError, CorruptBlobError) as exc:
                raise SyncError(f"读取本地块 {h} 失败：{exc}") from exc
            rem.put_chunk(h, data)
            chunks_sent += 1
            bytes_sent += len(data)
        if not rem.has_blob(oid):
            rem.write_manifest(oid, int(manifest["size"]), chunk_list)
        blobs_sent += 1
    return TransferStats(
        blobs=blobs,
        blobs_sent=blobs_sent,
        blobs_skipped=blobs_skipped,
        chunks=chunks,
        chunks_sent=chunks_sent,
        chunks_skipped=chunks_skipped,
        bytes_sent=bytes_sent,
        oids=tuple(sorted(wanted)),
    )


def pull_cas(repo: Repo, remote: CasRemote | HttpCasRemote | str | Path, revs: Iterable[str]) -> TransferStats:
    """把若干版本引用的 blob 补到本地：本地缺的块从远端取，校验后落盘。"""
    rem = _as_remote(remote)
    rem.require_exists()
    needed: dict[str, str] = {}
    for rev in revs:
        for asset_id, oid in sorted(_pointers_at(repo, rev).items()):
            needed.setdefault(oid, asset_id)

    blobs = len(needed)
    blobs_sent = blobs_skipped = 0
    chunks = chunks_sent = chunks_skipped = bytes_sent = 0
    for oid, asset_id in sorted(needed.items()):
        if repo.cas.has(oid):
            manifest = repo.cas.manifest(oid)
            chunks += len(manifest["chunks"]) if manifest else 0
            blobs_skipped += 1
            continue
        manifest = rem.manifest(oid)
        if manifest is None:
            raise SyncError(
                f"远端缺少 blob {oid}（资产 {asset_id} 的指针指向它）；请先在拥有该内容的仓库执行 push"
            )
        chunk_list = list(manifest["chunks"])
        chunks += len(chunk_list)
        missing = [h for h in chunk_list if not repo.cas.has_chunk(h)]
        chunks_skipped += len(chunk_list) - len(missing)
        for h in missing:
            try:
                data = rem.get_chunk(h)
            except (FileNotFoundError, CorruptBlobError) as exc:
                raise SyncError(f"从远端读取块 {h} 失败：{exc}") from exc
            try:
                repo.cas.put_chunk(h, data)
            except CorruptBlobError as exc:
                raise SyncError(f"块 {h} 校验失败：{exc}") from exc
            chunks_sent += 1
            bytes_sent += len(data)
        repo.cas.write_manifest(oid, int(manifest["size"]), chunk_list)
        try:
            repo.cas.verify_blob(oid)  # 流式整体校验，不把整份内容拼进内存
        except CorruptBlobError as exc:
            repo.cas.remove_blob(oid)  # 不留半成品清单
            raise SyncError(f"blob {oid} 校验失败：{exc}") from exc
        blobs_sent += 1
    return TransferStats(
        blobs=blobs,
        blobs_sent=blobs_sent,
        blobs_skipped=blobs_skipped,
        chunks=chunks,
        chunks_sent=chunks_sent,
        chunks_skipped=chunks_skipped,
        bytes_sent=bytes_sent,
        oids=tuple(sorted(needed)),
    )


# ---- 垃圾回收 ----


def _rev_list(repo: Repo, spec: str) -> list[str]:
    try:
        out = _git(repo.root, "rev-list", spec)
    except RepoError:
        return []
    return [line.strip() for line in out.splitlines() if line.strip()]


def _all_revs(repo: Repo) -> list[str]:
    return _rev_list(repo, "--all")


def gc(repo: Repo, dry_run: bool = False) -> GcStats:
    """删除不被任何 ref 历史引用的 blob 清单与块。"""
    keep_oids: set[str] = set()
    for rev in _all_revs(repo):
        keep_oids.update(_pointers_at(repo, rev).values())

    keep_chunks: set[str] = set()
    for oid in keep_oids:
        manifest = repo.cas.manifest(oid)
        if manifest is not None:
            keep_chunks.update(manifest["chunks"])

    blobs_removed = 0
    for oid in repo.cas.all_oids():
        if oid in keep_oids:
            continue
        blobs_removed += 1
        if not dry_run:
            repo.cas.remove_blob(oid)

    chunks_removed = bytes_freed = 0
    for h in repo.cas.all_chunks():
        if h in keep_chunks:
            continue
        chunks_removed += 1
        bytes_freed += repo.cas.chunk_size(h)
        if not dry_run:
            repo.cas.remove_chunk(h)

    return GcStats(
        keep_oids=len(keep_oids),
        blobs_removed=blobs_removed,
        chunks_removed=chunks_removed,
        bytes_freed=bytes_freed,
        chunks_kept=len(keep_chunks),
        dry_run=dry_run,
    )


# ---- Git 协调层 ----


def _run_git(repo: Repo, *args: str) -> str:
    try:
        return _git(repo.root, *args)
    except RepoError as exc:
        raise SyncError(str(exc)) from exc


def _head(repo: Repo) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo.root), "rev-parse", "--verify", "--quiet", "HEAD"],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() or None


def _current_branch(repo: Repo) -> str:
    out = _run_git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()
    if out == "HEAD":
        raise SyncError("当前处于游离 HEAD，请用 --branch 指定分支")
    return out


def push(
    repo: Repo,
    cas_remote: CasRemote | HttpCasRemote | str | Path,
    git_remote: str = "origin",
    branch: str | None = None,
    git: bool = True,
) -> PushResult:
    """先补块到 CAS 远端，再 git push（让 refs 可见时块一定已经在远端）。"""
    branch = branch or _current_branch(repo)
    stats = push_cas(repo, cas_remote, rev=branch)
    git_output = ""
    if git:
        git_output = _run_git(repo, "push", git_remote, branch).strip()
    return PushResult(branch=branch, stats=stats, git_output=git_output, git_pushed=git)


def pull(
    repo: Repo,
    cas_remote: CasRemote | HttpCasRemote | str | Path,
    git_remote: str = "origin",
    branch: str | None = None,
    git: bool = True,
) -> PullResult:
    """先 git pull --ff-only，再把新版本引用的块补到本地。"""
    branch = branch or _current_branch(repo)
    old = _head(repo)
    git_output = ""
    if git:
        git_output = _run_git(repo, "pull", "--ff-only", git_remote, branch).strip()
    new = _head(repo)
    revs: list[str] = []
    if new:
        if old and old != new:
            revs = list(dict.fromkeys([*_rev_list(repo, f"{old}..{new}"), new]))
        else:
            revs = [new]
    stats = pull_cas(repo, cas_remote, revs) if revs else TransferStats()
    return PullResult(branch=branch, stats=stats, git_output=git_output, git_pulled=git)


def fetch(
    repo: Repo,
    cas_remote: CasRemote | HttpCasRemote | str | Path,
    git_remote: str = "origin",
    branch: str | None = None,
    git: bool = True,
) -> FetchResult:
    """先 git fetch，再把 FETCH_HEAD 引用的块补到本地（不改工作区）。"""
    branch = branch or _current_branch(repo)
    git_output = ""
    if git:
        git_output = _run_git(repo, "fetch", git_remote, branch).strip()
    stats = pull_cas(repo, cas_remote, ["FETCH_HEAD"])
    return FetchResult(branch=branch, stats=stats, git_output=git_output, git_fetched=git)
