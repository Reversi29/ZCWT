# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""仓库层与端到端链路测试。"""

import json
import subprocess

import pytest

from zcwt.core.repo import Repo, RepoError
from zcwt.drivers.cylinder import CylinderKernel, cylinder_ir
from zcwt.ir.validate import ValidationError

KERNEL = CylinderKernel()


@pytest.fixture()
def repo(workdir):
    return Repo.init(workdir / "repo")


def test_init_creates_git_repo(workdir):
    repo = Repo.init(workdir / "r")
    assert (repo.root / ".git").exists()
    assert (repo.root / ".gitignore").read_text(encoding="utf-8").strip() == ".zcwt/"
    assert repo.log() == []


def test_non_repo_raises(workdir):
    with pytest.raises(RepoError):
        Repo(workdir)


def test_commit_creates_recipe_and_pointer(repo):
    info = repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "init")
    assert len(info.sha) == 40
    assert info.rebuild_hash.startswith("sha256:")

    assert repo.read_recipe("cyl-001") == cylinder_ir(10, 20)
    pointer = repo.read_pointer("cyl-001")
    assert pointer["version"] == "zcwt-cas/v1"
    assert pointer["oid"] == info.rebuild_hash

    snapshot = repo.read_snapshot("cyl-001")
    assert json.loads(snapshot)["radius"] == 10
    assert repo.cas.has(info.rebuild_hash.removeprefix("sha256:"))


def test_commit_same_content_twice_raises(repo):
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "init")
    with pytest.raises(RepoError, match="没有变更"):
        repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "dup")


def test_invalid_asset_id_raises(repo):
    with pytest.raises(RepoError):
        repo.commit_asset("../evil", cylinder_ir(10, 20), KERNEL, "x")


def test_invalid_recipe_raises(repo):
    with pytest.raises(ValidationError):
        repo.commit_asset("cyl-001", {"irVersion": "0.1"}, KERNEL, "x")


def test_log_and_diff_chain(repo):
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "r=10")
    repo.commit_asset("cyl-001", cylinder_ir(12, 20), KERNEL, "r=12")

    messages = [c.message for c in repo.log("cyl-001")]
    assert messages == ["r=12", "r=10"]

    diff = repo.diff("cyl-001")
    assert diff["revs"] == {"from": "HEAD~1", "to": "HEAD"}
    assert diff["changes"] == [
        {"kind": "param.changed", "node": "n1", "param": "radius", "before": 10, "after": 12}
    ]
    assert diff["snapshot"]["changed"] is True


def test_verify_ok_for_both_revs(repo):
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "r=10")
    repo.commit_asset("cyl-001", cylinder_ir(12, 20), KERNEL, "r=12")
    for rev in ("HEAD~1", "HEAD"):
        result = repo.verify("cyl-001", rev, KERNEL)
        assert result.ok
        assert result.rebuild_hash == result.stored_hash


def test_verify_detects_drift(repo):
    """配方被改但指针没更新 → 重放哈希对不上，判为漂移。"""
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "r=10")

    recipe_path = repo.root / "assets" / "cyl-001" / "recipe.json"
    doc = json.loads(recipe_path.read_text(encoding="utf-8"))
    doc["nodes"][0]["params"]["radius"] = 99
    recipe_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo.root), "add", "-A", "assets"], check=True)
    subprocess.run(
        ["git", "-C", str(repo.root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "tamper"],
        check=True,
    )

    result = repo.verify("cyl-001", "HEAD", KERNEL)
    assert not result.ok
    assert result.rebuild_hash != result.stored_hash


def test_two_assets_in_one_repo(repo):
    repo.commit_asset("cyl-a", cylinder_ir(10, 20, asset_id="cyl-a"), KERNEL, "a")
    repo.commit_asset("cyl-b", cylinder_ir(5, 8, asset_id="cyl-b"), KERNEL, "b")
    assert repo.read_recipe("cyl-a")["asset"]["id"] == "cyl-a"
    assert repo.read_recipe("cyl-b")["asset"]["id"] == "cyl-b"
    assert [c.message for c in repo.log("cyl-a")] == ["a"]
    assert [c.message for c in repo.log("cyl-b")] == ["b"]


def _author(repo: Repo, rev: str = "HEAD") -> tuple[str, str]:
    out = subprocess.run(
        ["git", "-C", str(repo.root), "log", "-1", "--format=%an%x00%ae", rev],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    name, _, email = out.partition("\x00")
    return name, email


def test_commit_author_is_actor(workdir):
    repo = Repo.init(workdir / "r", actor="alice")
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "init")
    assert _author(repo) == ("alice", "alice@zcwt.local")


def test_commit_author_defaults_to_local(workdir, monkeypatch):
    monkeypatch.delenv("ZCWT_USER", raising=False)
    repo = Repo.init(workdir / "r")
    assert repo.actor == "local"
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "init")
    assert _author(repo) == ("local", "local@zcwt.local")


def test_commit_email_sanitized(workdir):
    repo = Repo.init(workdir / "r", actor="张三 @ studio")
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "init")
    name, email = _author(repo)
    assert name == "张三 @ studio"
    assert email == "studio@zcwt.local"


def test_commit_email_unsafe_chars_folded(workdir):
    repo = Repo.init(workdir / "r", actor="alice/bob@example.com")
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "init")
    assert _author(repo) == ("alice/bob@example.com", "alice-bob-example.com@zcwt.local")


def test_commit_scope_leaves_other_staged_changes(repo):
    """提交资产时只带 assets/ 的改动，工作区里其他已暂存改动不随本次提交。"""
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "init")
    stray = repo.root / "notes.txt"
    stray.write_text("staged but unrelated\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo.root), "add", "notes.txt"], check=True)

    repo.commit_asset("cyl-002", cylinder_ir(5, 8, asset_id="cyl-002"), KERNEL, "second")

    tree = subprocess.run(
        ["git", "-C", str(repo.root), "ls-tree", "-r", "--name-only", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert "notes.txt" not in tree
    assert "assets/cyl-002/recipe.json" in tree
    status = subprocess.run(
        ["git", "-C", str(repo.root), "status", "--porcelain", "notes.txt"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert status.startswith("A ")  # 仍在暂存区，未被吞掉


def test_commit_paths_only_given_paths(repo):
    """commit_paths 只提交指定路径；同一时刻对其他路径的改动不进入本次提交。"""
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "init")
    other = repo.root / "assets" / "cyl-001" / "extra.txt"
    other.write_text("unrelated\n", encoding="utf-8")
    recipe_path = repo.root / "assets" / "cyl-001" / "recipe.json"
    doc = json.loads(recipe_path.read_text(encoding="utf-8"))
    doc["asset"]["name"] = "圆柱-改"
    recipe_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sha = repo.commit_paths(["assets/cyl-001/recipe.json"], "only recipe")

    tree = subprocess.run(
        ["git", "-C", str(repo.root), "ls-tree", "-r", "--name-only", sha],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    assert "assets/cyl-001/recipe.json" in tree
    assert "assets/cyl-001/extra.txt" not in tree
