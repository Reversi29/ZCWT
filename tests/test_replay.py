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
    chamfered_box_ir,
    chamfered_cylinder_ir,
    cylinder_ir,
    filleted_box_ir,
    filleted_cylinder_ir,
    intersect_ir,
    plate_ir,
    shaft_ir,
    sphere_ir,
    stepped_box_ir,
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


def test_replay_boolean_union_stacked_solids():
    # 阶梯轴：同轴圆柱 r1×h1 在下、r2×h2 在上（bool.union）；体积 / 表面积 / 包围盒与解析公式一致
    solid = json.loads(replay(shaft_ir(10, 20, 5, 10), CylinderKernel()).snapshot)
    assert solid["shape"] == "stepped_cylinder"
    assert solid["steps"] == [{"radius": 10.0, "height": 20.0}, {"radius": 5.0, "height": 10.0}]
    assert solid["volume"] == round(math.pi * (100 * 20 + 25 * 10), 6)
    # 表面积 = 两段圆柱表面积之和 − 2 × 接触圆面积（下段顶面被上段盖住一圈，上段底面整体被盖住）
    area = 2 * math.pi * 10 * (10 + 20) + 2 * math.pi * 5 * (5 + 10) - 2 * math.pi * 5 * 5
    assert solid["surface_area"] == round(area, 6)
    assert solid["bbox"] == [20.0, 20.0, 30.0]
    # 上段更粗也可以（b 始终叠在 a 上面）：体积 / 表面积只取决于两段尺寸，与上下顺序无关
    wider = json.loads(replay(shaft_ir(5, 10, 10, 20), CylinderKernel()).snapshot)
    assert wider["volume"] == solid["volume"] and wider["surface_area"] == solid["surface_area"]
    # 阶梯块：同轴长方体叠放
    block = json.loads(replay(stepped_box_ir(30, 20, 10, 16, 12, 8), CylinderKernel()).snapshot)
    assert block["shape"] == "stepped_box"
    assert block["steps"] == [
        {"width": 30.0, "height": 20.0, "depth": 10.0},
        {"width": 16.0, "height": 12.0, "depth": 8.0},
    ]
    assert block["volume"] == round(30 * 20 * 10 + 16 * 12 * 8, 6)
    area = 2 * (30 * 20 + 30 * 10 + 20 * 10) + 2 * (16 * 12 + 16 * 8 + 12 * 8) - 2 * 16 * 12
    assert block["surface_area"] == round(area, 6)
    assert block["bbox"] == [30.0, 20.0, 18.0]
    # 两段等粗时退化为普通圆柱 / 长方体（肩面面积为 0）
    same = json.loads(replay(stepped_box_ir(10, 8, 5, 10, 8, 5), CylinderKernel()).snapshot)
    assert same["volume"] == 10 * 8 * 10 and same["surface_area"] == round(2 * (10 * 8 + 10 * 10 + 8 * 10), 6)


def test_replay_boolean_cut_through_hole():
    # 带通孔平板：长方体 − 同轴圆柱
    solid = json.loads(replay(plate_ir(30, 30, 5, 6), CylinderKernel()).snapshot)
    assert solid["shape"] == "box_with_hole"
    assert (solid["width"], solid["height"], solid["depth"], solid["hole_radius"]) == (30.0, 30.0, 5.0, 6.0)
    assert solid["volume"] == round(30 * 30 * 5 - math.pi * 6 * 6 * 5, 6)
    # 表面积 = 长方体表面积 − 两个孔口圆 + 孔壁
    area = 2 * (30 * 30 + 30 * 5 + 30 * 5) - 2 * math.pi * 6 * 6 + 2 * math.pi * 6 * 5
    assert solid["surface_area"] == round(area, 6)
    assert solid["bbox"] == [30.0, 30.0, 5.0]

    # 圆柱 − 同轴圆柱 → 圆管：与「矩形 + 旋转」得到的圆管结果完全一致
    doc = plate_ir(30, 30, 5, 6)
    doc["nodes"][0] = {"id": "n1", "op": "sketch.circle", "inputs": [], "params": {"center": [0, 0], "radius": 10}}
    doc["nodes"][2] = {"id": "n3", "op": "sketch.circle", "inputs": [], "params": {"center": [0, 0], "radius": 4}}
    doc["nodes"][1]["params"]["depth"] = 20
    doc["nodes"][3]["params"]["depth"] = 20
    tube = json.loads(replay(doc, CylinderKernel()).snapshot)
    assert tube == json.loads(replay(tube_ir(10, 4, 20), CylinderKernel()).snapshot)
    # 工具圆柱比基体高也可以（只要打通整个基体）
    doc["nodes"][3]["params"]["depth"] = 30
    assert json.loads(replay(doc, CylinderKernel()).snapshot) == tube


