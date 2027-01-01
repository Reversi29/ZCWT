# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""FreeCAD 驱动测试：FCStd 提取、桥接协议、内核重放与仓库链路。"""

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

import zcwt.drivers.freecad as freecad_mod
from zcwt.core.repo import Repo
from zcwt.core.replay import replay
from zcwt.drivers.cylinder import CylinderKernel, cylinder_ir
from zcwt.drivers.freecad import (
    FreeCADBridge,
    FreeCADDriver,
    FreeCADKernel,
    FreeCADUnavailableError,
)
from zcwt.drivers.freecad_ir import build_ir, read_fcstd_objects
from zcwt.ir.validate import validate_document
from zcwt.sdk.driver import DriverError

ROOT = Path(__file__).resolve().parents[1]
FAKE_BRIDGE = Path(__file__).resolve().parent / "fake_freecad_bridge.py"


# ---- 合成 FCStd 夹具 ----


def _write_fcstd(path: Path, objects_xml: str, data_xml: str, label: str = "测试零件") -> None:
    xml = f"""<?xml version='1.0' encoding='utf-8'?>
<Document SchemaVersion="4" ProgramVersion="0.20R" FileVersion="1">
  <Properties>
    <Property name="Label" type="App::PropertyString"><String value="{label}"/></Property>
  </Properties>
  <Objects>
{objects_xml}
  </Objects>
  <ObjectData>
{data_xml}
  </ObjectData>
</Document>
"""
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Document.xml", xml)


def fcstd_pad(path: Path, radius: float = 10, height: float = 20, placement=None, label: str = "圆柱零件") -> Path:
    placement_xml = ""
    if placement is not None:
        px, py, pz, q3 = placement
        placement_xml = (
            '<Property name="Placement" type="App::PropertyPlacement">'
            f'<PropertyPlacement Px="{px}" Py="{py}" Pz="{pz}" Q0="0" Q1="0" Q2="0" Q3="{q3}" A="0"/>'
            "</Property>"
        )
    objects = """
    <Object type="PartDesign::Body" name="Body" id="1" />
    <Object type="Sketcher::SketchObject" name="Sketch" id="2" />
    <Object type="PartDesign::Pad" name="Pad" id="3" />"""
    data = f"""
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
        <Property name="Label" type="App::PropertyString"><String value="Sketch"/></Property>
        <Property name="Geometry" type="Part::PropertyGeometryList">
          <GeometryList count="1">
            <Geometry type="Part::GeomCircle">
              <Circle CenterX="0" CenterY="0" CenterZ="0" NormalX="0" NormalY="0" NormalZ="1" Radius="{radius}"/>
            </Geometry>
          </GeometryList>
        </Property>
        <Property name="Constraints" type="Sketcher::PropertyConstraintList">
          <ConstraintList count="1">
            <Constrain Name="" Type="11" Value="{radius}" First="0" FirstPos="3" Second="-1" SecondPos="0" Third="-1" ThirdPos="0"/>
          </ConstraintList>
        </Property>
        {placement_xml}
      </Properties>
    </Object>
    <Object name="Pad">
      <Properties>
        <Property name="Label" type="App::PropertyString"><String value="Pad"/></Property>
        <Property name="Length" type="App::PropertyLength"><Float value="{height}"/></Property>
        <Property name="Reversed" type="App::PropertyBool"><Bool value="false"/></Property>
        <Property name="Profile" type="App::PropertyLinkSub"><LinkSub value="Sketch" count="0"/></Property>
      </Properties>
    </Object>"""
    _write_fcstd(path, objects, data, label)
    return path


def fcstd_pocket(path: Path) -> Path:
    objects = """
    <Object type="PartDesign::Body" name="Body" id="1" />
    <Object type="Sketcher::SketchObject" name="Sketch" id="2" />
    <Object type="PartDesign::Pad" name="Pad" id="3" />
    <Object type="Sketcher::SketchObject" name="Sketch2" id="4" />
    <Object type="PartDesign::Pocket" name="Pocket" id="5" />"""
    data = """
    <Object name="Body">
      <Properties>
        <Property name="Group" type="App::PropertyLinkList">
          <LinkList count="4"><Link value="Sketch"/><Link value="Pad"/><Link value="Sketch2"/><Link value="Pocket"/></LinkList>
        </Property>
        <Property name="Tip" type="App::PropertyLink"><Link value="Pocket"/></Property>
      </Properties>
    </Object>
    <Object name="Sketch">
      <Properties>
        <Property name="Geometry" type="Part::PropertyGeometryList">
          <GeometryList count="1">
            <Geometry type="Part::GeomCircle"><Circle CenterX="0" CenterY="0" Radius="10"/></Geometry>
          </GeometryList>
        </Property>
      </Properties>
    </Object>
    <Object name="Pad">
      <Properties>
        <Property name="Length" type="App::PropertyLength"><Float value="20"/></Property>
        <Property name="Profile" type="App::PropertyLinkSub"><LinkSub value="Sketch" count="0"/></Property>
      </Properties>
    </Object>
    <Object name="Sketch2">
      <Properties>
        <Property name="Geometry" type="Part::PropertyGeometryList">
          <GeometryList count="1">
            <Geometry type="Part::GeomCircle"><Circle CenterX="0" CenterY="0" Radius="2"/></Geometry>
          </GeometryList>
        </Property>
      </Properties>
    </Object>
    <Object name="Pocket">
      <Properties>
        <Property name="Length" type="App::PropertyLength"><Float value="5"/></Property>
        <Property name="Profile" type="App::PropertyLinkSub"><LinkSub value="Sketch2" count="0"/></Property>
      </Properties>
    </Object>"""
    _write_fcstd(path, objects, data, "带孔的零件")
    return path


