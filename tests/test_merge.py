# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""语义合并：IR 三路合并、文本三路合并、仓库层合并与审阅门禁。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from zcwt.core.merge import MergeConflict, MergeError, merge_asset
from zcwt.core.repo import Repo, RepoError
from zcwt.core.reviews import ReviewManager
from zcwt.drivers.cylinder import CylinderKernel, cylinder_ir
from zcwt.facets.text import merge_text
from zcwt.ir.merge import merge_documents

ROOT = Path(__file__).resolve().parents[1]
KERNEL = CylinderKernel()


def _git(root, *args):
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _head(repo: Repo) -> str:
    return _git(repo.root, "rev-parse", "HEAD")


def _branch_theirs(repo: Repo, name: str = "theirs") -> None:
    """从当前 HEAD 切出 theirs 分支并切过去。"""
    _git(repo.root, "checkout", "-q", "-b", name)


def _back(repo: Repo) -> None:
    _git(repo.root, "checkout", "-q", "-")


def _cyl(radius=10, depth=20) -> dict:
    return cylinder_ir(radius, depth, asset_id="cyl")


# ---- IR 三路合并 ----


def test_ir_merge_different_nodes():
    base = _cyl(10, 20)
    ours = _cyl(12, 20)  # 改半径
    theirs = _cyl(10, 30)  # 改高度
    result = merge_documents(base, ours, theirs)
    assert result.ok and result.doc is not None
    params = {n["id"]: n.get("params", {}) for n in result.doc["nodes"]}
    assert params["n1"]["radius"] == 12
    assert params["n2"]["depth"] == 30
    assert result.stats == {"added": 0, "removed": 0, "changed": 2}


def test_ir_merge_same_node_different_param_keys():
    base = _cyl(10, 20)
    ours = _cyl(12, 20)
    theirs = _cyl(10, 20)
    theirs["nodes"][1]["params"]["angle"] = 5
    result = merge_documents(base, ours, theirs)
    assert result.ok
    n2 = next(n for n in result.doc["nodes"] if n["id"] == "n2")
    assert n2["params"] == {"depth": 20, "direction": "+Z", "angle": 5}
    n1 = next(n for n in result.doc["nodes"] if n["id"] == "n1")
    assert n1["params"]["radius"] == 12


def test_ir_merge_same_param_conflict():
    result = merge_documents(_cyl(10, 20), _cyl(12, 20), _cyl(15, 20))
    assert not result.ok and result.doc is None
    kinds = {(c["kind"], c.get("node"), c.get("param") or c.get("field")) for c in result.conflicts}
    assert ("param.conflict", "n1", "radius") in kinds
    conflict = next(c for c in result.conflicts if c["kind"] == "param.conflict")
    assert conflict["base"] == 10 and conflict["ours"] == 12 and conflict["theirs"] == 15


def test_ir_merge_one_side_unchanged():
    base = _cyl(10, 20)
    ours = _cyl(10, 20)
    theirs = _cyl(10, 30)
    result = merge_documents(base, ours, theirs)
    assert result.ok and result.doc["nodes"][1]["params"]["depth"] == 30


def test_ir_merge_added_nodes():
    base = _cyl(10, 20)
    ours = _cyl(12, 20)
    ours["nodes"].append({"id": "n3", "op": "feature.fillet", "inputs": ["n2"], "params": {"radius": 1}})
    theirs = _cyl(10, 20)
    theirs["nodes"].append({"id": "n4", "op": "pattern.linear", "inputs": ["n2"], "params": {"count": 2}})
    result = merge_documents(base, ours, theirs)
    assert result.ok
    ids = [n["id"] for n in result.doc["nodes"]]
    assert ids == ["n1", "n2", "n3", "n4"]
    assert result.stats["added"] == 2


def test_ir_merge_add_add_same_id():
    base = _cyl(10, 20)
    ours = _cyl(10, 20)
    ours["nodes"].append({"id": "n3", "op": "feature.fillet", "inputs": ["n2"], "params": {"radius": 1}})
    theirs = _cyl(10, 20)
    theirs["nodes"].append({"id": "n3", "op": "feature.chamfer", "inputs": ["n2"], "params": {"distance": 1}})
    result = merge_documents(base, ours, theirs)
    assert not result.ok
    assert result.conflicts[0]["kind"] == "node.add-add" and result.conflicts[0]["node"] == "n3"

    same = merge_documents(base, ours, json.loads(json.dumps(ours)))
    assert same.ok


