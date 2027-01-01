# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""CAS 远程同步测试：push / pull / fetch / gc 与缺块协商。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from zcwt.core.cas import CasStore
from zcwt.core.repo import Repo
from zcwt.core.sync import SyncError, fetch, gc, oids_at, pull, pull_cas, push, push_cas
from zcwt.drivers.cylinder import CylinderKernel, cylinder_ir

ROOT = Path(__file__).resolve().parents[1]
KERNEL = CylinderKernel()


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True
    ).stdout


def _branch(repo: Repo) -> str:
    return _git(repo.root, "symbolic-ref", "--short", "HEAD").strip()


def _setup(workdir: Path):
    """alice 仓库 + 裸仓库 origin + 尚未存在的 CAS 远端目录。"""
    alice = Repo.init(workdir / "alice", actor="alice")
    branch = _branch(alice)
    origin = workdir / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", branch, str(origin)], check=True)
    _git(alice.root, "remote", "add", "origin", str(origin))
    return origin, alice, branch, workdir / "cas-remote"


def _clone(origin: Path, workdir: Path, name: str = "bob") -> Repo:
    target = workdir / name
    subprocess.run(["git", "clone", "-q", str(origin), str(target)], check=True)
    return Repo(target, actor=name)


def _big_text(version: int = 0, lines: int = 3000) -> bytes:
    """内容有变化的大文本：分块后约十几块，改一行只会影响局部块。"""
    return "\n".join(f"line {i:05d} value={i * 7919 % 100000} v{version}" for i in range(lines)).encode()


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    merged = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    merged.pop("ZCWT_CAS_REMOTE", None)
    merged.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=merged,
        cwd=ROOT,
    )


# ---- CasStore 块/清单级接口 ----


def test_cas_chunk_level_api(workdir):
    store = CasStore(workdir / "cas")
    data = _big_text()
    ref = store.put_bytes(data)
    manifest = store.manifest(ref.oid)
    assert manifest is not None
    assert manifest["size"] == len(data)
    assert len(manifest["chunks"]) > 1
    assert all(store.has_chunk(h) for h in manifest["chunks"])
    assert store.get_chunk(manifest["chunks"][0]) == data[: len(store.get_chunk(manifest["chunks"][0]))]
    assert store.all_oids() == [ref.oid]
    assert store.all_chunks() == sorted(manifest["chunks"])

    # 写块校验哈希；重复写返回 False
    h = manifest["chunks"][0]
    chunk = store.get_chunk(h)
    assert store.put_chunk(h, chunk) is False
    with pytest.raises(Exception, match="校验失败"):
        store.put_chunk("0" * 64, b"mismatch")
    assert store.remove_chunk(h) is True
    assert store.remove_chunk(h) is False
    assert store.remove_blob(ref.oid) is True
    assert store.manifest(ref.oid) is None


# ---- 端到端：推送 → 克隆 → 拉取 ----


def test_push_pull_roundtrip(workdir):
    origin, alice, _branch_name, remote = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "init")
    alice.commit_content("doc", _big_text(), "text", "doc v1")

    pushed = push(alice, remote)
    assert pushed.git_pushed
    assert pushed.stats.blobs == 2
    assert pushed.stats.blobs_sent == 2
    assert pushed.stats.chunks_sent == pushed.stats.chunks
    assert pushed.stats.bytes_sent > 0
    assert (remote / "blobs").is_dir()

    bob = _clone(origin, workdir)
    # 克隆只带来 Git 内容，CAS 是空的
    assert not any(bob.cas.has(oid) for oid in oids_at(bob, "HEAD"))
    with pytest.raises(FileNotFoundError):
        bob.read_snapshot("doc")

    pulled = pull(bob, remote)
    assert pulled.git_pulled
    assert pulled.stats.blobs_sent == 2
    assert pulled.stats.chunks_sent == pulled.stats.chunks
    assert bob.read_snapshot("cyl-001") == alice.read_snapshot("cyl-001")
    assert bob.read_snapshot("doc") == alice.read_snapshot("doc")
    assert bob.verify("cyl-001", "HEAD", KERNEL).ok
    assert bob.verify("doc", "HEAD").ok

    # 已是最新且本地已有块：再拉一次不传任何块
    again = pull(bob, remote, git=False)
    assert again.stats.blobs_sent == 0
    assert again.stats.blobs_skipped == 2
    assert again.stats.chunks_sent == 0


