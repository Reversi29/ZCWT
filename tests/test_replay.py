# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""重放引擎与演示内核测试。"""

import copy
import json
import math

import pytest

from zcwt.core.replay import rebuild_hash, replay
from zcwt.drivers.cylinder import (
    CylinderDriver,
    CylinderKernel,
    box_ir,
    cylinder_ir,
    sphere_ir,
    torus_ir,
    tube_ir,
)
from zcwt.ir.validate import ValidationError


def test_replay_cylinder_ok():
    result = replay(cylinder_ir(10, 20), CylinderKernel())
    assert result.ok
    assert result.rebuild_hash == rebuild_hash(result.snapshot)
    assert result.rebuild_hash.startswith("sha256:")
    assert result.degraded == ()
    solid = json.loads(result.snapshot)
    assert solid["shape"] == "cylinder"
    assert solid["radius"] == 10
    assert solid["height"] == 20


def test_radius_change_changes_hash():
    a = replay(cylinder_ir(10, 20), CylinderKernel())
    b = replay(cylinder_ir(12, 20), CylinderKernel())
    assert a.rebuild_hash != b.rebuild_hash


def test_replay_is_deterministic():
    doc = cylinder_ir(10, 20)
    assert replay(doc, CylinderKernel()).rebuild_hash == replay(copy.deepcopy(doc), CylinderKernel()).rebuild_hash


def test_parameter_expression_resolved():
    doc = cylinder_ir(10, 20)
    doc["parameters"] = [{"name": "R", "value": 10}]
    doc["nodes"][0]["params"]["radius"] = "@R"
    result = replay(doc, CylinderKernel())
    assert json.loads(result.snapshot)["radius"] == 10


def test_unknown_vendor_op_is_degraded():
    doc = cylinder_ir(10, 20)
    doc["nodes"].append({"id": "n3", "op": "vendor.acme.magic", "inputs": ["n2"], "params": {}})
    result = replay(doc, CylinderKernel())
    assert result.ok
    assert result.degraded == ("n3",)


def test_refs_make_replay_unresolved():
    doc = cylinder_ir(10, 20)
    doc["nodes"][1]["refs"] = [{"kind": "edge", "hint": {"index": 0}}]
    result = replay(doc, CylinderKernel())
    assert not result.ok
    assert result.unresolved == ("n2",)


def test_kernel_declaring_rebind_refs_is_not_unresolved():
    class RebindKernel:
        name = "test.rebind"
        rebind_refs = True

        def supports(self, op):
            return op == "feature.extrude"

        def execute(self, doc):
            return b"{}"

    doc = cylinder_ir(10, 20)
    doc["nodes"][1]["refs"] = [{"kind": "edge", "hint": {"freecad": "Edge1"}}]
    result = replay(doc, RebindKernel())
    assert result.ok
    assert result.unresolved == ()


def test_invalid_doc_raises():
    with pytest.raises(ValidationError):
        replay({"irVersion": "0.1"}, CylinderKernel())


def test_driver_extract_and_diff(workdir):
    src = workdir / "cylinder.json"
    src.write_text(json.dumps({"radius": 10, "height": 20}), encoding="utf-8")
    driver = CylinderDriver()
    doc = driver.extract(str(src))
    assert doc == cylinder_ir(10, 20)
    diff = driver.diff(doc, cylinder_ir(12, 20))
    assert diff["summary"]["total"] == 1


def test_replay_box_ok():
    """矩形草图 + 拉伸：演示内核同样支持（长方体）。"""
    doc = box_ir(40, 24, 16)
    assert [n["op"] for n in doc["nodes"]] == ["sketch.rectangle", "feature.extrude"]
    result = replay(doc, CylinderKernel())
    assert result.ok and result.degraded == () and result.unresolved == ()
    solid = json.loads(result.snapshot)
    assert solid == {
        "shape": "box",
        "width": 40.0,
        "height": 24.0,
        "depth": 16.0,
        "volume": 15360.0,
        "surface_area": 3968.0,
        "bbox": [40.0, 24.0, 16.0],
    }
    assert CylinderKernel().supports("sketch.rectangle") and CylinderKernel().supports("sketch.circle")


