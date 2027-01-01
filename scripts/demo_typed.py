#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""按类型提交内容的端到端演示：论文的 facet 语义 diff 与快照校验。

用法：python3 scripts/demo_typed.py [仓库目录]
不给目录时在临时目录里演示，结束后清理。
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from zcwt.core.repo import Repo  # noqa: E402

PAPER_V1 = """# 一个配方格式的提案

## 摘要

我们提出一种通用配方格式。

## 方法

步骤 A。

引用 [@smith2020] 和 [@li2021]。
"""

PAPER_V2 = """# 一个配方格式的提案

## 摘要

我们提出一种通用配方格式，并给出实现。

## 方法

步骤 B。

引用 [@smith2020] 和 [@wang2022]。
"""


def _step(title: str) -> None:
    print(f"\n== {title} ==")


def run(repo_dir: Path) -> None:
    _step("1. 初始化仓库")
    repo = Repo.init(repo_dir)
    print(f"仓库：{repo.root}")

    _step("2. 按类型提交论文（paper）")
    c1 = repo.commit_content("paper-001", PAPER_V1.encode("utf-8"), "paper", "docs: 论文初稿")
    print(f"commit {c1.sha[:12]}  type {c1.type}  content_hash {c1.content_hash}")
    print(json.dumps(repo.read_meta("paper-001"), ensure_ascii=False, indent=2))

    _step("3. 修改正文、章节与引用后再次提交")
    c2 = repo.commit_content("paper-001", PAPER_V2.encode("utf-8"), "paper", "docs: 补充实现与新引用")
    print(f"commit {c2.sha[:12]}  content_hash {c2.content_hash}")

    _step("4. facet 语义 diff")
    print(json.dumps(repo.diff("paper-001"), ensure_ascii=False, indent=2))

    _step("5. 快照完整性校验")
    for rev in ("HEAD~1", "HEAD"):
        v = repo.verify("paper-001", rev)
        print(f"{rev}: ok={v.ok}  kind={v.kind}  content={v.rebuild_hash[:23]}…  stored={v.stored_hash[:23]}…")

    _step("6. 数据集（dataset）按行 diff")
    repo.commit_content("data-001", b"id,name\n1,a\n2,b\n", "dataset", "data: 两行")
    repo.commit_content("data-001", b"id,name\n1,a\n2,b\n3,c\n", "dataset", "data: 新增一行")
    diff = repo.diff("data-001")
    print(json.dumps(diff["changes"], ensure_ascii=False))

    _step("7. 提交历史")
    for info in repo.log("paper-001"):
        print(f"{info.sha[:8]}  {info.message}")


def main() -> int:
    if len(sys.argv) > 1:
        run(Path(sys.argv[1]).resolve())
    else:
        with tempfile.TemporaryDirectory(prefix="zcwt-demo-") as tmp:
            run(Path(tmp) / "repo")
    print("\n演示完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
