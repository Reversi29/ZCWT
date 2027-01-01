# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""FreeCAD 真机冒烟脚本测试（用桥接替身，不需要真实 FreeCAD）。"""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from test_freecad_driver import fcstd_pad

from zcwt.drivers.freecad import FreeCADBridge

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_freecad.py"
FAKE_BRIDGE = Path(__file__).resolve().parent / "fake_freecad_bridge.py"


def _load():
    spec = importlib.util.spec_from_file_location("check_freecad", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_skip_when_no_freecad(capsys):
    module = _load()
    assert module.run(None) == 0
    out = capsys.readouterr().out
    assert "跳过：未找到 FreeCAD" in out
    assert "ZCWT_FREECAD" in out


def test_skip_strict(capsys):
    module = _load()
    assert module.run(None, strict=True) == 2
    assert "跳过：未找到 FreeCAD" in capsys.readouterr().out


def test_pass_with_fake_bridge(workdir, capsys):
    module = _load()
    bridge = FreeCADBridge([sys.executable, str(FAKE_BRIDGE)])
    fcstd = fcstd_pad(workdir / "a.FCStd", radius=10, height=20)
    assert module.run(bridge, fcstd=fcstd) == 0
    out = capsys.readouterr().out
    assert "重放：ok=True" in out
    assert "提取：a.FCStd → 2 个节点" in out
    assert "FreeCAD 冒烟检查通过" in out


def test_missing_fcstd_fails(workdir, capsys):
    module = _load()
    bridge = FreeCADBridge([sys.executable, str(FAKE_BRIDGE)])
    assert module.run(bridge, fcstd=workdir / "nope.FCStd") == 1
    err = capsys.readouterr().err
    assert "--fcstd 文件不存在" in err


def test_broken_bridge_fails(capsys):
    module = _load()
    bridge = FreeCADBridge([sys.executable, "-c", "import sys; sys.exit(3)"])
    assert module.run(bridge) == 1
    captured = capsys.readouterr()
    assert "FreeCAD 桥接失败" in captured.err
    assert "FreeCAD 冒烟检查失败" in captured.out


def test_main_with_nonexistent_freecad(capsys):
    module = _load()
    assert module.main(["--freecad", "/nonexistent/freecadcmd"]) == 1
    assert "FreeCAD 冒烟检查失败" in capsys.readouterr().err


def test_cli_via_env_wrapper(workdir):
    """通过 ZCWT_FREECAD 指向一个包装脚本（转调桥接替身），走完整 main 流程。"""
    wrapper = workdir / "freecadcmd"
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_BRIDGE}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    fcstd = fcstd_pad(workdir / "b.FCStd", radius=10, height=20)
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "ZCWT_FREECAD": str(wrapper)}
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--fcstd", str(fcstd)],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
    )
    assert proc.returncode == 0, proc.stderr
    assert "FreeCAD 冒烟检查通过" in proc.stdout