def test_push_skips_blocks_remote_already_has(workdir):
    _origin, alice, _b, remote = _setup(workdir)
    alice.commit_content("doc", _big_text(0), "text", "v0")
    first = push_cas(alice, remote, "HEAD")
    assert first.blobs_sent == 1
    assert first.chunks_sent == first.chunks

    # 没变化：整份 blob 跳过
    same = push_cas(alice, remote, "HEAD")
    assert same.blobs_sent == 0
    assert same.blobs_skipped == 1
    assert same.chunks_sent == 0
    assert same.chunks_skipped == same.chunks

    # 改中间一行：只有局部块需要上传，其余块远端已有
    lines = _big_text(0).decode().splitlines()
    lines[len(lines) // 2] = "line 99999 value=0 CHANGED"
    alice.commit_content("doc", "\n".join(lines).encode(), "text", "v1")
    second = push_cas(alice, remote, "HEAD")
    assert second.blobs == 1
    assert second.blobs_sent == 1
    assert second.chunks_sent >= 1
    assert second.chunks_skipped >= 1
    assert second.chunks_sent < second.chunks
    assert second.chunks_sent + second.chunks_skipped == second.chunks


def test_pull_shares_chunks_between_blobs(workdir):
    """本地已有同内容的块时，拉取只补缺的块。"""
    origin, alice, _b, remote = _setup(workdir)
    data = _big_text(0)
    alice.commit_content("doc", data, "text", "v0")
    push(alice, remote)

    bob = _clone(origin, workdir)
    # bob 先在本地提交一份包含相同内容的资产（分块后的块与 doc 共享）
    bob.commit_content("copy", data, "text", "same content")
    pulled = pull_cas(bob, remote, ["HEAD"])
    assert pulled.blobs == 1
    assert pulled.blobs_sent == 0
    assert pulled.blobs_skipped == 1
    assert pulled.chunks_sent == 0
    assert bob.read_snapshot("doc") == data


def test_pull_missing_remote_blob(workdir):
    origin, alice, _b, remote = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "init")
    push(alice, remote)
    bob = _clone(origin, workdir)
    empty_remote = workdir / "empty-remote"
    empty_remote.mkdir()
    with pytest.raises(SyncError, match="远端缺少 blob"):
        pull_cas(bob, empty_remote, ["HEAD"])
    assert not bob.cas.has(oids_at(bob, "HEAD")[0])


def test_pull_rejects_corrupt_remote_chunk(workdir):
    origin, alice, _b, remote = _setup(workdir)
    alice.commit_content("doc", _big_text(0), "text", "v0")
    push(alice, remote)
    bob = _clone(origin, workdir)

    oid = oids_at(bob, "HEAD")[0]
    manifest = CasStore(remote).manifest(oid)
    assert manifest is not None
    victim = manifest["chunks"][0]
    chunk_file = remote / "chunks" / victim[:2] / victim
    chunk_file.write_bytes(b"tampered")

    with pytest.raises(SyncError, match="校验失败"):
        pull_cas(bob, remote, ["HEAD"])
    assert not bob.cas.has(oid)  # 不留半成品清单


def test_push_rejects_corrupt_local_chunk(workdir):
    _origin, alice, _b, remote = _setup(workdir)
    alice.commit_content("doc", _big_text(0), "text", "v0")
    oid = oids_at(alice, "HEAD")[0]
    manifest = alice.cas.manifest(oid)
    assert manifest is not None
    victim = manifest["chunks"][0]
    (alice.root / ".zcwt" / "cas" / "chunks" / victim[:2] / victim).write_bytes(b"broken")

    with pytest.raises(SyncError, match="读取本地块"):
        push_cas(alice, remote, "HEAD")


def test_fetch_downloads_blobs_without_moving_head(workdir):
    origin, alice, branch, remote = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "r=10")
    push(alice, remote)
    bob = _clone(origin, workdir)
    pull(bob, remote)
    bob_head = _git(bob.root, "rev-parse", "HEAD").strip()

    alice.commit_asset("cyl-001", cylinder_ir(12, 20, asset_id="cyl-001"), KERNEL, "r=12")
    push(alice, remote, branch=branch)

    result = fetch(bob, remote, branch=branch)
    assert result.git_fetched
    assert result.stats.blobs == 1
    assert result.stats.blobs_sent == 1
    assert _git(bob.root, "rev-parse", "HEAD").strip() == bob_head  # 工作区未动
    new_oid = oids_at(bob, "FETCH_HEAD")[0]
    assert bob.cas.has(new_oid)

    # 再 pull 时新版本的块已经在本地，无需再传
    pulled = pull(bob, remote)
    assert pulled.stats.blobs_sent == 0
    assert pulled.stats.blobs_skipped == 1
    assert json.loads(bob.read_snapshot("cyl-001"))["radius"] == 12


