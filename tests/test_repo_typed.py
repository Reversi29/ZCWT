# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""仓库层的类型感知：按类型提交内容、facet 语义 diff、快照校验。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from zcwt.core.registry import RegistryError
from zcwt.core.repo import Repo
from zcwt.drivers.cylinder import CylinderKernel, cylinder_ir

ROOT = Path(__file__).resolve().parents[1]
KERNEL = CylinderKernel()

PAPER_A = """# 标题

正文第一行。

## 方法

步骤 A。

引用 [@smith2020] 和 [@li2021]。
"""

PAPER_B = """# 标题

正文第一行改了。

## 方法

步骤 B。

引用 [@smith2020] 和 [@wang2022]。
"""

TIMELINE_A = {
    "tracks": [
        {"name": "V1", "clips": [{"id": "c1", "start": 0, "duration": 5, "source": "a.mov"}]},
        {"name": "A1", "clips": [{"id": "a1", "start": 0, "duration": 5, "source": "a.wav"}]},
    ]
}
TIMELINE_B = {
    "tracks": [
        {"name": "V1", "clips": [{"id": "c1", "start": 0, "duration": 8, "source": "a.mov"}]},
        {"name": "A1", "clips": [{"id": "a1", "start": 0, "duration": 5, "source": "a.wav"}]},
    ]
}


@pytest.fixture()
def repo(workdir):
    return Repo.init(workdir / "repo")


def _commit(repo: Repo, asset_id: str, data: bytes | str, type_id: str, message: str):
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return repo.commit_content(asset_id, raw, type_id, message)


# ---- 提交与元数据 ----

def test_commit_content_writes_meta_and_pointer(repo):
    raw = PAPER_A.encode("utf-8")
    info = _commit(repo, "paper-001", raw, "paper", "v1")

    assert len(info.sha) == 40
    assert info.type == "paper"
    assert info.content_hash.startswith("sha256:")

    meta = repo.read_meta("paper-001")
    assert meta["type"] == "paper"
    assert meta["facets"] == ["text", "structure", "citation"]
    assert meta["identity"]["contentHash"] == info.content_hash
    assert meta["lineage"] == []

    pointer = repo.read_pointer("paper-001")
    assert pointer["version"] == "zcwt-cas/v1"
    assert pointer["oid"] == info.content_hash
    assert pointer["size"] == str(len(raw))
    assert repo.read_snapshot("paper-001") == raw
    assert repo.kind("paper-001") == "content"
    assert [c.message for c in repo.log("paper-001")] == ["v1"]


def test_unknown_type_rejected(repo):
    with pytest.raises(RegistryError):
        _commit(repo, "x-001", "hello", "nope", "v1")


def test_recipe_asset_has_no_meta(repo):
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), KERNEL, "r=10")
    assert repo.kind("cyl-001") == "recipe"
    assert repo.read_meta("cyl-001") is None


# ---- 语义 diff ----

def test_paper_diff_aggregates_facets(repo):
    _commit(repo, "paper-001", PAPER_A, "paper", "v1")
    _commit(repo, "paper-001", PAPER_B, "paper", "v2")

    diff = repo.diff("paper-001")
    assert diff["strategy"] == "facet"
    assert diff["type"] == "paper"
    assert diff["facets"] == ["citation", "structure", "text"]
    assert diff["degraded_facets"] == []
    assert diff["revs"] == {"from": "HEAD~1", "to": "HEAD"}
    assert diff["snapshot"]["changed"] is True

    kinds = [c["kind"] for c in diff["changes"]]
    assert "citation.added" in kinds
    assert "citation.removed" in kinds
    assert "section.changed" in kinds
    assert "text.line.added" in kinds
    assert {"kind": "citation.added", "key": "wang2022"} in diff["changes"]
    assert {"kind": "citation.removed", "key": "li2021"} in diff["changes"]
    assert {"kind": "section.changed", "section": "标题", "before": "正文第一行。", "after": "正文第一行改了。"} in diff["changes"]


def test_dataset_diff_rows(repo):
    _commit(repo, "data-001", "id,name\n1,a\n2,b\n", "dataset", "v1")
    _commit(repo, "data-001", "id,name\n1,a\n2,b\n3,c\n", "dataset", "v2")

    diff = repo.diff("data-001")
    assert diff["strategy"] == "facet"
    assert diff["type"] == "dataset"
    assert diff["facets"] == ["dataset"]
    assert diff["changes"] == [{"kind": "row.added", "row": 3, "data": ["3", "c"]}]


def test_video_timeline_diff(repo):
    _commit(repo, "cut-001", json.dumps(TIMELINE_A), "video", "v1")
    _commit(repo, "cut-001", json.dumps(TIMELINE_B), "video", "v2")

    diff = repo.diff("cut-001")
    assert diff["strategy"] == "facet"
    assert diff["type"] == "video"
    assert diff["changes"] == [
        {"kind": "clip.changed", "clip": "c1", "field": "duration", "before": 5, "after": 8}
    ]