def test_replay_boolean_parameters_and_errors():
    # 参数化：@R1 / @H2 / @HR 引用具名参数
    doc = shaft_ir(10, 20, 5, 10)
    doc["parameters"] = [{"name": "R1", "value": 12}, {"name": "H2", "value": 15}]
    doc["nodes"][0]["params"]["radius"] = "@R1"
    doc["nodes"][3]["params"]["depth"] = "@H2"
    solid = json.loads(replay(doc, CylinderKernel()).snapshot)
    assert solid["steps"] == [{"radius": 12.0, "height": 20.0}, {"radius": 5.0, "height": 15.0}]
    doc = plate_ir(30, 30, 5, 6)
    doc["parameters"] = [{"name": "HR", "value": 8}]
    doc["nodes"][2]["params"]["radius"] = "@HR"
    assert json.loads(replay(doc, CylinderKernel()).snapshot)["hole_radius"] == 8.0
    doc["nodes"][2]["params"]["radius"] = "@NOPE"
    with pytest.raises(ValueError, match="未定义参数"):
        replay(doc, CylinderKernel())

    # 只支持通孔：工具圆柱比基体薄（盲孔）报错
    doc = plate_ir(30, 30, 5, 6)
    doc["nodes"][3]["params"]["depth"] = 3
    with pytest.raises(ValueError, match="只支持通孔"):
        replay(doc, CylinderKernel())
    # 孔必须完全在基体内部：不小于长方体短边的一半
    with pytest.raises(ValueError, match="必须小于长方体短边的一半"):
        replay(plate_ir(30, 30, 5, 15), CylinderKernel())
    # 并运算不支持的类型组合（圆柱 + 长方体）
    mixed = shaft_ir(10, 20, 5, 10)
    mixed["nodes"][2]["op"] = "sketch.rectangle"
    mixed["nodes"][2]["params"] = {"center": [0, 0], "width": 10, "height": 10}
    with pytest.raises(ValueError, match="暂不支持 cylinder 与 box 的并运算"):
        replay(mixed, CylinderKernel())
    # 差运算不支持的类型组合（长方体 − 长方体）
    mixed = plate_ir(30, 30, 5, 6)
    mixed["nodes"][2]["op"] = "sketch.rectangle"
    mixed["nodes"][2]["params"] = {"center": [0, 0], "width": 6, "height": 6}
    with pytest.raises(ValueError, match="暂不支持 box 被 box 切削"):
        replay(mixed, CylinderKernel())
    # 输入数量不对 / 输入是草图 / 内核不支持的算子（feature.shell 被跳过，输出没有结果）
    doc = shaft_ir(10, 20, 5, 10)
    doc["nodes"][4]["inputs"] = ["n2"]
    with pytest.raises(ValueError, match="需要恰好两个已求值的输入"):
        replay(doc, CylinderKernel())
    doc = shaft_ir(10, 20, 5, 10)
    doc["nodes"][4]["inputs"] = ["n1", "n3"]
    with pytest.raises(ValueError, match="输入必须是实体"):
        replay(doc, CylinderKernel())
    doc = shaft_ir(10, 20, 5, 10)
    doc["nodes"][4]["op"] = "feature.shell"
    with pytest.raises(ValueError, match="没有可用结果"):
        replay(doc, CylinderKernel())


