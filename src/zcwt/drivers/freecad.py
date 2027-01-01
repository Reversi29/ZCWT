# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""FreeCAD 驱动与重放内核。

- FreeCADDriver.extract：把 .FCStd 提取为通用配方 IR。
  优先通过 freecadcmd 子进程桥接（freecad_bridge.py，完整保真）；
  找不到 FreeCAD 时降级为纯 Python 读取 Document.xml（覆盖 PartDesign 常用特征）。
- FreeCADKernel.execute：通过同一桥接脚本用 FreeCAD Part 模块重建 B-rep，
  输出确定性的测量结果 JSON（体积、面积、包围盒、质心），作为快照内容。

桥接协议：写 request.json → 运行 `freecadcmd freecad_bridge.py request.json` → 读同目录 response.json。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from zcwt.drivers.freecad_ir import build_ir, read_fcstd_objects
from zcwt.ir.canonical import canonical_json
from zcwt.ir.diff import diff_documents
from zcwt.sdk.driver import DriverError

BRIDGE_SCRIPT = Path(__file__).with_name("freecad_bridge.py")
_FREECAD_NAMES = ("freecadcmd", "FreeCADCmd", "freecad")
_MACOS_APP = Path("/Applications/FreeCAD.app/Contents/MacOS/FreeCADCmd")


class FreeCADUnavailableError(DriverError):
    """本机没有可用的 FreeCAD，无法重放。"""


class FreeCADBridge:
    """通过子进程调用 FreeCAD 进程内桥接脚本。"""

    def __init__(self, command: list[str] | None = None, timeout: float = 120.0) -> None:
        self.command = command
        self.timeout = timeout

    @property
    def available(self) -> bool:
        return bool(self.command)

    @classmethod
    def discover(cls, exe: str | None = None) -> "FreeCADBridge | None":
        """定位 FreeCAD：环境变量 ZCWT_FREECAD → PATH → macOS 应用默认路径。"""
        explicit = exe is not None
        if exe is None:
            exe = os.environ.get("ZCWT_FREECAD") or ""
            explicit = bool(exe)
        if not exe:
            for name in _FREECAD_NAMES:
                found = shutil.which(name)
                if found:
                    exe = found
                    break
        if not exe and _MACOS_APP.is_file():
            exe = str(_MACOS_APP)
        if not exe:
            return None
        if not Path(exe).exists():
            if explicit:
                raise DriverError(f"ZCWT_FREECAD 指向的 FreeCAD 不存在：{exe}")
            return None
        return cls([exe, str(BRIDGE_SCRIPT)])

    def _call(self, request: dict[str, Any]) -> dict[str, Any]:
        if not self.command:
            raise FreeCADUnavailableError("未找到 FreeCAD（freecadcmd）")
        with tempfile.TemporaryDirectory(prefix="zcwt-fc-") as tmp:
            req = Path(tmp) / "request.json"
            out = Path(tmp) / "response.json"
            req.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
            env = {**os.environ, "ZCWT_BRIDGE_REQUEST": str(req)}
            try:
                proc = subprocess.run(
                    [*self.command, str(req)],
                    capture_output=True,
                    text=True,
                    timeout=self.timeout,
                    env=env,
                )
            except subprocess.TimeoutExpired as exc:
                raise DriverError(f"FreeCAD 桥接超时（{self.timeout}s）") from exc
            except OSError as exc:
                raise DriverError(f"无法启动 FreeCAD：{exc}") from exc
            if not out.exists():
                detail = (proc.stderr or proc.stdout or "").strip()
                raise DriverError(f"FreeCAD 桥接无响应（exit {proc.returncode}）：{detail[:500]}")
            response = json.loads(out.read_text(encoding="utf-8"))
        if not response.get("ok"):
            raise DriverError(str(response.get("error", "FreeCAD 桥接返回错误")))
        return response

    def extract(self, path: str, asset_id: str | None = None) -> dict[str, Any]:
        response = self._call(
            {"action": "extract", "input": str(Path(path).resolve()), "asset_id": asset_id or Path(path).stem}
        )
        ir = response.get("ir")
        if not isinstance(ir, dict):
            raise DriverError("FreeCAD 桥接返回的 IR 不合法")
        return ir

    def execute(self, doc: dict[str, Any]) -> dict[str, Any]:
        response = self._call({"action": "execute", "doc": doc})
        result = response.get("result")
        if not isinstance(result, dict):
            raise DriverError("FreeCAD 桥接返回的结果不合法")
        return result


class FreeCADDriver:
    """把 .FCStd 提取为配方 IR，并对两份 IR 做语义 diff。"""

    id = "freecad"
    mode = "recipe"

    def __init__(self, bridge: FreeCADBridge | None = None) -> None:
        self.bridge = bridge if bridge is not None else FreeCADBridge.discover()

    def extract(self, path: str) -> dict[str, Any]:
        p = Path(path)
        if not p.is_file():
            raise DriverError(f"文件不存在：{path}")
        asset_id = p.stem
        if self.bridge is not None and self.bridge.available:
            return self.bridge.extract(str(p), asset_id=asset_id)
        objects, label = read_fcstd_objects(p)
        return build_ir(objects, asset_id=asset_id, asset_name=label or asset_id)

    def diff(self, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
        return diff_documents(before, after)


class FreeCADKernel:
    """FreeCAD 重放内核：支持草图图元、拉伸/旋转、布尔、圆角/倒角。

    rebind_refs = True：内核按 refs.hint.freecad（如 "Edge1"）在重建后的 B-rep 上重绑定边。
    """

    name = "zcwt.kernel.freecad"
    rebind_refs = True
    _OPS = frozenset(
        {
            "sketch.circle",
            "sketch.line",
            "sketch.arc",
            "feature.extrude",
            "feature.revolve",
            "bool.union",
            "bool.cut",
            "bool.intersect",
            "feature.fillet",
            "feature.chamfer",
        }
    )

    def __init__(self, bridge: FreeCADBridge | None = None) -> None:
        self.bridge = bridge if bridge is not None else FreeCADBridge.discover()

    def supports(self, op: str) -> bool:
        return op in self._OPS

    def execute(self, doc: dict[str, Any]) -> bytes:
        if self.bridge is None or not self.bridge.available:
            raise FreeCADUnavailableError("未找到 FreeCAD（freecadcmd）；可设置 ZCWT_FREECAD 指向可执行文件")
        return canonical_json(self.bridge.execute(doc))
