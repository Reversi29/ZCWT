#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""FreeCAD 驱动演示：.FCStd 提取 → IR → 提交 → 改半径 → 语义 diff → 校验。

本机没有 FreeCAD 时用纯 Python 读取 Document.xml（降级路径）；
重放用演示内核 CylinderKernel（提取出的核心算子正好是 sketch.circle + feature.extrude）。

用法：python3 scripts/demo_freecad.py [仓库目录]
不给目录时在临时目录里演示，结束后清理。
"""

from __future__ import annotations

import json
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from zcwt.core.repo import Repo  # noqa: E402
from zcwt.drivers.cylinder import CylinderKernel  # noqa: E402
from zcwt.drivers.freecad import FreeCADDriver  # noqa: E402


def _step(title: str) -> None:
    print(f"\n== {title} ==")


def write_fcstd(path: Path, radius: float, height: float) -> Path:
    """写一个最小的 FCStd（Body + Sketch(circle) + Pad），用于演示。"""
    xml = f"""<?xml version='1.0' encoding='utf-8'?>
<Document SchemaVersion="4" ProgramVersion="0.20R" FileVersion="1">
  <Properties>
    <Property name="Label" type="App::PropertyString"><String value="法兰毛坯"/></Property>
  </Properties>
  <Objects>
    <Object type="PartDesign::Body" name="Body" id="1" />
    <Object type="Sketcher::SketchObject" name="Sketch" id="2" />
    <Object type="PartDesign::Pad" name="Pad" id="3" />
  </Objects>
  <ObjectData>
    <Object name="Body">
      <Properties>
        <Property name="Group" type="App::PropertyLinkList">
          <LinkList count="2"><Link value="Sketch"/><Link value="Pad"/></LinkList>
        </Property>
        <Property name="Tip" type="App::PropertyLink"><Link value="Pad"/></Property>
      </Properties>
    </Object>
    <Object name="Sketch">
      <Properties>
        <Property name="Geometry" type="Part::PropertyGeometryList">
          <GeometryList count="1">
            <Geometry type="Part::GeomCircle"><Circle CenterX="0" CenterY="0" Radius="{radius}"/></Geometry>
          </GeometryList>
        </Property>
        <Property name="Constraints" type="Sketcher::PropertyConstraintList">
          <ConstraintList count="1">
            <Constrain Name="" Type="11" Value="{radius}" First="0" FirstPos="3" Second="-1" SecondPos="0" Third="-1" ThirdPos="0"/>
          </ConstraintList>
        </Property>
      </Properties>
    </Object>
    <Object name="Pad">
      <Properties>
        <Property name="Length" type="App::PropertyLength"><Float value="{height}"/></Property>
        <Property name="Profile" type="App::PropertyLinkSub"><LinkSub value="Sketch" count="0"/></Property>
      </Properties>
    </Object>
  </ObjectData>
</Document>
"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Document.xml", xml)
    return path


def run(repo_dir: Path) -> None:
    kernel = CylinderKernel()
    driver = FreeCADDriver()

    _step("1. 初始化仓库")
    repo = Repo.init(repo_dir)
    print(f"仓库：{repo.root}")
    print(f"提取方式：{'FreeCAD 桥接' if driver.bridge and driver.bridge.available else '纯 Python 降级读取'}")

    work = repo_dir.parent / "work"
    work.mkdir(parents=True, exist_ok=True)
    native = work / "flange.FCStd"

    _step("2. 从 .FCStd 提取配方 IR 并首次提交")
    write_fcstd(native, radius=10, height=20)
    ir10 = driver.extract(str(native))
    print(json.dumps(ir10, ensure_ascii=False, indent=2))
    c1 = repo.commit_asset("flange-001", ir10, kernel, "feat: 初始法兰毛坯 r=10 h=20")
    print(f"commit {c1.sha[:12]}  rebuild_hash {c1.rebuild_hash}")

    _step("3. 修改半径 10 → 12，重新提取并提交")
    write_fcstd(native, radius=12, height=20)
    ir12 = driver.extract(str(native))
    c2 = repo.commit_asset("flange-001", ir12, kernel, "feat: 半径 10 → 12")
    print(f"commit {c2.sha[:12]}  rebuild_hash {c2.rebuild_hash}")

    _step("4. 语义 diff")
    print(json.dumps(repo.diff("flange-001"), ensure_ascii=False, indent=2))

    _step("5. 重放校验")
    for rev in ("HEAD~1", "HEAD"):
        v = repo.verify("flange-001", rev, kernel)
        print(f"{rev}: ok={v.ok}  rebuild={v.rebuild_hash[:23]}…  stored={v.stored_hash[:23]}…")

    _step("6. 提交历史")
    for info in repo.log("flange-001"):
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