def test_pull_requires_existing_remote(workdir):
    origin, alice, _b, remote = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "init")
    push(alice, remote)
    bob = _clone(origin, workdir)
    with pytest.raises(SyncError, match="CAS 远端不存在"):
        pull(bob, workdir / "no-such-remote")


# ---- 垃圾回收 ----


def test_gc_removes_unreferenced_blob_and_chunks(workdir):
    _origin, alice, _b, _remote = _setup(workdir)
    c1 = alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "r=10")
    c2 = alice.commit_asset("cyl-001", cylinder_ir(12, 20, asset_id="cyl-001"), KERNEL, "r=12")
    oid1 = c1.rebuild_hash.removeprefix("sha256:")
    oid2 = c2.rebuild_hash.removeprefix("sha256:")
    before_chunks = len(alice.cas.all_chunks())

    # 回退到第一个提交：第二个 blob 不再被任何 ref 引用
    _git(alice.root, "reset", "-q", "--hard", c1.sha)
    dry = gc(alice, dry_run=True)
    assert dry.dry_run
    assert dry.keep_oids == 1
    assert dry.blobs_removed == 1
    assert dry.chunks_removed >= 1
    assert dry.bytes_freed > 0
    assert alice.cas.has(oid2)  # dry-run 不删

    result = gc(alice)
    assert result.blobs_removed == 1
    assert result.chunks_removed >= 1
    assert result.keep_oids == 1
    assert not alice.cas.has(oid2)
    assert alice.cas.has(oid1)
    assert len(alice.cas.all_chunks()) == before_chunks - result.chunks_removed
    assert json.loads(alice.read_snapshot("cyl-001"))["radius"] == 10

    # 再跑一次没有可清理的
    idle = gc(alice)
    assert idle.blobs_removed == 0
    assert idle.chunks_removed == 0
    assert idle.bytes_freed == 0


def test_gc_keeps_blobs_referenced_by_other_branch(workdir):
    _origin, alice, _b, _remote = _setup(workdir)
    c1 = alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "r=10")
    c2 = alice.commit_asset("cyl-001", cylinder_ir(12, 20, asset_id="cyl-001"), KERNEL, "r=12")
    _git(alice.root, "branch", "keep", c2.sha)
    _git(alice.root, "reset", "-q", "--hard", c1.sha)
    result = gc(alice)
    assert result.blobs_removed == 0
    assert result.keep_oids == 2
    assert alice.cas.has(c2.rebuild_hash.removeprefix("sha256:"))


# ---- 命令行 ----


def test_cli_push_pull_gc(workdir):
    origin, alice, _b, remote = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "init")
    res = _run("-C", str(alice.root), "push", "--cas", str(remote))
    assert res.returncode == 0, res.stderr
    assert "push " in res.stdout
    assert "blobs=1 传输=1" in res.stdout

    bob = _clone(origin, workdir)
    res = _run("-C", str(bob.root), "pull", env={"ZCWT_CAS_REMOTE": str(remote)})
    assert res.returncode == 0, res.stderr
    assert "pull " in res.stdout
    assert "传输=1" in res.stdout
    assert json.loads(bob.read_snapshot("cyl-001"))["radius"] == 10

    res = _run("-C", str(alice.root), "gc", "--dry-run")
    assert res.returncode == 0, res.stderr
    assert "gc（dry-run）" in res.stdout
    assert "删除 blobs=0" in res.stdout


def test_cli_push_requires_cas_remote(workdir):
    _origin, alice, _b, _remote = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "init")
    res = _run("-C", str(alice.root), "push")
    assert res.returncode == 1
    assert "需要指定 CAS 远端" in res.stderr
    assert "ZCWT_CAS_REMOTE" in res.stderr


def test_cli_fetch(workdir):
    origin, alice, branch, remote = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "r=10")
    _run("-C", str(alice.root), "push", "--cas", str(remote))
    bob = _clone(origin, workdir)
    alice.commit_asset("cyl-001", cylinder_ir(14, 20, asset_id="cyl-001"), KERNEL, "r=14")
    _run("-C", str(alice.root), "push", "--cas", str(remote))
    res = _run("-C", str(bob.root), "fetch", "--cas", str(remote), "--branch", branch)
    assert res.returncode == 0, res.stderr
    assert "fetch " in res.stdout
    assert bob.cas.has(oids_at(bob, "FETCH_HEAD")[0])