def test_partial_facet_degraded(repo):
    """一版有引用、另一版没有：citation facet 记为 degraded，其余 facet 照常比较。"""
    _commit(repo, "paper-001", PAPER_A, "paper", "v1")
    _commit(repo, "paper-001", "# 标题\n\n正文第一行。\n\n## 方法\n\n步骤 A。\n", "paper", "v2")

    diff = repo.diff("paper-001")
    assert diff["strategy"] == "facet"
    assert diff["degraded_facets"] == ["citation"]
    assert diff["facets"] == ["structure", "text"]
    assert not any(c["kind"].startswith("citation.") for c in diff["changes"])
    assert any(c["kind"] == "text.line.removed" for c in diff["changes"])


def test_type_without_facets_falls_back_to_content(repo):
    _commit(repo, "img-001", b"\x89PNG\r\n\x01", "image", "v1")
    _commit(repo, "img-001", b"\x89PNG\r\n\x02", "image", "v2")

    diff = repo.diff("img-001")
    assert diff["strategy"] == "content"
    assert diff["type"] == "image"
    assert diff["facets"] == []
    assert diff["degraded_facets"] == []
    assert [c["kind"] for c in diff["changes"]] == ["content.changed"]
    assert diff["changes"][0]["before"] != diff["changes"][0]["after"]


def test_unparseable_paper_falls_back_to_content(repo):
    # 非法 UTF-8：text / structure / citation 三个 facet 都不可用
    _commit(repo, "paper-001", b"\xff\xfe\x01", "paper", "v1")
    _commit(repo, "paper-001", b"\xff\xfe\x02", "paper", "v2")

    diff = repo.diff("paper-001")
    assert diff["strategy"] == "content"
    assert diff["type"] == "paper"
    assert diff["degraded_facets"] == ["text", "structure", "citation"]
    assert [c["kind"] for c in diff["changes"]] == ["content.changed"]


# ---- 校验 ----

def test_verify_content_ok(repo):
    _commit(repo, "paper-001", PAPER_A, "paper", "v1")
    _commit(repo, "paper-001", PAPER_B, "paper", "v2")
    for rev in ("HEAD~1", "HEAD"):
        result = repo.verify("paper-001", rev)
        assert result.ok
        assert result.kind == "content"
        assert result.rebuild_hash == result.stored_hash


def test_verify_content_detects_missing_blob(repo):
    info = _commit(repo, "paper-001", PAPER_A, "paper", "v1")
    oid = info.content_hash.removeprefix("sha256:")
    blob = repo.root / ".zcwt" / "cas" / "blobs" / oid[:2] / f"{oid}.json"
    blob.unlink()

    result = repo.verify("paper-001", "HEAD")
    assert not result.ok
    assert result.kind == "content"
    assert result.rebuild_hash == ""


# ---- 跨种类与命令行 ----

def test_switch_recipe_to_content(repo):
    repo.commit_asset("asset-001", cylinder_ir(10, 20), KERNEL, "recipe")
    _commit(repo, "asset-001", PAPER_A, "paper", "content")

    assert repo.kind("asset-001") == "content"
    assert not (repo.root / "assets" / "asset-001" / "recipe.json").exists()

    diff = repo.diff("asset-001")
    assert diff["strategy"] == "content"
    assert diff["type"] is None
    assert [c["kind"] for c in diff["changes"]] == ["content.changed"]


def test_cli_typed_chain(workdir):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "zcwt.cli", *args],
            capture_output=True,
            text=True,
            cwd=ROOT,
            env=env,
        )

    repo_dir = workdir / "repo"
    assert run("init", str(repo_dir)).returncode == 0

    paper_a = workdir / "paper-a.md"
    paper_b = workdir / "paper-b.md"
    paper_a.write_text(PAPER_A, encoding="utf-8")
    paper_b.write_text(PAPER_B, encoding="utf-8")

    r = run("-C", str(repo_dir), "commit", str(paper_a), "--asset", "paper-001", "--type", "paper", "-m", "v1")
    assert r.returncode == 0, r.stderr
    assert "type: paper" in r.stdout
    r = run("-C", str(repo_dir), "commit", str(paper_b), "--asset", "paper-001", "--type", "paper", "-m", "v2")
    assert r.returncode == 0, r.stderr

    r = run("-C", str(repo_dir), "diff", "--asset", "paper-001")
    assert r.returncode == 0, r.stderr
    diff = json.loads(r.stdout)
    assert diff["strategy"] == "facet"
    assert diff["type"] == "paper"
    assert "citation.added" in r.stdout

    r = run("-C", str(repo_dir), "verify", "--asset", "paper-001", "HEAD")
    assert r.returncode == 0, r.stderr
    assert "ok" in r.stdout

    r = run("-C", str(repo_dir), "meta", "--asset", "paper-001")
    assert r.returncode == 0, r.stderr
    meta = json.loads(r.stdout)
    assert meta["type"] == "paper"
    assert meta["facets"] == ["text", "structure", "citation"]
    assert meta["identity"]["contentHash"].startswith("sha256:")

    r = run("-C", str(repo_dir), "commit", str(paper_a), "--asset", "x-001", "--type", "nope", "-m", "x")
    assert r.returncode == 1
    assert "error" in r.stderr


def test_demo_typed_script_runs(workdir):
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "demo_typed.py"), str(workdir / "demo")],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    assert "citation.added" in result.stdout
    assert "ok=True" in result.stdout
    assert "演示完成" in result.stdout
