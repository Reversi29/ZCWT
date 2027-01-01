# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""语义 diff 测试。"""

import copy

from zcwt.drivers.cylinder import cylinder_ir
from zcwt.ir.diff import diff_documents


def test_identical_documents_have_no_changes():
    doc = cylinder_ir(10, 20)
    result = diff_documents(doc, copy.deepcopy(doc))
    assert result["changes"] == []
    assert result["summary"]["total"] == 0
    assert result["from"] == result["to"]


def test_radius_change_is_single_param_change():
    result = diff_documents(cylinder_ir(10, 20), cylinder_ir(12, 20))
    assert len(result["changes"]) == 1
    change = result["changes"][0]
    assert change == {"kind": "param.changed", "node": "n1", "param": "radius", "before": 10, "after": 12}
    assert result["summary"] == {"added": 0, "removed": 0, "changed": 1, "total": 1}


def test_node_added_and_removed():
    before = cylinder_ir(10, 20)
    after = copy.deepcopy(before)
    after["nodes"].append({"id": "n3", "op": "feature.fillet", "inputs": ["n2"], "params": {"radius": 1}})
    after["output"] = "n3"
    result = diff_documents(before, after)
    kinds = {c["kind"] for c in result["changes"]}
    assert "node.added" in kinds
    assert "doc.changed" in kinds
    assert result["summary"]["added"] == 1

    removed = diff_documents(after, before)
    assert any(c["kind"] == "node.removed" and c["node"] == "n3" for c in removed["changes"])
    assert removed["summary"]["removed"] == 1


def test_inputs_changed():
    before = cylinder_ir(10, 20)
    after = copy.deepcopy(before)
    after["nodes"][1]["inputs"] = []
    result = diff_documents(before, after)
    assert {"kind": "inputs.changed", "node": "n2", "before": ["n1"], "after": []} in result["changes"]


def test_vendor_node_is_opaque():
    before = cylinder_ir(10, 20)
    before["nodes"].append({"id": "n3", "op": "vendor.acme.magic", "inputs": ["n2"], "params": {"a": 1}})
    after = copy.deepcopy(before)
    after["nodes"][2]["params"]["a"] = 2
    result = diff_documents(before, after)
    assert result["changes"] == [{"kind": "vendor.opaque.changed", "node": "n3"}]


def test_ref_changed():
    before = cylinder_ir(10, 20)
    before["nodes"][1]["refs"] = [{"kind": "edge", "hint": {"index": 0}}]
    after = copy.deepcopy(before)
    after["nodes"][1]["refs"] = [{"kind": "edge", "hint": {"index": 1}}]
    result = diff_documents(before, after)
    assert [c["kind"] for c in result["changes"]] == ["ref.changed"]
