# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""平台能力：权限（RBAC）、独占锁、审阅、迁移导入与对应 CLI。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from zcwt.core.locks import LockError, LockManager
from zcwt.core.migrate import MigrationError, asset_id_for, import_tree, scan_tree
from zcwt.core.permissions import PermissionDenied, Policy
from zcwt.core.repo import Repo, RepoError
from zcwt.core.reviews import ReviewError, ReviewManager

ROOT = Path(__file__).resolve().parents[1]


def _run(*args: str, user: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    if user is not None:
        env["ZCWT_USER"] = user
    else:
        env.pop("ZCWT_USER", None)
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
    )


@pytest.fixture()
def repo(workdir):
    return Repo.init(workdir / "repo", actor="alice")


# ---- 权限 ----


def test_local_mode_allows_everything(repo):
    assert not repo.policy.exists()
    assert repo.policy.allowed("anyone", "admin")
    info = repo.commit_content("note", b"hello\n", "text", "v1")
    assert info.type == "text"


def test_add_member_makes_actor_owner(repo):
    members = repo.policy.add_member("alice", "bob", "contributor")
    assert members == {"alice": "owner", "bob": "contributor"}
    assert repo.policy.exists()
    assert repo.policy.role_of("alice") == "owner"
    assert repo.policy.role_of("bob") == "contributor"


def test_role_matrix(repo):
    repo.policy.add_member("alice", "bob", "contributor")
    repo.policy.add_member("alice", "carol", "viewer")
    repo.policy.add_member("alice", "dave", "maintainer")
    assert not repo.policy.allowed("carol", "commit")
    assert repo.policy.allowed("carol", "read")
    assert repo.policy.allowed("bob", "commit")
    assert not repo.policy.allowed("bob", "review.decide")
    assert repo.policy.allowed("dave", "review.decide")
    assert not repo.policy.allowed("dave", "admin")
    assert repo.policy.allowed("alice", "admin")
    # 未登记用户按 viewer 处理
    assert not repo.policy.allowed("mallory", "commit")


def test_commit_denied_for_unprivileged_actor(workdir):
    repo = Repo.init(workdir / "repo", actor="alice")
    repo.policy.add_member("alice", "bob", "viewer")
    bob = Repo(workdir / "repo", actor="bob")
    with pytest.raises(PermissionDenied):
        bob.commit_content("note", b"x", "text", "v1")
    assert not (workdir / "repo" / "assets" / "note").exists()


def test_only_owner_can_add_members(repo):
    repo.policy.add_member("alice", "bob", "contributor")
    with pytest.raises(PermissionDenied):
        repo.policy.add_member("bob", "carol", "viewer")
    with pytest.raises(PermissionDenied):
        repo.policy.add_member("alice", "bob", "root")


def test_remove_member_keeps_last_owner(repo):
    repo.policy.add_member("alice", "bob", "owner")
    repo.policy.remove_member("alice", "bob")
    with pytest.raises(PermissionDenied):
        repo.policy.remove_member("alice", "alice")
    with pytest.raises(PermissionDenied):
        repo.policy.remove_member("alice", "nobody")


# ---- 锁 ----


def test_lock_blocks_other_actors_commit(repo):
    repo.commit_content("doc", b"a", "text", "v1")
    repo.lock_asset("doc", "写第二章")
    bob = Repo(repo.root, actor="bob")
    with pytest.raises(RepoError, match="alice"):
        bob.commit_content("doc", b"b", "text", "v2")
    # 持有人自己可以继续提交
    info = repo.commit_content("doc", b"b", "text", "v2")
    assert info.asset == "doc"


def test_lock_acquire_conflict_and_release(repo):
    repo.policy.add_member("alice", "bob", "contributor")
    repo.policy.add_member("alice", "carol", "maintainer")
    repo.lock_asset("doc")
    bob = Repo(repo.root, actor="bob")
    with pytest.raises(LockError):
        bob.lock_asset("doc")
    # contributor 不能解别人的锁，maintainer 可以
    with pytest.raises(PermissionDenied):
        bob.unlock_asset("doc")
    carol = Repo(repo.root, actor="carol")
    assert carol.unlock_asset("doc").owner == "alice"
    with pytest.raises(LockError):
        carol.unlock_asset("doc")