def test_replay_box_parameters_and_errors():
    doc = box_ir(10, 20, 30)
    doc["parameters"] = [{"name": "W", "value": 10}, {"name": "D", "value": 30}]
    doc["nodes"][0]["params"]["width"] = "@W"
    doc["nodes"][1]["params"]["depth"] = "@D"
    solid = json.loads(replay(doc, CylinderKernel()).snapshot)
    assert (solid["width"], solid["height"], solid["depth"]) == (10.0, 20.0, 30.0)

    # 非正尺寸：草图与拉伸都拒绝
    with pytest.raises(ValueError, match="width 不合法"):
        replay(box_ir(0, 20, 30), CylinderKernel())
    with pytest.raises(ValueError, match="height 不合法"):
        replay(box_ir(10, -1, 30), CylinderKernel())
    with pytest.raises(ValueError, match="depth 不合法"):
        replay(box_ir(10, 20, 0), CylinderKernel())
    # 拉伸的输入不是圆形 / 矩形（缺输入）同样拒绝
    doc = box_ir(10, 20, 30)
    doc["nodes"][1]["inputs"] = []
    with pytest.raises(ValueError, match="需要恰好一个圆形或矩形输入"):
        replay(doc, CylinderKernel())


def test_replay_revolve_sphere_and_torus():
    """圆 + 旋转：圆心在轴上 → 球体；圆心离轴 d > r → 圆环。"""
    doc = sphere_ir(10)
    assert [n["op"] for n in doc["nodes"]] == ["sketch.circle", "feature.revolve"]
    assert doc["nodes"][1]["params"] == {"angle": 360, "axis": "Z"}
    assert CylinderKernel().supports("feature.revolve")
    result = replay(doc, CylinderKernel())
    assert result.ok and result.degraded == () and result.unresolved == ()
    solid = json.loads(result.snapshot)
    assert solid == {
        "shape": "sphere",
        "radius": 10.0,
        "volume": round(4 / 3 * math.pi * 10**3, 6),
        "surface_area": round(4 * math.pi * 10 * 10, 6),
        "bbox": [20.0, 20.0, 20.0],
    }

    solid = json.loads(replay(torus_ir(20, 5), CylinderKernel()).snapshot)
    assert solid == {
        "shape": "torus",
        "major_radius": 20.0,
        "minor_radius": 5.0,
        "volume": round(2 * math.pi**2 * 20 * 25, 6),
        "surface_area": round(4 * math.pi**2 * 20 * 5, 6),
        "bbox": [50.0, 50.0, 10.0],
    }


def test_replay_revolve_rectangle_tube_and_cylinder():
    """矩形 + 旋转：内缘离轴 → 圆管；内缘贴轴 → 实心圆柱；矩形在轴左侧按镜像处理。"""
    doc = tube_ir(10, 6, 20)
    assert [n["op"] for n in doc["nodes"]] == ["sketch.rectangle", "feature.revolve"]
    result = replay(doc, CylinderKernel())
    assert result.ok and result.degraded == () and result.unresolved == ()
    solid = json.loads(result.snapshot)
    assert solid == {
        "shape": "tube",
        "outer_radius": 10.0,
        "inner_radius": 6.0,
        "height": 20.0,
        "volume": round(math.pi * (10**2 - 6**2) * 20, 6),
        "surface_area": round(2 * math.pi * (10 + 6) * 20 + 2 * math.pi * (10**2 - 6**2), 6),
        "bbox": [20.0, 20.0, 20.0],
    }

    # inner_radius = 0：矩形内缘贴轴 → 实心圆柱
    solid = json.loads(replay(tube_ir(10, 0, 20), CylinderKernel()).snapshot)
    assert solid["shape"] == "cylinder" and solid["radius"] == 10.0 and solid["height"] == 20.0
    assert solid["volume"] == round(math.pi * 10 * 10 * 20, 6)

    # 矩形整体在轴左侧（center x = -8）：镜像后仍是同一个圆管
    mirrored = tube_ir(10, 6, 20)
    mirrored["nodes"][0]["params"]["center"] = [-8, 0]
    solid = json.loads(replay(mirrored, CylinderKernel()).snapshot)
    assert (solid["shape"], solid["outer_radius"], solid["inner_radius"]) == ("tube", 10.0, 6.0)