def test_replay_chamfer():
    kernel = CylinderKernel()
    assert kernel.supports("feature.chamfer") and kernel.supports("bool.intersect")
    # 倒角圆柱：上圆边倒角 c（顶面半径 r − c，其下是高 c 的圆台）
    solid = json.loads(replay(chamfered_cylinder_ir(10, 20, 2), kernel).snapshot)
    assert solid["shape"] == "chamfered_cylinder"
    assert (solid["radius"], solid["height"], solid["chamfer"]) == (10.0, 20.0, 2.0)
    frustum = math.pi * 2 / 3 * (10**2 + 10 * 8 + 8**2)
    assert solid["volume"] == round(math.pi * 10**2 * 20 - frustum, 6)
    # 表面积 = 直柱段侧面积 + 顶圆（r − c）+ 底圆 + 圆台侧面积 π(r + (r − c))·c√2
    area = 2 * math.pi * 10 * 18 + math.pi * 8**2 + math.pi * 10**2 + math.pi * 18 * 2 * math.sqrt(2)
    assert solid["surface_area"] == round(area, 6)
    assert solid["bbox"] == [20.0, 20.0, 20.0]
    # 倒角尺寸接近半径或高也可以（只要严格小于）
    wide = json.loads(replay(chamfered_cylinder_ir(12, 5, 4.5), kernel).snapshot)
    frustum = math.pi * 4.5 / 3 * (12**2 + 12 * 7.5 + 7.5**2)
    assert wide["volume"] == round(math.pi * 12**2 * 5 - frustum, 6)

    # 倒角长方体：四条竖边倒角，横截面是切去四个直角的正八边形
    solid = json.loads(replay(chamfered_box_ir(40, 24, 16, 3), kernel).snapshot)
    assert solid["shape"] == "chamfered_box"
    assert (solid["width"], solid["height"], solid["depth"], solid["chamfer"]) == (40.0, 24.0, 16.0, 3.0)
    assert solid["volume"] == round((40 * 24 - 2 * 3 * 3) * 16, 6)
    perimeter = 2 * (40 + 24) - 8 * 3 + 4 * math.sqrt(2) * 3
    assert solid["surface_area"] == round(2 * (40 * 24 - 2 * 9) + perimeter * 16, 6)
    assert solid["bbox"] == [40.0, 24.0, 16.0]
    # 宽小于高时短边是宽；倒角只影响横截面，与厚度无关
    other = json.loads(replay(chamfered_box_ir(16, 40, 12, 7), kernel).snapshot)
    assert other["volume"] == round((16 * 40 - 2 * 49) * 12, 6)

    # 参数化：size 写 @name
    doc = chamfered_cylinder_ir(10, 20, 2)
    doc["parameters"] = [{"name": "C", "value": 1.5}]
    doc["nodes"][2]["params"]["size"] = "@C"
    assert json.loads(replay(doc, kernel).snapshot)["chamfer"] == 1.5
    doc["nodes"][2]["params"]["size"] = "@NOPE"
    with pytest.raises(ValueError, match="未定义参数"):
        replay(doc, kernel)


def test_replay_chamfer_errors():
    kernel = CylinderKernel()
    # 倒角尺寸必须大于 0 且是数字
    for bad in (0, -1, None, "2"):
        doc = chamfered_cylinder_ir(10, 20, 2)
        doc["nodes"][2]["params"]["size"] = bad
        with pytest.raises(ValueError, match="size 不合法"):
            replay(doc, kernel)
    doc = chamfered_cylinder_ir(10, 20, 2)
    doc["nodes"][2]["params"] = {}
    with pytest.raises(ValueError, match="size 不合法"):
        replay(doc, kernel)
    # 圆柱：c 必须小于半径、小于高
    with pytest.raises(ValueError, match="必须小于圆柱半径"):
        replay(chamfered_cylinder_ir(10, 20, 10), kernel)
    with pytest.raises(ValueError, match="必须小于圆柱高"):
        replay(chamfered_cylinder_ir(20, 10, 12), kernel)
    # 长方体：c 必须小于短边的一半
    with pytest.raises(ValueError, match="必须小于长方体短边的一半"):
        replay(chamfered_box_ir(40, 24, 16, 12), kernel)
    # 只对圆柱 / 长方体基本体倒角：草图、已倒角的结果、输入数量不对都报错
    doc = cylinder_ir(10, 20)
    doc["nodes"].append({"id": "n3", "op": "feature.chamfer", "inputs": ["n1"], "params": {"size": 1}})
    doc["output"] = "n3"
    with pytest.raises(ValueError, match="需要一个圆柱或长方体输入"):
        replay(doc, kernel)
    doc = chamfered_box_ir(40, 24, 16, 3)
    doc["nodes"].append({"id": "n4", "op": "feature.chamfer", "inputs": ["n3"], "params": {"size": 2}})
    doc["output"] = "n4"
    with pytest.raises(ValueError, match="需要一个圆柱或长方体输入"):
        replay(doc, kernel)
    doc = chamfered_cylinder_ir(10, 20, 2)
    doc["nodes"][2]["inputs"] = []
    with pytest.raises(ValueError, match="需要一个圆柱或长方体输入"):
        replay(doc, kernel)


