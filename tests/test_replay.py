# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""重放引擎与演示内核测试。"""

import copy
import json

import pytest

from zcwt.core.replay import rebuild_hash, replay
from zcwt.drivers.cylinder import CylinderDriver, CylinderKernel, box_ir, cylinder_ir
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
