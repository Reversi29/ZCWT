# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""圆柱端到端链路测试：提取 → IR → 提交 → 改半径 → diff → 重放校验。"""

import json
import subprocess
import sys
from pathlib import Path

from zcwt.core.repo import Repo
from zcwt.drivers.cylinder import CylinderDriver, CylinderKernel

ROOT = Path(__file__).resolve().parents[1]


def test_cylinder_end_to_end(workdir):
    driver = CylinderDriver()
    kernel = CylinderKernel()
    repo = Repo.init(workdir / "repo")

    native = workdir / "cylinder.json"
    native.write_text(json.dumps({"radius": 10, "height": 20}), encoding="utf-8")

    ir10 = driver.extract(str(native))
    c1 = repo.commit_asset("cyl-001", ir10, kernel, "r=10")

    native.write_text(json.dumps({"radius": 12, "height": 20}), encoding="utf-8")
    ir12 = driver.extract(str(native))
    c2 = repo.commit_asset("cyl-001", ir12, kernel, "r=12")

    assert c1.rebuild_hash != c2.rebuild_hash

    diff = repo.diff("cyl-001")
    assert diff["changes"] == [
        {"kind": "param.changed", "node": "n1", "param": "radius", "before": 10, "after": 12}
    ]

    assert repo.verify("cyl-001", "HEAD~1", kernel).ok
    assert repo.verify("cyl-001", "HEAD", kernel).ok

    snapshot = json.loads(repo.read_snapshot("cyl-001"))
    assert snapshot["radius"] == 12
    assert snapshot["volume"] == round(3.141592653589793 * 144 * 20, 6)

    stats = repo.cas.stats()
    assert stats["blobs"] == 2
    assert stats["dedup_ratio"] >= 1.0


def test_demo_script_runs(workdir):
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "demo_cylinder.py"), str(workdir / "demo")],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    assert "param.changed" in result.stdout
    assert "ok=True" in result.stdout
    assert "演示完成" in result.stdout


def test_cli_chain(workdir):
    env = {"PYTHONPATH": str(ROOT / "src")}

    def run(*args: str) -> subprocess.CompletedProcess:
        import os

        return subprocess.run(
            [sys.executable, "-m", "zcwt.cli", *args],
            capture_output=True,
            text=True,
            cwd=ROOT,
            env={**os.environ, **env},
        )

    repo_dir = workdir / "repo"
    assert run("init", str(repo_dir)).returncode == 0

    recipe_a = workdir / "a.json"
    recipe_b = workdir / "b.json"
    recipe_a.write_text(json.dumps(CylinderDriver().extract(str(_native(workdir, 10)))), encoding="utf-8")
    recipe_b.write_text(json.dumps(CylinderDriver().extract(str(_native(workdir, 12)))), encoding="utf-8")

    r = run("-C", str(repo_dir), "commit", str(recipe_a), "--asset", "cyl-001", "-m", "r=10")
    assert r.returncode == 0, r.stderr
    r = run("-C", str(repo_dir), "commit", str(recipe_b), "--asset", "cyl-001", "-m", "r=12")
    assert r.returncode == 0, r.stderr

    r = run("-C", str(repo_dir), "diff", "--asset", "cyl-001")
    assert r.returncode == 0, r.stderr
    assert "param.changed" in r.stdout

    r = run("-C", str(repo_dir), "verify", "--asset", "cyl-001", "HEAD~1")
    assert r.returncode == 0, r.stderr
    assert "ok" in r.stdout

    r = run("-C", str(repo_dir), "log", "--asset", "cyl-001")
    assert "r=12" in r.stdout and "r=10" in r.stdout

    r = run("-C", str(repo_dir), "cas", "stats")
    assert json.loads(r.stdout)["blobs"] == 2


def _native(workdir: Path, radius: float) -> Path:
    p = workdir / f"native-{radius}.json"
    p.write_text(json.dumps({"radius": radius, "height": 20}), encoding="utf-8")
    return p