def test_lock_requires_lock_permission(repo):
    repo.policy.add_member("alice", "carol", "viewer")
    carol = Repo(repo.root, actor="carol")
    with pytest.raises(PermissionDenied):
        carol.lock_asset("doc")


def test_lock_manager_roundtrip(workdir):
    mgr = LockManager(workdir / "locks.json")
    lock = mgr.acquire("a", "alice", "why")
    assert mgr.get("a").reason == "why"
    assert mgr.acquire("a", "alice").owner == "alice"  # 同人重复加锁覆盖
    assert [l.asset for l in mgr.all()] == ["a"]
    mgr.release("a")
    assert lock.owner == "alice" and mgr.get("a") is None


# ---- 审阅 ----


def _reviews(repo: Repo) -> ReviewManager:
    return ReviewManager(repo.root / ".zcwt" / "reviews.json", repo.policy)


def test_review_lifecycle(repo):
    repo.policy.add_member("alice", "bob", "contributor")
    repo.policy.add_member("alice", "carol", "maintainer")
    manager = _reviews(repo)

    review = manager.open("bob", "doc", "HEAD~1", "HEAD", "补充第二章")
    assert review.id == "r-0001" and review.status == "open"
    review = manager.comment("carol", review.id, "引用需要核对")
    assert len(review.comments) == 1
    review = manager.decide("carol", review.id, "approved", "LGTM")
    assert review.status == "approved" and review.decided_by == "carol"
    assert manager.get(review.id).decision_note == "LGTM"
    # 已结束的审阅不能再评论或改判
    with pytest.raises(ReviewError):
        manager.comment("carol", review.id, "补充")
    with pytest.raises(ReviewError):
        manager.decide("carol", review.id, "rejected")


def test_review_permissions_and_self_decision(repo):
    repo.policy.add_member("alice", "bob", "contributor")
    repo.policy.add_member("alice", "carol", "maintainer")
    repo.policy.add_member("alice", "dave", "viewer")
    manager = _reviews(repo)
    with pytest.raises(PermissionDenied):
        manager.open("dave", "doc")
    review = manager.open("carol", "doc")
    with pytest.raises(ReviewError, match="发起人"):
        manager.decide("carol", review.id, "approved")
    with pytest.raises(PermissionDenied):
        manager.decide("bob", review.id, "approved")
    with pytest.raises(ReviewError):
        manager.decide("alice", review.id, "maybe")
    assert manager.list(status="open")[0].id == review.id
    assert manager.list(status="approved") == []


def test_review_single_user_can_self_decide(repo):
    manager = _reviews(repo)
    review = manager.open("alice", "doc", title="自审")
    review = manager.decide("alice", review.id, "rejected", "不需要")
    assert review.status == "rejected"


def test_review_ids_increment_and_persist(repo):
    manager = _reviews(repo)
    a = manager.open("alice", "doc")
    b = manager.open("alice", "doc2")
    assert (a.id, b.id) == ("r-0001", "r-0002")
    reloaded = _reviews(repo)
    assert [r.id for r in reloaded.list()] == ["r-0001", "r-0002"]
    with pytest.raises(ReviewError):
        reloaded.comment("alice", "r-9999", "x")


# ---- 迁移导入 ----


def test_asset_id_for():
    assert asset_id_for("docs/intro.md") == "docs__intro.md"
    assert asset_id_for("a b/c.txt") == "a_b__c.txt"
    assert asset_id_for(".hidden") == "hidden"
    assert asset_id_for("---") == "file"


