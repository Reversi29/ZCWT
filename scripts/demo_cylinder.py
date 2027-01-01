#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""圆柱端到端演示：提取 → IR → 提交 → 改半径 → 语义 diff → 重放校验。

用法：python3 scripts/demo_cylinder.py [仓库目录]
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
from zcwt.drivers.cylinder import CylinderDriver, CylinderKernel  # noqa: E402


def _step(title: str) -> None:
    print(f"\n== {title} ==")


def run(repo_dir: Path) -> None:
    driver = CylinderDriver()
    kernel = CylinderKernel()

    _step("1. 初始化仓库")
    repo = Repo.init(repo_dir)
    print(f"仓库：{repo.root}")

    work = repo_dir.parent / "work"
    native = work / "cylinder.json"
    native.parent.mkdir(parents=True, exist_ok=True)
    native.write_text(json.dumps({"radius": 10, "height": 20}), encoding="utf-8")

    _step("2. 提取配方并首次提交")
    ir10 = driver.extract(str(native))
    (work / "recipe-10.json").write_text(json.dumps(ir10, ensure_ascii=False, indent=2), encoding="utf-8")
    c1 = repo.commit_asset("cyl-001", ir10, kernel, "feat: 初始圆柱 r=10 h=20")
    print(f"commit {c1.sha[:12]}  rebuild_hash {c1.rebuild_hash}")

    _step("3. 修改半径 10 → 12，重新提取并提交")
    native.write_text(json.dumps({"radius": 12, "height": 20}), encoding="utf-8")
    ir12 = driver.extract(str(native))
    c2 = repo.commit_asset("cyl-001", ir12, kernel, "feat: 半径 10 → 12")
    print(f"commit {c2.sha[:12]}  rebuild_hash {c2.rebuild_hash}")

    _step("4. 语义 diff")
    print(json.dumps(repo.diff("cyl-001"), ensure_ascii=False, indent=2))

    _step("5. 重放校验")
    for rev in ("HEAD~1", "HEAD"):
        v = repo.verify("cyl-001", rev, kernel)
        print(f"{rev}: ok={v.ok}  rebuild={v.rebuild_hash[:23]}…  stored={v.stored_hash[:23]}…")

    _step("6. 重建结果与 CAS 统计")
    print(repo.read_snapshot("cyl-001").decode("utf-8"))
    print(json.dumps(repo.cas.stats(), ensure_ascii=False))

    _step("7. 提交历史")
    for info in repo.log("cyl-001"):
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
