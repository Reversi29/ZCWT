# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""重放内核注册表测试。"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from zcwt.core.kernels import (
    KERNEL_ENV,
    KernelRegistry,
    KernelRegistryError,
    default_kernels,
    kernel_for,
)
from zcwt.drivers.cylinder import CylinderKernel, cylinder_ir
from zcwt.drivers.freecad import FreeCADKernel

ROOT = Path(__file__).resolve().parents[1]


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    merged = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    merged.pop(KERNEL_ENV, None)
    merged.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=merged,
        cwd=ROOT,
    )


def _recipe(ops: list[str], source: str | None = None) -> dict:
    nodes = []
    for i, op in enumerate(ops, 1):
        node: dict = {"id": f"n{i}", "op": op, "inputs": [], "params": {}}
        if source is not None:
            node["meta"] = {"source": source}
        nodes.append(node)
    return {"irVersion": "0.1", "asset": {"id": "a", "units": "mm"}, "nodes": nodes, "output": "n1"}


def test_default_registry_ids():
    reg = default_kernels()
    assert reg.ids() == ("cylinder", "freecad")
    assert reg.has("cylinder") and reg.has("freecad")
    assert not reg.has("nope")
    assert isinstance(reg.default(), CylinderKernel)


def test_resolve_none_is_default():
    assert isinstance(kernel_for(None), CylinderKernel)


def test_resolve_cylinder_recipe():
    assert isinstance(kernel_for(cylinder_ir(10, 20)), CylinderKernel)


def test_resolve_by_source():
    """meta.source=freecad 的配方即使算子只是圆+拉伸，也选 FreeCAD 内核。"""
    recipe = cylinder_ir(10, 20)
    for node in recipe["nodes"]:
        node["meta"] = {"source": "freecad"}
    assert isinstance(kernel_for(recipe), FreeCADKernel)


def test_resolve_by_unique_ops():
    recipe = _recipe(["sketch.circle", "sketch.arc", "feature.revolve"])
    assert isinstance(kernel_for(recipe), FreeCADKernel)


def test_resolve_unknown_ops_falls_back_to_default():
    recipe = _recipe(["vendor.acme.thing"])
    assert isinstance(kernel_for(recipe), CylinderKernel)


def test_resolve_empty_nodes_is_default():
    assert isinstance(kernel_for({"nodes": []}), CylinderKernel)


def test_explicit_kernel_id_overrides_source():
    recipe = cylinder_ir(10, 20)
    for node in recipe["nodes"]:
        node["meta"] = {"source": "freecad"}
    assert isinstance(kernel_for(recipe, "cylinder"), CylinderKernel)
    assert isinstance(kernel_for(cylinder_ir(10, 20), "freecad"), FreeCADKernel)


def test_env_overrides(monkeypatch):
    monkeypatch.setenv(KERNEL_ENV, "freecad")
    assert isinstance(kernel_for(cylinder_ir(10, 20)), FreeCADKernel)
    monkeypatch.setenv(KERNEL_ENV, "nope")
    with pytest.raises(KernelRegistryError, match="未知内核：nope"):
        kernel_for(cylinder_ir(10, 20))


def test_unknown_kernel_lists_available():
    with pytest.raises(KernelRegistryError, match="cylinder, freecad"):
        kernel_for(cylinder_ir(10, 20), "solidworks")


def test_custom_registry_register_and_errors():
    reg = KernelRegistry()
    with pytest.raises(KernelRegistryError, match="没有默认内核"):
        reg.default()
    reg.register("demo", CylinderKernel, default=True)
    assert isinstance(reg.resolve(), CylinderKernel)
    with pytest.raises(KernelRegistryError, match="已注册"):
        reg.register("demo", CylinderKernel)
    with pytest.raises(KernelRegistryError, match="已有默认内核"):
        reg.register("other", CylinderKernel, default=True)
    with pytest.raises(KernelRegistryError, match="必须可调用"):
        reg.register("bad", None)  # type: ignore[arg-type]


def test_ambiguous_sources_raise():
    reg = KernelRegistry()
    reg.register("a", CylinderKernel, source="freecad", default=True)
    reg.register("b", CylinderKernel, source="freecad")
    with pytest.raises(KernelRegistryError, match="对应多个内核"):
        reg.resolve(_recipe(["sketch.circle"], source="freecad"))


def test_ambiguous_ops_without_default_raise():
    reg = KernelRegistry()
    reg.register("a", CylinderKernel)
    reg.register("b", FreeCADKernel)
    with pytest.raises(KernelRegistryError, match="可由多个内核重放"):
        reg.resolve(_recipe(["sketch.circle"]))


def test_cli_replay_with_explicit_kernel(workdir):
    f = workdir / "cyl.json"
    f.write_text(json.dumps(cylinder_ir(10, 20)), encoding="utf-8")
    result = _run("replay", str(f), "--kernel", "cylinder", env={})
    assert result.returncode == 0
    assert "ok: True" in result.stdout


def test_cli_replay_unknown_kernel(workdir):
    f = workdir / "cyl.json"
    f.write_text(json.dumps(cylinder_ir(10, 20)), encoding="utf-8")
    result = _run("replay", str(f), "--kernel", "nope", env={})
    assert result.returncode == 1
    assert "未知内核" in result.stderr


def test_cli_env_kernel_selects_kernel(workdir):
    f = workdir / "cyl.json"
    f.write_text(json.dumps(cylinder_ir(10, 20)), encoding="utf-8")
    result = _run("replay", str(f), env={KERNEL_ENV: "nope"})
    assert result.returncode == 1
    assert "未知内核：nope" in result.stderr


def test_cli_commit_verify_auto_kernel(workdir):
    repo_dir = workdir / "repo"
    init = _run("init", str(repo_dir), env={})
    assert init.returncode == 0, init.stderr
    f = workdir / "cyl.json"
    f.write_text(json.dumps(cylinder_ir(10, 20, asset_id="cyl-001")), encoding="utf-8")
    commit = _run("-C", str(repo_dir), "commit", str(f), "--asset", "cyl-001", "-m", "init", env={})
    assert commit.returncode == 0, commit.stderr
    verify = _run("-C", str(repo_dir), "verify", "--asset", "cyl-001", env={})
    assert verify.returncode == 0, verify.stderr
    assert "ok: 重放结果与提交一致" in verify.stdout


def test_cli_verify_content_asset_without_kernel(workdir):
    """内容资产校验不需要内核，ZCWT_KERNEL 指向未知内核也不应影响。"""
    repo_dir = workdir / "repo"
    assert _run("init", str(repo_dir), env={}).returncode == 0
    doc = workdir / "note.txt"
    doc.write_text("hello\n", encoding="utf-8")
    commit = _run(
        "-C", str(repo_dir), "commit", str(doc), "--asset", "note", "--type", "text", "-m", "add", env={}
    )
    assert commit.returncode == 0, commit.stderr
    verify = _run("-C", str(repo_dir), "verify", "--asset", "note", env={KERNEL_ENV: "nope"})
    assert verify.returncode == 0, verify.stderr
    assert "ok: 快照完整" in verify.stdout