def test_replay_fillet():
    kernel = CylinderKernel()
    assert kernel.supports("feature.fillet")
    # 圆角圆柱：上圆边圆角 f（柱身到 z = h − f，其上 1/4 圆环面，顶面半径 r − f）
    solid = json.loads(replay(filleted_cylinder_ir(10, 20, 2), kernel).snapshot)
    assert solid["shape"] == "filleted_cylinder"
    assert (solid["radius"], solid["height"], solid["fillet"]) == (10.0, 20.0, 2.0)
    # 体积 = πr²h − 2π(r f²(1 − π/4) + f³(π/4 − 5/6))（被去除的截面 = 正方形 [r − f, r] × [h − f, h] 减去 1/4 圆盘）
    removed = 2 * math.pi * (10 * 2**2 * (1 - math.pi / 4) + 2**3 * (math.pi / 4 - 5 / 6))
    assert solid["volume"] == round(math.pi * 10**2 * 20 - removed, 6)
    # 表面积 = 直柱段侧面积 + 底圆 + 顶圆（r − f）+ 圆角面（1/4 圆环面）π² f(r − f) + 2π f²
    area = 2 * math.pi * 10 * 18 + math.pi * 10**2 + math.pi * 8**2 + math.pi**2 * 2 * 8 + 2 * math.pi * 2**2
    assert solid["surface_area"] == round(area, 6)
    assert solid["bbox"] == [20.0, 20.0, 20.0]
    # 圆角半径接近半径或高也可以（只要严格小于）
    wide = json.loads(replay(filleted_cylinder_ir(12, 5, 4.5), kernel).snapshot)
    removed = 2 * math.pi * (12 * 4.5**2 * (1 - math.pi / 4) + 4.5**3 * (math.pi / 4 - 5 / 6))
    assert wide["volume"] == round(math.pi * 12**2 * 5 - removed, 6)
    assert wide["bbox"] == [24.0, 24.0, 5.0]
    # 圆角越大，去掉的材料越多：原圆柱 > f = 1 > f = 2
    plain = json.loads(replay(cylinder_ir(10, 20), kernel).snapshot)
    small = json.loads(replay(filleted_cylinder_ir(10, 20, 1), kernel).snapshot)
    assert plain["volume"] > small["volume"] > solid["volume"]

    # 圆角长方体：四条竖边圆角，横截面是圆角矩形（面积 wh − (4 − π)f²，周长 2(w + h) − 8f + 2πf）
    solid = json.loads(replay(filleted_box_ir(40, 24, 16, 3), kernel).snapshot)
    assert solid["shape"] == "filleted_box"
    assert (solid["width"], solid["height"], solid["depth"], solid["fillet"]) == (40.0, 24.0, 16.0, 3.0)
    section = 40 * 24 - (4 - math.pi) * 3**2
    perimeter = 2 * (40 + 24) - 8 * 3 + 2 * math.pi * 3
    assert solid["volume"] == round(section * 16, 6)
    assert solid["surface_area"] == round(2 * section + perimeter * 16, 6)
    assert solid["bbox"] == [40.0, 24.0, 16.0]
    # 宽小于高时短边是宽；圆角只影响横截面，与厚度无关
    other = json.loads(replay(filleted_box_ir(16, 40, 12, 7), kernel).snapshot)
    assert other["volume"] == round((16 * 40 - (4 - math.pi) * 49) * 12, 6)

    # 参数化：radius 写 @name
    doc = filleted_cylinder_ir(10, 20, 2)
    doc["parameters"] = [{"name": "F", "value": 1.5}]
    doc["nodes"][2]["params"]["radius"] = "@F"
    assert json.loads(replay(doc, kernel).snapshot)["fillet"] == 1.5
    doc["nodes"][2]["params"]["radius"] = "@NOPE"
    with pytest.raises(ValueError, match="未定义参数"):
        replay(doc, kernel)