def fcstd_mixed(path: Path) -> Path:
    objects = """
    <Object type="PartDesign::Body" name="Body" id="1" />
    <Object type="Sketcher::SketchObject" name="Sketch" id="2" />
    <Object type="PartDesign::Pad" name="Pad" id="3" />
    <Object type="PartDesign::Fillet" name="Fillet" id="4" />
    <Object type="Part::Box" name="Box" id="5" />"""
    data = """
    <Object name="Body">
      <Properties>
        <Property name="Group" type="App::PropertyLinkList">
          <LinkList count="3"><Link value="Sketch"/><Link value="Pad"/><Link value="Fillet"/></LinkList>
        </Property>
        <Property name="Tip" type="App::PropertyLink"><Link value="Fillet"/></Property>
      </Properties>
    </Object>
    <Object name="Sketch">
      <Properties>
        <Property name="Geometry" type="Part::PropertyGeometryList">
          <GeometryList count="4">
            <Geometry type="Part::GeomCircle"><Circle CenterX="0" CenterY="0" Radius="10"/></Geometry>
            <Geometry type="Part::GeomArcOfCircle">
              <ArcOfCircle CenterX="0" CenterY="0" Radius="5" StartAngle="0" EndAngle="1.5707963267948966"/>
            </Geometry>
            <Geometry type="Part::GeomLineSegment">
              <LineSegment StartX="0" StartY="0" StartZ="0" EndX="10" EndY="0" EndZ="0"/>
            </Geometry>
            <Geometry type="Part::GeomBSpline"><BSpline Degree="3"/></Geometry>
          </GeometryList>
        </Property>
        <Property name="Constraints" type="Sketcher::PropertyConstraintList">
          <ConstraintList count="2">
            <Constrain Name="" Type="1" Value="0" First="0" FirstPos="1" Second="1" SecondPos="1" Third="-1" ThirdPos="0"/>
            <Constrain Name="相等" Type="12" Value="0" First="0" FirstPos="0" Second="2" SecondPos="0" Third="-1" ThirdPos="0"/>
          </ConstraintList>
        </Property>
      </Properties>
    </Object>
    <Object name="Pad">
      <Properties>
        <Property name="Length" type="App::PropertyLength"><Float value="20"/></Property>
        <Property name="Profile" type="App::PropertyLinkSub"><LinkSub value="Sketch" count="0"/></Property>
      </Properties>
    </Object>
    <Object name="Fillet">
      <Properties>
        <Property name="Radius" type="App::PropertyLength"><Float value="1"/></Property>
        <Property name="Base" type="App::PropertyLinkSub">
          <LinkSub value="Pad" count="1"><SubList count="1"><Sub value="Edge1"/></SubList></LinkSub>
        </Property>
      </Properties>
    </Object>
    <Object name="Box">
      <Properties>
        <Property name="Length" type="App::PropertyLength"><Float value="10"/></Property>
        <Property name="Width" type="App::PropertyLength"><Float value="5"/></Property>
        <Property name="Height" type="App::PropertyLength"><Float value="2"/></Property>
      </Properties>
    </Object>"""
    _write_fcstd(path, objects, data, "混合文档")
    return path


def _bridge() -> FreeCADBridge:
    return FreeCADBridge([sys.executable, str(FAKE_BRIDGE)])


# ---- 降级读取与映射 ----