def test_ir_merge_delete_cases():
    base = _cyl(10, 20)
    # ours 删除 n2，theirs 未改 → 删除
    ours = _cyl(10, 20)
    ours["nodes"] = [n for n in ours["nodes"] if n["id"] != "n2"]
    ours["output"] = "n1"
    theirs = _cyl(10, 20)
    result = merge_documents(base, ours, theirs)
    assert result.ok
    assert [n["id"] for n in result.doc["nodes"]] == ["n1"]
    assert result.doc["output"] == "n1"

    # ours 删除 n2，theirs 改了 n2 → 冲突
    theirs2 = _cyl(10, 30)
    result2 = merge_documents(base, ours, theirs2)
    assert not result2.ok
    assert result2.conflicts[0]["kind"] == "node.modify-delete"
    assert result2.conflicts[0]["deleted_by"] == "ours"

    # 两侧都删除 → 删除
    result3 = merge_documents(base, ours, ours)
    assert result3.ok and [n["id"] for n in result3.doc["nodes"]] == ["n1"]


def test_ir_merge_output_and_doc_conflict():
    base = _cyl(10, 20)
    ours = _cyl(10, 20)
    ours["output"] = "n1"
    theirs = _cyl(10, 20)
    theirs["output"] = ["n1", "n2"]
    result = merge_documents(base, ours, theirs)
    assert not result.ok
    assert any(c["kind"] == "doc.conflict" and c["field"] == "output" for c in result.conflicts)

    ours2 = _cyl(10, 20)
    ours2["asset"]["units"] = "cm"
    theirs2 = _cyl(10, 20)
    theirs2["asset"]["units"] = "in"
    result2 = merge_documents(base, ours2, theirs2)
    assert not result2.ok
    assert any(c["kind"] == "asset.conflict" and c["field"] == "units" for c in result2.conflicts)


def test_ir_merge_parameters():
    base = _cyl(10, 20)
    base["parameters"] = [{"name": "r", "value": 10}, {"name": "h", "value": 20}]
    ours = _cyl(10, 20)
    ours["parameters"] = [{"name": "r", "value": 12}, {"name": "h", "value": 20}]
    theirs = _cyl(10, 20)
    theirs["parameters"] = [{"name": "r", "value": 10}, {"name": "h", "value": 30}, {"name": "k", "value": 1}]
    result = merge_documents(base, ours, theirs)
    assert result.ok
    assert result.doc["parameters"] == [
        {"name": "r", "value": 12},
        {"name": "h", "value": 30},
        {"name": "k", "value": 1},
    ]


def test_ir_merge_invalid_graph_rejected():
    base = _cyl(10, 20)
    ours = _cyl(10, 20)
    ours["nodes"] = [n for n in ours["nodes"] if n["id"] != "n1"]  # 删除 n1，n2 仍引用 n1
    theirs = _cyl(10, 20)
    result = merge_documents(base, ours, theirs)
    assert not result.ok
    assert result.conflicts[0]["kind"] == "graph.invalid"


# ---- 文本三路合并 ----


def test_text_merge_clean():
    base = "a\nb\nc\n"
    result = merge_text(base, "a\nB\nc\n", "a\nb\nC\n")
    assert result.ok and result.text == "a\nB\nC\n"


def test_text_merge_conflict():
    result = merge_text("a\nb\nc\n", "a\nB1\nc\n", "a\nB2\nc\n")
    assert not result.ok and result.text is None
    conflict = result.conflicts[0]
    assert conflict["kind"] == "text.conflict" and conflict["line"] == 2
    assert conflict["base"] == "b\n" and conflict["ours"] == "B1\n" and conflict["theirs"] == "B2\n"


def test_text_merge_insert_delete():
    base = "a\nb\nc\n"
    # 两侧在同一点追加不同内容 → 冲突
    assert not merge_text(base, base + "x\n", base + "y\n").ok
    # 两侧追加相同内容 → 一次
    same = merge_text(base, base + "x\n", base + "x\n")
    assert same.ok and same.text == base + "x\n"
    # 一侧删除 b，另一侧在末尾追加 d → 合并
    merged = merge_text(base, "a\nc\n", base + "d\n")
    assert merged.ok and merged.text == "a\nc\nd\n"
    # 一侧删除 b，另一侧修改 b → 冲突
    assert not merge_text(base, "a\nc\n", "a\nB\nc\n").ok


# ---- 仓库层合并 ----


@pytest.fixture()
def repo(workdir):
    return Repo.init(workdir / "repo", actor="alice")


