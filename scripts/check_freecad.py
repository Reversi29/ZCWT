#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""FreeCAD 真机冒烟检查：定位 FreeCAD → 重放圆柱配方 → 校验测量结果与确定性。

用法：
    python3 scripts/check_freecad.py [--fcstd PATH] [--freecad EXE] [--strict]

- 找不到 FreeCAD 时打印安装 / 指定方式并跳过（退出码 0；--strict 时退出码 2）。
- --fcstd PATH 额外做一次桥接提取冒烟：提取 → 校验 IR。
- --freecad EXE 等价于设置 ZCWT_FREECAD 指向可执行文件。
- 退出码：0 通过或跳过；1 失败。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from zcwt.core.replay import replay  # noqa: E402
from zcwt.drivers.cylinder import cylinder_ir  # noqa: E402
from zcwt.drivers.freecad import FreeCADBridge, FreeCADDriver, FreeCADKernel  # noqa: E402
from zcwt.ir.validate import validate_document  # noqa: E402
from zcwt.sdk.driver import DriverError  # noqa: E402

RADIUS = 10.0
HEIGHT = 20.0


def _close(a: float, b: float, tol: float = 1e-3) -> bool:
    return math.isclose(a, b, rel_tol=tol, abs_tol=tol)


def _smoke_replay(bridge: FreeCADBridge) -> list[str]:
    problems: list[str] = []
    doc = cylinder_ir(RADIUS, HEIGHT, asset_id="smoke-cyl")
    kernel = FreeCADKernel(bridge=bridge)
    first = replay(doc, kernel)
    if not first.ok:
        problems.append(f"重放未完成：unresolved={list(first.unresolved)}")
    if first.degraded:
        problems.append(f"重放出现 degraded 算子：{list(first.degraded)}")
    try:
        measured = json.loads(first.snapshot)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        problems.append(f"重放结果不是合法 JSON：{exc}")
        return problems
    expected_volume = math.pi * RADIUS * RADIUS * HEIGHT
    # FreeCAD 桥接输出 "solid"；测试替身（演示内核）输出 "cylinder"
    if measured.get("shape") not in ("solid", "cylinder"):
        problems.append(f"shape 期望 solid，实际 {measured.get('shape')!r}")
    if not _close(float(measured.get("volume", 0.0)), expected_volume, tol=1e-4):
        problems.append(f"volume 期望约 {expected_volume:.4f}，实际 {measured.get('volume')}")
    bbox = measured.get("bbox") or []
    expected_bbox = [2 * RADIUS, 2 * RADIUS, HEIGHT]
    if len(bbox) != 3 or not all(_close(float(v), e) for v, e in zip(bbox, expected_bbox)):
        problems.append(f"bbox 期望 {expected_bbox}，实际 {bbox}")
    second = replay(doc, kernel)
    if second.rebuild_hash != first.rebuild_hash or second.snapshot != first.snapshot:
        problems.append("同一配方两次重放结果不一致（非确定性）")
    print(
        f"  重放：ok={first.ok} rebuild_hash={first.rebuild_hash[:23]}… "
        f"volume={measured.get('volume')} bbox={bbox}"
    )
    return problems


def _smoke_extract(bridge: FreeCADBridge, path: Path) -> list[str]:
    problems: list[str] = []
    if not path.is_file():
        return [f"--fcstd 文件不存在：{path}"]
    ir = FreeCADDriver(bridge=bridge).extract(str(path))
    problems.extend(f"提取的 IR 不合法：{err}" for err in validate_document(ir))
    nodes = ir.get("nodes") or []
    if not nodes:
        problems.append("提取结果没有任何节点")
    ops = [n.get("op") for n in nodes if isinstance(n, dict)]
    print(f"  提取：{path.name} → {len(nodes)} 个节点 {ops}")
    return problems


def run(bridge: FreeCADBridge | None, fcstd: Path | None = None, strict: bool = False) -> int:
    """执行冒烟检查，返回退出码。bridge 为 None 表示本机没有可用的 FreeCAD。"""
    if bridge is None or not bridge.available:
        print("跳过：未找到 FreeCAD（freecadcmd）。")
        print("  安装 FreeCAD 后重试，或用环境变量 ZCWT_FREECAD 指向可执行文件，例如：")
        print("    ZCWT_FREECAD=/Applications/FreeCAD.app/Contents/MacOS/FreeCADCmd python3 scripts/check_freecad.py")
        return 2 if strict else 0

    print(f"FreeCAD：{' '.join(bridge.command)}")
    problems: list[str] = []
    try:
        problems.extend(_smoke_replay(bridge))
        if fcstd is not None:
            problems.extend(_smoke_extract(bridge, fcstd))
    except DriverError as exc:
        problems.append(f"FreeCAD 桥接失败：{exc}")

    if problems:
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        print("FreeCAD 冒烟检查失败。")
        return 1
    print("FreeCAD 冒烟检查通过。")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="FreeCAD 真机冒烟检查")
    parser.add_argument("--fcstd", help="额外对指定 .FCStd 做一次桥接提取冒烟")
    parser.add_argument("--freecad", help="FreeCAD 可执行文件路径（等同设置 ZCWT_FREECAD）")
    parser.add_argument("--strict", action="store_true", help="找不到 FreeCAD 时返回 2 而不是 0")
    args = parser.parse_args(argv)

    try:
        bridge = FreeCADBridge.discover(args.freecad)
    except DriverError as exc:
        print(f"FreeCAD 冒烟检查失败：{exc}", file=sys.stderr)
        return 1
    fcstd = Path(args.fcstd).resolve() if args.fcstd else None
    return run(bridge, fcstd=fcstd, strict=args.strict)


if __name__ == "__main__":
    raise SystemExit(main())