def test_replay_fillet_errors():
    kernel = CylinderKernel()
    # 圆角半径必须大于 0 且是数字
    for bad in (0, -1, None, "2"):
        doc = filleted_cylinder_ir(10, 20, 2)
        doc["nodes"][2]["params"]["radius"] = bad
        with pytest.raises(ValueError, match="radius 不合法"):
            replay(doc, kernel)
    doc = filleted_cylinder_ir(10, 20, 2)
    doc["nodes"][2]["params"] = {}
    with pytest.raises(ValueError, match="radius 不合法"):
        replay(doc, kernel)
    # 圆柱：f 必须小于半径、小于高
    with pytest.raises(ValueError, match="必须小于圆柱半径"):
        replay(filleted_cylinder_ir(10, 20, 10), kernel)
    with pytest.raises(ValueError, match="必须小于圆柱高"):
        replay(filleted_cylinder_ir(20, 10, 12), kernel)
    # 长方体：f 必须小于短边的一半
    with pytest.raises(ValueError, match="必须小于长方体短边的一半"):
        replay(filleted_box_ir(40, 24, 16, 12), kernel)
    # 只对圆柱 / 长方体基本体圆角：草图、已圆角的结果、已倒角的结果、输入数量不对都报错
    doc = cylinder_ir(10, 20)
    doc["nodes"].append({"id": "n3", "op": "feature.fillet", "inputs": ["n1"], "params": {"radius": 1}})
    doc["output"] = "n3"
    with pytest.raises(ValueError, match="需要一个圆柱或长方体输入"):
        replay(doc, kernel)
    doc = filleted_box_ir(40, 24, 16, 3)
    doc["nodes"].append({"id": "n4", "op": "feature.fillet", "inputs": ["n3"], "params": {"radius": 1}})
    doc["output"] = "n4"
    with pytest.raises(ValueError, match="需要一个圆柱或长方体输入"):
        replay(doc, kernel)
    doc = chamfered_cylinder_ir(10, 20, 2)
    doc["nodes"].append({"id": "n4", "op": "feature.fillet", "inputs": ["n3"], "params": {"radius": 1}})
    doc["output"] = "n4"
    with pytest.raises(ValueError, match="需要一个圆柱或长方体输入"):
        replay(doc, kernel)
    doc = filleted_cylinder_ir(10, 20, 2)
    doc["nodes"][2]["inputs"] = []
    with pytest.raises(ValueError, match="需要一个圆柱或长方体输入"):
        replay(doc, kernel)
    # 圆角圆柱也不能再参与布尔（演示内核只对两种基本体求并 / 差 / 交）
    doc = filleted_cylinder_ir(10, 20, 2)
    doc["nodes"].append({"id": "n4", "op": "bool.union", "inputs": ["n3", "n2"], "params": {}})
    doc["output"] = "n4"
    with pytest.raises(ValueError, match="暂不支持 filleted_cylinder 与 cylinder 的并运算"):
        replay(doc, kernel)


