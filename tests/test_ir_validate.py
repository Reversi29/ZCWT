# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""配方 IR 校验器测试。"""

import copy

from zcwt.ir import is_vendor_op, validate_document

CYLINDER = {
    "irVersion": "0.1",
    "asset": {"id": "cyl-001", "name": "圆柱", "units": "mm"},
    "nodes": [
        {"id": "n1", "op": "sketch.circle", "inputs": [], "params": {"center": [0, 0], "radius": 10}},
        {"id": "n2", "op": "feature.extrude", "inputs": ["n1"], "params": {"depth": 20, "direction": "+Z"}},
    ],
    "output": "n2",
}


def test_valid_cylinder_passes():
    assert validate_document(CYLINDER) == []


def test_not_a_dict_fails():
    assert validate_document([]) != []


def test_bad_version_fails():
    doc = copy.deepcopy(CYLINDER)
    doc["irVersion"] = "9.9"
    assert any("irVersion" in e for e in validate_document(doc))


def test_missing_asset_id_fails():
    doc = copy.deepcopy(CYLINDER)
    doc["asset"]["id"] = ""
    assert any("asset.id" in e for e in validate_document(doc))


def test_duplicate_node_id_fails():
    doc = copy.deepcopy(CYLINDER)
    doc["nodes"][1]["id"] = "n1"
    assert any("重复" in e for e in validate_document(doc))


def test_unknown_input_ref_fails():
    doc = copy.deepcopy(CYLINDER)
    doc["nodes"][1]["inputs"] = ["nope"]
    assert any("nope" in e for e in validate_document(doc))


def test_cycle_fails():
    doc = {
        "irVersion": "0.1",
        "asset": {"id": "a"},
        "nodes": [
            {"id": "a", "op": "transform", "inputs": ["b"]},
            {"id": "b", "op": "transform", "inputs": ["a"]},
        ],
        "output": "a",
    }
    assert any("循环" in e for e in validate_document(doc))


def test_output_unknown_node_fails():
    doc = copy.deepcopy(CYLINDER)
    doc["output"] = "zzz"
    assert any("zzz" in e for e in validate_document(doc))


def test_vendor_op_accepted():
    doc = copy.deepcopy(CYLINDER)
    doc["nodes"].append({"id": "n3", "op": "vendor.solidworks.importedBody", "inputs": ["n2"]})
    doc["output"] = "n3"
    assert validate_document(doc) == []


def test_bad_op_rejected():
    doc = copy.deepcopy(CYLINDER)
    doc["nodes"][0]["op"] = "Sketch Circle"
    assert any("op" in e for e in validate_document(doc))


def test_param_names_unique():
    doc = copy.deepcopy(CYLINDER)
    doc["parameters"] = [{"name": "R", "value": 10}, {"name": "R", "value": 12}]
    assert any("重复" in e for e in validate_document(doc))


def test_is_vendor_op():
    assert is_vendor_op("vendor.acme.thing")
    assert not is_vendor_op("sketch.circle")