def test_read_fcstd_and_build_ir(workdir):
    src = fcstd_pad(workdir / "flange.FCStd", radius=10, height=20)
    objects, label = read_fcstd_objects(src)
    assert [o["name"] for o in objects] == ["Body", "Sketch", "Pad"]
    assert label == "圆柱零件"

    ir = build_ir(objects, asset_id="flange", asset_name=label)
    assert validate_document(ir) == []
    assert ir["asset"] == {"id": "flange", "name": "圆柱零件", "units": "mm"}
    assert [n["op"] for n in ir["nodes"]] == ["sketch.circle", "sketch.constraint", "feature.extrude"]
    circle, constraint, pad = ir["nodes"]
    assert circle["id"] == "Sketch.g0"
    assert circle["params"] == {"center": [0.0, 0.0], "radius": 10.0}
    assert constraint["id"] == "Sketch.c0"
    assert constraint["params"] == {"type": "radius", "value": 10.0}
    assert constraint["inputs"] == ["Sketch.g0"]
    assert pad["id"] == "Pad"
    assert pad["inputs"] == ["Sketch.g0"]
    assert pad["params"] == {"depth": 20.0, "direction": "+Z"}
    assert ir["output"] == "Pad"


def test_pocket_maps_to_bool_cut(workdir):
    src = fcstd_pocket(workdir / "hole.FCStd")
    ir = build_ir(read_fcstd_objects(src)[0], asset_id="hole")
    assert validate_document(ir) == []
    ops = [n["op"] for n in ir["nodes"]]
    assert ops == [
        "sketch.circle",
        "feature.extrude",
        "sketch.circle",
        "feature.extrude",
        "bool.cut",
    ]
    by_id = {n["id"]: n for n in ir["nodes"]}
    assert by_id["Pocket.tool"]["params"] == {"depth": 5.0, "direction": "+Z"}
    assert by_id["Pocket.tool"]["inputs"] == ["Sketch2.g0"]
    assert by_id["Pocket"]["inputs"] == ["Pad", "Pocket.tool"]
    assert ir["output"] == "Pocket"


def test_fillet_refs_and_vendor_opaque(workdir):
    src = fcstd_mixed(workdir / "mixed.FCStd")
    ir = build_ir(read_fcstd_objects(src)[0], asset_id="mixed")
    assert validate_document(ir) == []
    by_id = {n["id"]: n for n in ir["nodes"]}

    assert by_id["Sketch.g1"]["op"] == "sketch.arc"
    assert by_id["Sketch.g1"]["params"] == {
        "center": [0.0, 0.0],
        "radius": 5.0,
        "start_angle": 0.0,
        "end_angle": 90.0,
    }
    assert by_id["Sketch.g2"]["op"] == "sketch.line"
    assert by_id["Sketch.g2"]["params"] == {"start": [0.0, 0.0], "end": [10.0, 0.0]}
    assert by_id["Sketch.g3"]["op"] == "vendor.freecad.Part_GeomBSpline"
    assert by_id["Sketch.g3"]["params"] == {"attrs": {"Degree": 3.0}}

    assert by_id["Sketch.c0"]["params"] == {"type": "coincident"}
    assert by_id["Sketch.c1"]["params"] == {"type": "equal", "name": "相等"}

    fillet = by_id["Fillet"]
    assert fillet["op"] == "feature.fillet"
    assert fillet["inputs"] == ["Pad"]
    assert fillet["params"] == {"radius": 1.0}
    assert fillet["refs"] == [{"kind": "edge", "hint": {"freecad": "Edge1"}}]

    box = by_id["Box"]
    assert box["op"] == "vendor.freecad.Part_Box"
    assert box["params"] == {"Length": 10.0, "Width": 5.0, "Height": 2.0}
    assert ir["output"] == "Fillet"


def test_sketch_placement_becomes_transform(workdir):
    src = fcstd_pad(workdir / "offset.FCStd", placement=(0, 0, 5, 1.0))
    ir = build_ir(read_fcstd_objects(src)[0], asset_id="offset")
    assert validate_document(ir) == []
    by_id = {n["id"]: n for n in ir["nodes"]}
    transform = by_id["Sketch.placement"]
    assert transform["op"] == "transform"
    assert transform["inputs"] == ["Sketch.g0"]
    assert transform["params"] == {"translation": [0.0, 0.0, 5.0], "rotation": [0.0, 0.0, 0.0, 1.0]}
    assert by_id["Pad"]["inputs"] == ["Sketch.placement"]


# ---- 驱动 ----


def test_driver_fallback_without_freecad(workdir):
    src = fcstd_pad(workdir / "flange.FCStd")
    driver = FreeCADDriver(bridge=FreeCADBridge(None))
    ir = driver.extract(str(src))
    assert ir["asset"]["id"] == "flange"
    assert ir["output"] == "Pad"


def test_driver_uses_bridge_when_available(workdir):
    src = fcstd_pad(workdir / "flange.FCStd")
    ir = FreeCADDriver(bridge=_bridge()).extract(str(src))
    assert ir["asset"]["id"] == "flange"
    assert ir["asset"]["name"] == "via-bridge"
    assert ir["output"] == "n2"