def _setup_recipe(repo: Repo, radius_ours: float, depth_ours: float, radius_theirs: float, depth_theirs: float):
    """base 为 (10, 20)；theirs 分支提交 theirs 版本；主分支提交 ours 版本。"""
    repo.commit_asset("cyl", _cyl(10, 20), KERNEL, "base")
    base = _head(repo)
    _branch_theirs(repo)
    repo.commit_asset("cyl", _cyl(radius_theirs, depth_theirs), KERNEL, "theirs")
    _back(repo)
    repo.commit_asset("cyl", _cyl(radius_ours, depth_ours), KERNEL, "ours")
    return base


def test_repo_merge_recipe_clean(repo):
    base = _setup_recipe(repo, 12, 20, 10, 30)
    outcome = merge_asset(repo, "cyl", "theirs", "合并", kernel=KERNEL)
    assert outcome.strategy == "ir" and outcome.merged and outcome.base == base
    recipe = repo.read_recipe("cyl")
    params = {n["id"]: n.get("params", {}) for n in recipe["nodes"]}
    assert params["n1"]["radius"] == 12 and params["n2"]["depth"] == 30
    verified = repo.verify("cyl", "HEAD", KERNEL)
    assert verified.ok and verified.rebuild_hash == outcome.commit.rebuild_hash


def test_repo_merge_recipe_conflict_leaves_head(repo):
    _setup_recipe(repo, 12, 20, 15, 20)
    head_before = _head(repo)
    with pytest.raises(MergeConflict) as excinfo:
        merge_asset(repo, "cyl", "theirs", "合并", kernel=KERNEL)
    assert excinfo.value.conflicts[0]["kind"] == "param.conflict"
    assert _head(repo) == head_before


def test_repo_merge_recipe_fast_forward_and_up_to_date(repo):
    repo.commit_asset("cyl", _cyl(10, 20), KERNEL, "base")
    _branch_theirs(repo)
    repo.commit_asset("cyl", _cyl(15, 20), KERNEL, "theirs")
    _back(repo)
    # ours 未动 → 快进
    outcome = merge_asset(repo, "cyl", "theirs", "快进", kernel=KERNEL)
    assert outcome.strategy == "fast-forward"
    assert repo.read_recipe("cyl")["nodes"][0]["params"]["radius"] == 15
    # 再合并同一分支 → identical
    again = merge_asset(repo, "cyl", "theirs", "再次", kernel=KERNEL)
    assert again.strategy == "identical" and not again.merged


def test_repo_merge_content_text(repo):
    repo.commit_content("doc", b"a\nb\nc\n", "text", "base")
    _branch_theirs(repo)
    repo.commit_content("doc", b"a\nb\nC\n", "text", "theirs")
    _back(repo)
    repo.commit_content("doc", b"a\nB\nc\n", "text", "ours")
    outcome = merge_asset(repo, "doc", "theirs", "合并")
    assert outcome.strategy == "text" and outcome.kind == "content"
    assert repo.read_snapshot("doc") == b"a\nB\nC\n"


def test_repo_merge_content_text_conflict(repo):
    repo.commit_content("doc", b"a\nb\nc\n", "text", "base")
    _branch_theirs(repo)
    repo.commit_content("doc", b"a\nB-theirs\nc\n", "text", "theirs")
    _back(repo)
    repo.commit_content("doc", b"a\nB-ours\nc\n", "text", "ours")
    head_before = _head(repo)
    with pytest.raises(MergeConflict) as excinfo:
        merge_asset(repo, "doc", "theirs", "合并")
    assert excinfo.value.conflicts[0]["kind"] == "text.conflict"
    assert _head(repo) == head_before


def test_repo_merge_up_to_date(repo):
    repo.commit_content("doc", b"a\nb\nc\n", "text", "base")
    _branch_theirs(repo)  # theirs 分支停在基线，没有新提交
    _back(repo)
    repo.commit_content("doc", b"a\nB\nc\n", "text", "ours")
    head_before = _head(repo)
    outcome = merge_asset(repo, "doc", "theirs", "合并")
    assert outcome.strategy == "up-to-date" and not outcome.merged
    assert _head(repo) == head_before


def test_repo_merge_manual_requires_approved_review(repo):
    repo.policy.add_member("alice", "bob", "contributor")
    repo.policy.add_member("alice", "carol", "maintainer")
    repo.commit_content("img", b"\x89PNG base", "image", "base")
    _branch_theirs(repo)
    bob = Repo(repo.root, actor="bob")
    bob.commit_content("img", b"\x89PNG theirs", "image", "theirs")
    _back(repo)
    repo.commit_content("img", b"\x89PNG ours", "image", "ours")

    with pytest.raises(MergeError, match="审阅"):
        merge_asset(repo, "img", "theirs", "合并")

    manager = ReviewManager(repo.root / ".zcwt" / "reviews.json", repo.policy)
    ours_sha, theirs_sha = _head(repo), _git(repo.root, "rev-parse", "theirs")
    review = manager.open("bob", "img", ours_sha, theirs_sha, "采纳 theirs")
    with pytest.raises(MergeError, match="尚未批准"):
        merge_asset(repo, "img", "theirs", "合并", review_id=review.id)
    manager.decide("carol", review.id, "approved", "ok")
    outcome = merge_asset(repo, "img", "theirs", "合并", review_id=review.id)
    assert outcome.strategy == "manual"
    assert repo.read_snapshot("img") == b"\x89PNG theirs"


