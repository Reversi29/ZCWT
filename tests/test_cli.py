# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""命令行冒烟测试。"""

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
    )


def test_version():
    result = _run("--version")
    assert result.returncode == 0
    assert "zcwt 0.0.1" in result.stdout


def test_ir_validate_ok(tmp_path):
    doc = {
        "irVersion": "0.1",
        "asset": {"id": "cyl-001", "units": "mm"},
        "nodes": [
            {"id": "n1", "op": "sketch.circle", "params": {"radius": 10}},
            {"id": "n2", "op": "feature.extrude", "inputs": ["n1"], "params": {"depth": 20}},
        ],
        "output": "n2",
    }
    f = tmp_path / "cyl.json"
    f.write_text(json.dumps(doc), encoding="utf-8")
    result = _run("ir", "validate", str(f))
    assert result.returncode == 0
    assert "ok" in result.stdout


def test_ir_validate_bad(tmp_path):
    f = tmp_path / "bad.json"
    f.write_text(json.dumps({"irVersion": "0.1"}), encoding="utf-8")
    result = _run("ir", "validate", str(f))
    assert result.returncode == 1
    assert "error" in result.stderr