def test_replay_revolve_parameters_and_errors():
    doc = sphere_ir(10)
    doc["parameters"] = [{"name": "R", "value": 12}, {"name": "A", "value": 360}]
    doc["nodes"][0]["params"]["radius"] = "@R"
    doc["nodes"][1]["params"]["angle"] = "@A"
    doc["nodes"][1]["params"]["axis"] = "z"  # 大小写不敏感
    solid = json.loads(replay(doc, CylinderKernel()).snapshot)
    assert solid["shape"] == "sphere" and solid["radius"] == 12.0
    # 缺省 angle / axis：按整周绕 Z 轴处理
    plain = sphere_ir(10)
    del plain["nodes"][1]["params"]["angle"]
    del plain["nodes"][1]["params"]["axis"]
    assert json.loads(replay(plain, CylinderKernel()).snapshot)["shape"] == "sphere"
    # center 的元素也可写 @name（圆心离轴 @D、半径 @r）
    tor = torus_ir(20, 5)
    tor["parameters"] = [{"name": "D", "value": 20}, {"name": "r", "value": 5}]
    tor["nodes"][0]["params"]["center"] = ["@D", 0]
    tor["nodes"][0]["params"]["radius"] = "@r"
    solid = json.loads(replay(tor, CylinderKernel()).snapshot)
    assert (solid["shape"], solid["major_radius"], solid["minor_radius"]) == ("torus", 20.0, 5.0)
    tor["nodes"][0]["params"]["center"] = ["@NOPE", 0]
    with pytest.raises(ValueError, match="未定义参数"):
        replay(tor, CylinderKernel())

    # 圆与旋转轴相交（圆心到轴距离 ≤ 半径）
    with pytest.raises(ValueError, match="圆与旋转轴相交"):
        replay(torus_ir(5, 5), CylinderKernel())
    with pytest.raises(ValueError, match="圆与旋转轴相交"):
        replay(torus_ir(5, 10), CylinderKernel())
    # 矩形跨过旋转轴（内缘在轴左侧且外缘在轴右侧）
    cross = tube_ir(10, 6, 20)
    cross["nodes"][0]["params"]["center"] = [1, 0]  # 宽 4 → x ∈ [-1, 3]
    with pytest.raises(ValueError, match="矩形与旋转轴相交"):
        replay(cross, CylinderKernel())
    # 只支持整周 360° 绕 Z 轴
    doc = sphere_ir(10)
    doc["nodes"][1]["params"]["angle"] = 180
    with pytest.raises(ValueError, match="只支持整周 360"):
        replay(doc, CylinderKernel())
    doc = sphere_ir(10)
    doc["nodes"][1]["params"]["axis"] = "X"
    with pytest.raises(ValueError, match="只支持绕 Z 轴"):
        replay(doc, CylinderKernel())
    # 旋转的输入不是圆形 / 矩形；center 不合法
    doc = sphere_ir(10)
    doc["nodes"][1]["inputs"] = []
    with pytest.raises(ValueError, match="需要恰好一个圆形或矩形输入"):
        replay(doc, CylinderKernel())
    doc = torus_ir(20, 5)
    doc["nodes"][0]["params"]["center"] = [20]
    with pytest.raises(ValueError, match="center 不合法"):
        replay(doc, CylinderKernel())
