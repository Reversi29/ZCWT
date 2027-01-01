# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""平台能力端到端演示：权限、独占锁、审阅、迁移导入、协调服务跨机共享。"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from zcwt.core.cas_http import CasHttpServer  # noqa: E402
from zcwt.core.locks import LockError  # noqa: E402
from zcwt.core.migrate import import_tree  # noqa: E402
from zcwt.core.permissions import PermissionDenied  # noqa: E402
from zcwt.core.repo import Repo, RepoError  # noqa: E402
from zcwt.core.reviews import ReviewManager  # noqa: E402


def main() -> None:
    base = Path(tempfile.mkdtemp(prefix="zcwt-demo-platform-"))
    try:
        repo = Repo.init(base / "repo", actor="alice")
        repo.policy.add_member("alice", "bob", "contributor")
        repo.policy.add_member("alice", "carol", "maintainer")
        print("成员：", repo.policy.members())

        # 1. 权限：viewer 不能提交
        repo.policy.add_member("alice", "dave", "viewer")
        dave = Repo(repo.root, actor="dave")
        try:
            dave.commit_content("doc", b"x", "text", "no")
        except PermissionDenied as exc:
            print("权限拒绝：", exc)

        # 2. 迁移导入：已有目录 → 内容资产（合并为一个提交）
        src = base / "old-repo"
        (src / "docs").mkdir(parents=True)
        (src / ".git").mkdir()
        (src / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        (src / "docs" / "intro.md").write_text("# 简介\n\n你好。\n", encoding="utf-8")
        (src / "data.csv").write_text("id,value\n1,2\n", encoding="utf-8")
        items = import_tree(repo, src, "从旧仓库导入")
        for item in items:
            print(f"导入 {item.source} → {item.asset}（{item.type}）")
        print("提交：", items[0].sha[:12])

        # 3. 锁：bob 持锁，alice 不能改
        bob = Repo(repo.root, actor="bob")
        bob.lock_asset("docs__intro.md", "写第二章")
        try:
            repo.commit_content("docs__intro.md", b"# \xe7\xae\x80\xe4\xbb\x8b\n", "text", "alice 改")
        except RepoError as exc:
            print("锁拒绝：", exc)
        try:
            repo.lock_asset("docs__intro.md")
        except LockError as exc:
            print("加锁失败：", exc)
        carol = Repo(repo.root, actor="carol")
        print("carol 解锁：", carol.unlock_asset("docs__intro.md").owner)

        # 4. 审阅：bob 发起 → carol 评论 → carol 批准
        manager = ReviewManager(repo.root / ".zcwt" / "reviews.json", repo.policy)
        review = manager.open("bob", "docs__intro.md", "HEAD~1", "HEAD", "导入后初审")
        manager.comment("carol", review.id, "结构没问题")
        review = manager.decide("carol", review.id, "approved", "LGTM")
        print(f"审阅 {review.id}：{review.status}（{review.decided_by}）")

        # 5. 协调服务：锁与审阅跨机共享（服务端即 cas serve，这里用同一进程的 HTTP 端点演示）
        server = CasHttpServer(base / "remote", port=0).start()
        try:
            alice_remote = Repo(repo.root, actor="alice", coord=server.url)
            bob_remote = Repo(repo.root, actor="bob", coord=server.url)
            alice_remote.lock_asset("docs__intro.md", "跨机编辑")
            print("协调服务上的锁：", [(item.asset, item.owner) for item in bob_remote.locks()])
            remote_review = alice_remote.reviews().open("bob", "docs__intro.md", "HEAD~1", "HEAD", "跨机审阅")
            print("协调服务上的审阅：", remote_review.id, bob_remote.reviews().get(remote_review.id).status)
        finally:
            server.stop()
        print("演示完成。")
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    main()