def test_repo_merge_manual_review_mismatch(repo):
    repo.policy.add_member("alice", "bob", "contributor")
    repo.policy.add_member("alice", "carol", "maintainer")
    repo.commit_content("img", b"base", "image", "base")
    _branch_theirs(repo)
    repo.commit_content("img", b"theirs", "image", "theirs")
    _back(repo)
    repo.commit_content("img", b"ours", "image", "ours")
    manager = ReviewManager(repo.root / ".zcwt" / "reviews.json", repo.policy)
    # 审阅针对另一个资产
    other = manager.open("bob", "other", "HEAD", "theirs")
    manager.decide("carol", other.id, "approved")
    with pytest.raises(MergeError, match="资产"):
        merge_asset(repo, "img", "theirs", "合并", review_id=other.id)
    # 审阅版本范围不匹配
    wrong = manager.open("bob", "img", "HEAD~1", "HEAD")
    manager.decide("carol", wrong.id, "approved")
    with pytest.raises(MergeError, match="不匹配"):
        merge_asset(repo, "img", "theirs", "合并", review_id=wrong.id)
    with pytest.raises(MergeError):
        merge_asset(repo, "img", "theirs", "合并", review_id="r-9999")


def test_repo_merge_lock_strategy(repo):
    repo.policy.add_member("alice", "bob", "contributor")
    repo.commit_content("clip", b"v1", "binary", "base")
    _branch_theirs(repo)
    repo.commit_content("clip", b"v2-theirs", "binary", "theirs")
    _back(repo)
    repo.commit_content("clip", b"v3-ours", "binary", "ours")
    with pytest.raises(MergeError, match="锁持有人"):
        merge_asset(repo, "clip", "theirs", "合并")
    repo.lock_asset("clip", "剪辑中")
    outcome = merge_asset(repo, "clip", "theirs", "合并")
    assert outcome.strategy == "lock"
    assert repo.read_snapshot("clip") == b"v2-theirs"


def test_repo_merge_respects_other_actor_lock(repo):
    repo.commit_content("doc", b"a\nb\nc\n", "text", "base")
    _branch_theirs(repo)
    repo.commit_content("doc", b"a\nb\nC\n", "text", "theirs")
    _back(repo)
    repo.commit_content("doc", b"a\nB\nc\n", "text", "ours")
    bob = Repo(repo.root, actor="bob")
    bob.lock_asset("doc")
    with pytest.raises(RepoError, match="bob"):
        merge_asset(repo, "doc", "theirs", "合并")


# ---- CLI ----


def _run(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
    )


def test_cli_merge(workdir):
    repo = Repo.init(workdir / "repo", actor="alice")
    repo.commit_content("doc", b"a\nb\nc\n", "text", "base")
    _branch_theirs(repo)
    repo.commit_content("doc", b"a\nb\nC\n", "text", "theirs")
    _back(repo)
    repo.commit_content("doc", b"a\nB\nc\n", "text", "ours")

    result = _run("-C", str(repo.root), "merge", "--asset", "doc", "theirs", "-m", "合并 theirs")
    assert result.returncode == 0, result.stderr
    assert "merge: text" in result.stdout and "commit:" in result.stdout
    assert repo.read_snapshot("doc") == b"a\nB\nC\n"

    # 冲突场景：返回 1 并输出冲突明细
    repo.commit_content("doc", b"X\n", "text", "conflict-base")
    _branch_theirs(repo, "theirs2")
    repo.commit_content("doc", b"X-1\n", "text", "t")
    _back(repo)
    repo.commit_content("doc", b"X-2\n", "text", "o")
    result = _run("-C", str(repo.root), "merge", "--asset", "doc", "theirs2", "-m", "merge2")
    assert result.returncode == 1
    payload = json.loads(result.stdout)
    assert payload["conflicts"][0]["kind"] == "text.conflict"


def test_demo_merge_script_runs(workdir):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "demo_merge.py")],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    assert "配方合并：strategy=ir" in result.stdout
    assert "审阅通过后合并：strategy=manual" in result.stdout
