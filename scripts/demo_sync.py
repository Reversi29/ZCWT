#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""远程同步演示：push → 克隆 → pull → 改内容再 push（只传缺的块）→ fetch → pull → gc → HTTP CAS 端点。

Git 远端是裸仓库，CAS 远端先是一个本地目录（网络盘 / 挂载点的替身），最后起一个 HTTP CAS 端点演示同一套 push / pull。

用法：python3 scripts/demo_sync.py [工作目录]
不给目录时在临时目录里演示，结束后清理。
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from zcwt.core.cas_http import CasHttpServer  # noqa: E402
from zcwt.core.repo import Repo  # noqa: E402
from zcwt.core.sync import fetch, gc, oids_at, pull, push, push_cas  # noqa: E402
from zcwt.drivers.cylinder import CylinderKernel, cylinder_ir  # noqa: E402


def _step(title: str) -> None:
    print(f"\n== {title} ==")


def _show(label: str, stats) -> None:
    print(
        f"{label}: blobs={stats.blobs} 传输={stats.blobs_sent} 跳过={stats.blobs_skipped} "
        f"chunks={stats.chunks} 传输={stats.chunks_sent} 跳过={stats.chunks_skipped} 字节={stats.bytes_sent}"
    )


def _doc(version: int) -> bytes:
    return "\n".join(f"line {i:05d} value={i * 7919 % 100000} v{version}" for i in range(3000)).encode()


def run(work: Path) -> None:
    kernel = CylinderKernel()

    _step("1. 初始化：alice 仓库 + 裸仓库 origin + CAS 远端目录")
    alice = Repo.init(work / "alice", actor="alice")
    branch = subprocess.run(
        ["git", "-C", str(alice.root), "symbolic-ref", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    origin = work / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", branch, str(origin)], check=True)
    subprocess.run(["git", "-C", str(alice.root), "remote", "add", "origin", str(origin)], check=True)
    remote = work / "cas-remote"
    print(f"仓库：{alice.root}\nGit 远端：{origin}\nCAS 远端：{remote}\n分支：{branch}")

    _step("2. alice 提交两个资产（配方 + 大文本）")
    alice.commit_asset("flange-001", cylinder_ir(10, 20, asset_id="flange-001"), kernel, "feat: 初始法兰毛坯")
    alice.commit_content("doc", _doc(0), "text", "doc v0")
    print(f"CAS：{alice.cas.stats()}")

    _step("3. push：先补块到 CAS 远端，再 git push")
    result = push(alice, remote)
    _show("push", result.stats)
    print(f"git push 完成：{result.git_pushed}")

    _step("4. bob 克隆后本地 CAS 是空的，pull 补齐")
    bob_dir = work / "bob"
    subprocess.run(["git", "clone", "-q", str(origin), str(bob_dir)], check=True)
    bob = Repo(bob_dir, actor="bob")
    print(f"克隆后本地 blob 数：{len(bob.cas.all_oids())}（指针在 Git 里，内容在 CAS 远端）")
    result = pull(bob, remote)
    _show("pull", result.stats)
    print(f"verify flange-001：{bob.verify('flange-001', 'HEAD', kernel).ok}")
    print(f"verify doc      ：{bob.verify('doc', 'HEAD').ok}")

    _step("5. alice 改文本中间一行再 push：只传缺的块")
    lines = _doc(0).decode().splitlines()
    lines[len(lines) // 2] = "line 99999 value=0 CHANGED"
    alice.commit_content("doc", "\n".join(lines).encode(), "text", "doc v1：改一行")
    result = push(alice, remote)
    _show("push", result.stats)
    print(f"块级去重：省下 {result.stats.chunks_skipped} / {result.stats.chunks} 个块")

    _step("6. bob fetch（只抓取，不动工作区）再 pull")
    result = fetch(bob, remote)
    _show("fetch", result.stats)
    head = subprocess.run(
        ["git", "-C", str(bob.root), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    print(f"fetch 后 bob HEAD 仍是：{head}")
    result = pull(bob, remote)
    _show("pull", result.stats)
    print(f"pull 后本地已有 {len(oids_at(bob, 'HEAD'))} 个 blob，无需再传")

    _step("7. gc 检查（所有内容仍被分支引用）")
    stats = gc(alice, dry_run=True)
    print(
        f"gc(dry-run): 保留 blobs={stats.keep_oids} chunks={stats.chunks_kept}  "
        f"可删 blobs={stats.blobs_removed} chunks={stats.chunks_removed}"
    )
    again = push_cas(alice, remote, "HEAD")
    _show("再次 push_cas（无变化）", again)

    _step("8. HTTP CAS 端点：同样的 push / pull，远端换成 http:// 地址")
    server = CasHttpServer(work / "cas-http", port=0).start()
    try:
        print(f"端点：{server.url}")
        result = push(alice, server.url, git=False)
        _show("push → HTTP", result.stats)
        carol_dir = work / "carol"
        subprocess.run(["git", "clone", "-q", str(origin), str(carol_dir)], check=True)
        carol = Repo(carol_dir, actor="carol")
        result = pull(carol, server.url, git=False)
        _show("pull ← HTTP", result.stats)
        print(f"verify doc：{carol.verify('doc', 'HEAD').ok}")
    finally:
        server.stop()


def main() -> int:
    if len(sys.argv) > 1:
        run(Path(sys.argv[1]).resolve())
    else:
        with tempfile.TemporaryDirectory(prefix="zcwt-sync-demo-") as tmp:
            run(Path(tmp))
    print("\n演示完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