def test_driver_missing_file(workdir):
    with pytest.raises(DriverError):
        FreeCADDriver(bridge=FreeCADBridge(None)).extract(str(workdir / "nope.FCStd"))


def test_driver_rejects_bad_zip(workdir):
    bad = workdir / "bad.FCStd"
    bad.write_text("not a zip", encoding="utf-8")
    with pytest.raises(DriverError):
        FreeCADDriver(bridge=FreeCADBridge(None)).extract(str(bad))


def test_driver_diff_radius_change(workdir):
    a = FreeCADDriver(bridge=FreeCADBridge(None)).extract(str(fcstd_pad(workdir / "a.FCStd", radius=10)))
    b = FreeCADDriver(bridge=FreeCADBridge(None)).extract(str(fcstd_pad(workdir / "b.FCStd", radius=12)))
    diff = FreeCADDriver(bridge=FreeCADBridge(None)).diff(a, b)
    assert {"kind": "param.changed", "node": "Sketch.g0", "param": "radius", "before": 10.0, "after": 12.0} in diff["changes"]
    assert {"kind": "param.changed", "node": "Sketch.c0", "param": "value", "before": 10.0, "after": 12.0} in diff["changes"]


# ---- 桥接定位 ----


def test_bridge_discover_from_env(monkeypatch):
    monkeypatch.setenv("ZCWT_FREECAD", sys.executable)
    bridge = FreeCADBridge.discover()
    assert bridge is not None
    assert bridge.command[0] == sys.executable
    assert bridge.command[1].endswith("freecad_bridge.py")


def test_bridge_discover_missing_env_raises(monkeypatch):
    monkeypatch.setenv("ZCWT_FREECAD", "/nonexistent/freecadcmd")
    with pytest.raises(DriverError):
        FreeCADBridge.discover()


def test_bridge_discover_none_when_absent(monkeypatch):
    monkeypatch.delenv("ZCWT_FREECAD", raising=False)
    monkeypatch.setattr(freecad_mod.shutil, "which", lambda name: None)
    monkeypatch.setattr(freecad_mod, "_MACOS_APP", Path("/nonexistent/FreeCADCmd"))
    assert FreeCADBridge.discover() is None


# ---- 内核 ----


def test_kernel_ops_and_unavailable(workdir):
    kernel = FreeCADKernel(bridge=FreeCADBridge(None))
    assert kernel.rebind_refs is True
    assert kernel.supports("feature.extrude")
    assert kernel.supports("feature.fillet")
    assert not kernel.supports("pattern.linear")
    with pytest.raises(FreeCADUnavailableError):
        kernel.execute(cylinder_ir(10, 20))


def test_kernel_execute_via_bridge():
    kernel = FreeCADKernel(bridge=_bridge())
    doc = cylinder_ir(10, 20)
    snapshot = kernel.execute(doc)
    solid = json.loads(snapshot)
    assert solid["shape"] == "cylinder"
    assert solid["radius"] == 10
    assert solid["height"] == 20
    result = replay(doc, kernel)
    assert result.ok
    assert result.degraded == ()


def test_kernel_error_propagates():
    kernel = FreeCADKernel(bridge=_bridge())
    doc = cylinder_ir(10, 20, asset_id="boom")
    with pytest.raises(DriverError, match="simulated failure"):
        kernel.execute(doc)


def test_repo_chain_with_freecad_kernel(workdir):
    repo = Repo.init(workdir / "repo")
    kernel = FreeCADKernel(bridge=_bridge())
    repo.commit_asset("cyl-001", cylinder_ir(10, 20), kernel, "r=10")
    repo.commit_asset("cyl-001", cylinder_ir(12, 20), kernel, "r=12")
    assert repo.diff("cyl-001")["changes"] == [
        {"kind": "param.changed", "node": "n1", "param": "radius", "before": 10, "after": 12}
    ]
    for rev in ("HEAD~1", "HEAD"):
        result = repo.verify("cyl-001", rev, kernel)
        assert result.ok
        assert result.kind == "recipe"


# ---- 命令行与演示 ----


def _run_cli(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=env,
    )


def test_cli_extract_fcstd(workdir):
    src = fcstd_pad(workdir / "flange.FCStd")
    out = workdir / "recipe.json"
    result = _run_cli("extract", str(src), "-o", str(out))
    assert result.returncode == 0, result.stderr
    ir = json.loads(out.read_text(encoding="utf-8"))
    assert [n["op"] for n in ir["nodes"]] == ["sketch.circle", "sketch.constraint", "feature.extrude"]
    assert ir["output"] == "Pad"


def test_demo_freecad_script_runs(workdir):
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "demo_freecad.py"), str(workdir / "demo")],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    assert "param.changed" in result.stdout
    assert "ok=True" in result.stdout
    assert "演示完成" in result.stdout
