#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""语义合并端到端演示：配方 IR 三路合并、文本行级合并、审阅门禁。

用法：python3 scripts/demo_merge.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
import sys  # noqa: E402

sys.path.insert(0, str(ROOT / "src"))

from zcwt.core.merge import MergeConflict, MergeError, merge_asset  # noqa: E402
from zcwt.core.repo import Repo  # noqa: E402
from zcwt.core.reviews import ReviewManager  # noqa: E402
from zcwt.drivers.cylinder import CylinderKernel, cylinder_ir  # noqa: E402


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _cyl(radius: float, height: float) -> dict:
    return cylinder_ir(radius, height, asset_id="cyl")


def main() -> None:
    base_dir = Path(tempfile.mkdtemp(prefix="zcwt-demo-merge-"))
    try:
        repo = Repo.init(base_dir / "repo", actor="alice")
        kernel = CylinderKernel()

        # 1. 配方：base(r=10,h=20)；theirs 改半径；ours 改高度 → 自动合并
        repo.commit_asset("cyl", _cyl(10, 20), kernel, "base")
        _git(repo.root, "checkout", "-q", "-b", "theirs")
        repo.commit_asset("cyl", _cyl(12, 20), kernel, "theirs 改半径")
        _git(repo.root, "checkout", "-q", "-")
        repo.commit_asset("cyl", _cyl(10, 30), kernel, "ours 改高度")
        outcome = merge_asset(repo, "cyl", "theirs", "合并半径与高度", kernel=kernel)
        params = {n["id"]: n.get("params", {}) for n in repo.read_recipe("cyl")["nodes"]}
        print(f"配方合并：strategy={outcome.strategy}  r={params['n1']['radius']}  h={params['n2']['depth']}")
        print("  重放校验：", repo.verify("cyl", "HEAD", kernel).ok)

        # 2. 文本：两侧改不同行 → 行级合并；两侧改同一行 → 冲突
        repo.commit_content("doc", b"line1\nline2\nline3\n", "text", "doc base")
        _git(repo.root, "checkout", "-q", "-b", "doc-theirs")
        repo.commit_content("doc", b"line1\nline2\nline3 theirs\n", "text", "doc theirs")
        _git(repo.root, "checkout", "-q", "-")
        repo.commit_content("doc", b"line1 ours\nline2\nline3\n", "text", "doc ours")
        outcome = merge_asset(repo, "doc", "doc-theirs", "合并文本")
        print(f"文本合并：strategy={outcome.strategy}  内容={repo.read_snapshot('doc')!r}")

        _git(repo.root, "checkout", "-q", "-b", "doc-conflict")
        repo.commit_content("doc", b"line1 ours\nline2 conflict\nline3\n", "text", "conflict theirs")
        _git(repo.root, "checkout", "-q", "-")
        repo.commit_content("doc", b"line1 ours\nline2 ours\nline3\n", "text", "conflict ours")
        try:
            merge_asset(repo, "doc", "doc-conflict", "合并冲突")
        except MergeConflict as exc:
            print("文本冲突：", [c["kind"] for c in exc.conflicts])

        # 3. dataset：两侧改不同行 → 行级三路合并
        repo.commit_content("table", b"id,name\n1,a\n2,b\n", "dataset", "table base")
        _git(repo.root, "checkout", "-q", "-b", "table-theirs")
        repo.commit_content("table", b"id,name\n1,a\n2,B\n", "dataset", "table theirs")
        _git(repo.root, "checkout", "-q", "-")
        repo.commit_content("table", b"id,name\n1,a\n2,b\n3,c\n", "dataset", "table ours")
        outcome = merge_asset(repo, "table", "table-theirs", "合并表格")
        print(f"表格合并：strategy={outcome.strategy}  内容={repo.read_snapshot('table')!r}")

        # 4. timeline：两侧改不同 clip → clip 级三路合并
        timeline = {
            "tracks": [
                {"name": "V1", "clips": [{"id": "c1", "start": 0, "duration": 5, "source": "a.mov"}]},
                {"name": "A1", "clips": [{"id": "a1", "start": 0, "duration": 10, "source": "a.wav"}]},
            ]
        }
        repo.commit_content("cut", json.dumps(timeline).encode("utf-8"), "video", "cut base")
        _git(repo.root, "checkout", "-q", "-b", "cut-theirs")
        t_theirs = json.loads(json.dumps(timeline))
        t_theirs["tracks"][1]["clips"][0]["duration"] = 12
        repo.commit_content("cut", json.dumps(t_theirs).encode("utf-8"), "video", "cut theirs")
        _git(repo.root, "checkout", "-q", "-")
        t_ours = json.loads(json.dumps(timeline))
        t_ours["tracks"][0]["clips"][0]["duration"] = 8
        repo.commit_content("cut", json.dumps(t_ours).encode("utf-8"), "video", "cut ours")
        outcome = merge_asset(repo, "cut", "cut-theirs", "合并时间线")
        merged = json.loads(repo.read_snapshot("cut"))
        tracks = {t["name"]: t for t in merged["tracks"]}
        print(
            f"时间线合并：strategy={outcome.strategy}  "
            f"V1.c1.duration={tracks['V1']['clips'][0]['duration']}  "
            f"A1.a1.duration={tracks['A1']['clips'][0]['duration']}"
        )

        # 5. 审阅门禁：image 类型 merge=manual，需要已批准的审阅
        repo.policy.add_member("alice", "bob", "contributor")
        repo.policy.add_member("alice", "carol", "maintainer")
        repo.commit_content("logo", b"PNG base", "image", "base")
        _git(repo.root, "checkout", "-q", "-b", "logo-theirs")
        repo.commit_content("logo", b"PNG theirs", "image", "theirs")
        _git(repo.root, "checkout", "-q", "-")
        repo.commit_content("logo", b"PNG ours", "image", "ours")
        try:
            merge_asset(repo, "logo", "logo-theirs", "合并 logo")
        except MergeError as exc:
            print("审阅门禁：", exc)
        manager = ReviewManager(repo.root / ".zcwt" / "reviews.json", repo.policy)
        ours_sha = subprocess.run(
            ["git", "-C", str(repo.root), "rev-parse", "HEAD"], capture_output=True, text=True
        ).stdout.strip()
        theirs_sha = subprocess.run(
            ["git", "-C", str(repo.root), "rev-parse", "logo-theirs"], capture_output=True, text=True
        ).stdout.strip()
        review = manager.open("bob", "logo", ours_sha, theirs_sha, "采纳 theirs")
        manager.decide("carol", review.id, "approved", "LGTM")
        outcome = merge_asset(repo, "logo", "logo-theirs", "合并 logo", review_id=review.id)
        print(f"审阅通过后合并：strategy={outcome.strategy}  内容={repo.read_snapshot('logo')!r}")
        print("演示完成。")
    finally:
        shutil.rmtree(base_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