def test_replay_boolean_intersect():
    kernel = CylinderKernel()
    # 圆柱 ∩ 圆柱 → 圆柱（半径、高各取小）：与直接重放较小尺寸的圆柱一致
    solid = json.loads(replay(intersect_ir(cylinder_ir(10, 20), cylinder_ir(6, 30)), kernel).snapshot)
    assert solid == json.loads(replay(cylinder_ir(6, 20), kernel).snapshot)
    # 长方体 ∩ 长方体 → 长方体（宽、高、厚各取小）
    solid = json.loads(replay(intersect_ir(box_ir(30, 16, 12), box_ir(20, 20, 30)), kernel).snapshot)
    assert solid == json.loads(replay(box_ir(20, 16, 12), kernel).snapshot)
    # 圆柱 ∩ 长方体 → 内切圆柱：半径 = min(圆柱半径, 宽 / 2, 高 / 2)，高 = min(圆柱高, 厚)；与顺序无关
    inscribed = json.loads(replay(cylinder_ir(8, 12), kernel).snapshot)
    assert json.loads(replay(intersect_ir(cylinder_ir(10, 20), box_ir(30, 16, 12)), kernel).snapshot) == inscribed
    assert json.loads(replay(intersect_ir(box_ir(30, 16, 12), cylinder_ir(10, 20)), kernel).snapshot) == inscribed
    # 圆柱比长方体宽 / 高时半径由长方体决定；圆柱较细时由圆柱决定
    assert json.loads(replay(intersect_ir(cylinder_ir(50, 20), box_ir(30, 16, 12)), kernel).snapshot) == inscribed
    assert json.loads(replay(intersect_ir(cylinder_ir(4, 30), box_ir(30, 16, 12)), kernel).snapshot) == json.loads(
        replay(cylinder_ir(4, 12), kernel).snapshot
    )

    # 参数化：@name 与左配方已有的 parameters 都保留
    left = cylinder_ir(10, 20)
    left["parameters"] = [{"name": "R", "value": 10}]
    left["nodes"][0]["params"]["radius"] = "@R"
    right = box_ir(30, 16, 12)
    right["parameters"] = [{"name": "D", "value": 12}]
    right["nodes"][1]["params"]["depth"] = "@D"
    doc = intersect_ir(left, right)
    assert doc["parameters"] == [{"name": "R", "value": 10}, {"name": "D", "value": 12}]
    assert json.loads(replay(doc, kernel).snapshot) == inscribed
    assert json.loads(replay(intersect_ir(left, box_ir(30, 16, 12)), kernel).snapshot) == inscribed
    clash = box_ir(2, 2, 2)
    clash["parameters"] = [{"name": "R", "value": 1}]
    with pytest.raises(ValueError, match="参数名重复"):
        intersect_ir(left, clash)

    # 只支持圆柱 / 长方体两种基本体：阶梯轴、圆管、倒角圆柱、圆角圆柱等报错
    for other in (
        shaft_ir(5, 10, 4, 10),
        tube_ir(10, 6, 20),
        stepped_box_ir(30, 20, 10, 16, 12, 8),
        chamfered_cylinder_ir(10, 20, 2),
        filleted_cylinder_ir(10, 20, 2),
    ):
        with pytest.raises(ValueError, match="的交运算"):
            replay(intersect_ir(cylinder_ir(10, 20), other), kernel)
    # 输入数量不对 / 输入是草图
    doc = intersect_ir(cylinder_ir(10, 20), cylinder_ir(6, 30))
    doc["nodes"][-1]["inputs"] = ["n2"]
    with pytest.raises(ValueError, match="需要恰好两个已求值的输入"):
        replay(doc, kernel)
    doc["nodes"][-1]["inputs"] = ["n1", "b-n2"]
    with pytest.raises(ValueError, match="输入必须是实体"):
        replay(doc, kernel)
    # 内核不支持的算子混在配方里：被跳过（记为 degraded），不影响输出节点
    doc = shaft_ir(10, 20, 5, 10)
    doc["nodes"].append({"id": "n6", "op": "feature.shell", "inputs": ["n5"], "params": {"thickness": 1}})
    result = replay(doc, CylinderKernel())
    assert result.ok and result.degraded == ("n6",)
    assert json.loads(result.snapshot)["shape"] == "stepped_cylinder"
    # 负的拉伸深度
    doc = shaft_ir(10, 20, 5, 10)
    doc["nodes"][3]["params"]["depth"] = -1
    with pytest.raises(ValueError, match="depth 不合法"):
        replay(doc, CylinderKernel())