def test_import_tree_creates_typed_assets(repo, workdir):
    src = workdir / "old"
    (src / "docs").mkdir(parents=True)
    (src / ".git").mkdir()
    (src / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (src / "docs" / "intro.md").write_text("# 简介\n\n你好。\n", encoding="utf-8")
    (src / "data.csv").write_text("id,value\n1,2\n", encoding="utf-8")
    (src / "blob.bin").write_bytes(b"\x00\x01\x02\x03")
    (src / "note.custom").write_text("custom", encoding="utf-8")

    assert [p.as_posix() for p in scan_tree(src)] == [
        "blob.bin",
        "data.csv",
        "docs/intro.md",
        "note.custom",
    ]

    items = import_tree(
        repo, src, "从旧仓库导入", type_map={".custom": "text"}, fallback_type="image"
    )
    by_src = {i.source: i for i in items}
    assert by_src["docs/intro.md"].asset == "docs__intro.md"
    assert by_src["docs/intro.md"].type == "text"
    assert by_src["data.csv"].type == "dataset"
    assert by_src["blob.bin"].type == "image"
    assert by_src["note.custom"].type == "text"
    # 合并为一个提交
    assert len({i.sha for i in items}) == 1
    assert repo.log()[0].sha == items[0].sha
    assert repo.kind("docs__intro.md") == "content"
    assert repo.read_snapshot("docs__intro.md") == b"# \xe7\xae\x80\xe4\xbb\x8b\n\n\xe4\xbd\xa0\xe5\xa5\xbd\xe3\x80\x82\n"


def test_import_renames_collisions_and_empty_dir(repo, workdir):
    src = workdir / "src"
    src.mkdir()
    (src / "a.txt").write_text("1", encoding="utf-8")
    (src / "a").mkdir()
    (src / "a" / "txt").write_text("2", encoding="utf-8")  # 与 a.txt 同 id
    items = import_tree(repo, src, "collide")
    assert {i.asset for i in items} == {"a.txt", "a__txt"}

    empty = workdir / "empty"
    empty.mkdir()
    with pytest.raises(MigrationError):
        import_tree(repo, empty, "empty")
    with pytest.raises(MigrationError):
        import_tree(repo, workdir / "missing", "x")


def test_import_respects_permissions(repo, workdir):
    src = workdir / "src"
    src.mkdir()
    (src / "a.txt").write_text("1", encoding="utf-8")
    repo.policy.add_member("alice", "bob", "viewer")
    bob = Repo(repo.root, actor="bob")
    with pytest.raises(PermissionDenied):
        import_tree(bob, src, "no")


# ---- CLI ----


def test_cli_member_lock_review_import(workdir):
    repo_dir = str(workdir / "repo")
    assert _run("init", repo_dir).returncode == 0

    r = _run("-C", repo_dir, "member", "list")
    assert r.returncode == 0 and "单用户本地模式" in r.stdout

    r = _run("-C", repo_dir, "member", "add", "bob", "--role", "maintainer", user="alice")
    assert r.returncode == 0
    r = _run("-C", repo_dir, "member", "list")
    assert "alice" in r.stdout and "owner" in r.stdout and "bob" in r.stdout
    r = _run("-C", repo_dir, "member", "add", "carol", "--role", "viewer", user="bob")
    assert r.returncode == 1 and "无权" in r.stderr

    src = workdir / "src"
    src.mkdir()
    (src / "a.txt").write_text("hello", encoding="utf-8")
    r = _run("-C", repo_dir, "import", str(src), "-m", "import", user="bob")
    assert r.returncode == 0, r.stderr
    assert "a.txt" in r.stdout

    r = _run("-C", repo_dir, "lock", "acquire", "a.txt", "--reason", "编辑中", user="bob")
    assert r.returncode == 0
    r = _run("-C", repo_dir, "lock", "list")
    assert "bob" in r.stdout and "编辑中" in r.stdout
    r = _run("-C", repo_dir, "lock", "acquire", "a.txt", user="alice")
    assert r.returncode == 1 and "锁定" in r.stderr
    r = _run("-C", repo_dir, "lock", "release", "a.txt", user="alice")
    assert r.returncode == 0
    r = _run("-C", repo_dir, "lock", "list")
    assert "没有锁" in r.stdout

    r = _run("-C", repo_dir, "review", "open", "--asset", "a.txt", "--title", "初审", user="bob")
    assert r.returncode == 0 and "r-0001" in r.stdout
    r = _run("-C", repo_dir, "review", "comment", "r-0001", "看起来不错", user="bob")
    assert r.returncode == 0
    r = _run("-C", repo_dir, "review", "decide", "r-0001", "--verdict", "approved", user="bob")
    assert r.returncode == 1 and "发起人" in r.stderr
    r = _run("-C", repo_dir, "review", "decide", "r-0001", "--verdict", "approved", "--note", "ok", user="alice")
    assert r.returncode == 0
    r = _run("-C", repo_dir, "review", "show", "r-0001")
    assert r.returncode == 0
    info = json.loads(r.stdout)
    assert info["status"] == "approved" and info["decided_by"] == "alice"
    assert len(info["comments"]) == 1
    r = _run("-C", repo_dir, "review", "list", "--status", "open")
    assert "暂无审阅" in r.stdout
