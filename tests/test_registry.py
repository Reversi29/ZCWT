# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""类型注册表：继承、facet 组合、回退与校验。"""

import json

import pytest

from zcwt.core.registry import RegistryError, TypeDescriptor, TypeRegistry, default_registry

PAPER_A = """# 标题

正文第一行。

## 方法

步骤 A。

引用 [@smith2020] 和 [@li2021]。
"""

PAPER_B = """# 标题

正文第一行改了。

## 方法

步骤 B。

引用 [@smith2020] 和 [@wang2022]。
"""

TIMELINE_A = {
    "tracks": [
        {"name": "V1", "clips": [{"id": "c1", "start": 0, "duration": 5, "source": "a.mov"}]},
        {"name": "A1", "clips": [{"id": "a1", "start": 0, "duration": 5, "source": "a.wav"}]},
    ]
}
TIMELINE_B = {
    "tracks": [
        {"name": "V1", "clips": [{"id": "c1", "start": 0, "duration": 8, "source": "a.mov"}]},
        {"name": "A1", "clips": [{"id": "a1", "start": 0, "duration": 5, "source": "a.wav"}]},
    ]
}


@pytest.fixture()
def reg():
    return default_registry()


# ---- 内置类型 ----

def test_builtin_types_and_facets(reg):
    assert set(reg.facets()) == {"text", "structure", "citation", "timeline", "dataset"}
    for tid in ("asset", "text", "structured-doc", "paper", "binary", "image", "time-based", "audio", "video", "dataset"):
        assert tid in reg.types()


def test_paper_chain_and_inheritance(reg):
    assert reg.chain("paper") == ("paper", "structured-doc", "text", "asset")
    assert reg.effective_facets("paper") == ("text", "structure", "citation")
    assert reg.effective_mode("paper") == "recipe"
    assert reg.effective_merge("paper") == "auto"
    assert reg.effective_identity("paper") == ("domainId", "contentHash")


def test_time_based_family(reg):
    assert reg.effective_facets("video") == ("timeline",)
    assert reg.effective_mode("video") == "hybrid"
    assert reg.effective_merge("audio") == "auto"
    assert reg.effective_mode("image") == "snapshot"
    assert reg.effective_merge("image") == "manual"
    assert reg.effective_merge("binary") == "lock"
    assert reg.effective_facets("dataset") == ("dataset",)


# ---- 注册校验 ----

def test_unknown_parent_rejected(reg):
    with pytest.raises(RegistryError):
        reg.register_type(TypeDescriptor(id="orphan", parent="nope"))


def test_unknown_facet_rejected(reg):
    with pytest.raises(RegistryError):
        reg.register_type(TypeDescriptor(id="weird", parent="asset", facets=("nope",)))


def test_duplicate_type_rejected(reg):
    with pytest.raises(RegistryError):
        reg.register_type(TypeDescriptor(id="paper", parent="text"))


def test_bad_mode_and_merge_rejected(reg):
    with pytest.raises(RegistryError):
        reg.register_type(TypeDescriptor(id="x1", parent="asset", mode="magic"))
    with pytest.raises(RegistryError):
        reg.register_type(TypeDescriptor(id="x2", parent="asset", merge="yolo"))


def test_self_parent_rejected():
    reg = TypeRegistry()
    reg.register_type(TypeDescriptor(id="a", parent=None))
    reg.register_type(TypeDescriptor(id="b", parent="a"))
    # 父类型必须先存在：自指与不存在的父类型都会被拒
    with pytest.raises(RegistryError):
        reg.register_type(TypeDescriptor(id="self", parent="self"))
    with pytest.raises(RegistryError):
        reg.register_type(TypeDescriptor(id="c", parent="c-missing"))


def test_custom_type_with_override(reg):
    reg.register_type(TypeDescriptor(id="review-note", parent="text", merge="manual", identity=("lineage",)))
    assert reg.effective_facets("review-note") == ("text",)
    assert reg.effective_merge("review-note") == "manual"
    assert reg.effective_identity("review-note") == ("lineage", "contentHash")


# ---- 提取与差异 ----

def test_extract_paper_all_facets(reg):
    model = reg.extract("paper", PAPER_A.encode("utf-8"))
    assert model["type"] == "paper"
    assert set(model["facets"]) == {"text", "structure", "citation"}
    assert model["facets"]["citation"]["citations"] == ["li2021", "smith2020"]


def test_diff_paper_aggregates_facets(reg):
    a = reg.extract("paper", PAPER_A.encode("utf-8"))
    b = reg.extract("paper", PAPER_B.encode("utf-8"))
    result = reg.diff("paper", a, b)
    assert result["strategy"] == "facet"
    assert result["degraded_facets"] == []
    kinds = [c["kind"] for c in result["changes"]]
    assert "citation.added" in kinds
    assert "citation.removed" in kinds
    assert "section.changed" in kinds
    assert "text.line.added" in kinds


def test_structure_falls_back_to_text(reg):
    """没有标题行 → structure facet 不可用，退回 text 级 diff。"""
    a = reg.extract("paper", "只有正文\n没有标题\n[@a]".encode("utf-8"))
    b = reg.extract("paper", "只有正文改了\n没有标题\n[@a]".encode("utf-8"))
    assert "structure" not in a["facets"]
    assert "citation" in a["facets"]
    result = reg.diff("paper", a, b)
    assert result["strategy"] == "facet"
    assert result["degraded_facets"] == ["structure"]
    assert any(c["kind"] == "text.line.added" for c in result["changes"])


def test_no_facet_falls_back_to_content(reg):
    # 非文本、无 facet 适用的字节 → 提取为 None，走快照兜底
    assert reg.extract("binary", b"\x00\xff\x01") is None
    m1 = {"type": "image", "facets": {}}
    m2 = {"type": "image", "facets": {"pixel": [1]}}
    result = reg.diff("image", m1, m2)
    assert result["strategy"] == "content"
    assert result["changes"][0]["kind"] == "content.changed"
    same = reg.diff("image", m1, m1)
    assert same["strategy"] == "content"
    assert same["changes"] == []


def test_content_diff_no_change(reg):
    a = reg.extract("dataset", b"k,v\n1,2\n")
    b = reg.extract("dataset", b"k,v\n1,2\n")
    result = reg.diff("dataset", a, b)
    assert result["strategy"] == "facet"
    assert result["changes"] == []


def test_timeline_diff(reg):
    a = reg.extract("video", json.dumps(TIMELINE_A).encode("utf-8"))
    b = reg.extract("video", json.dumps(TIMELINE_B).encode("utf-8"))
    result = reg.diff("video", a, b)
    assert result["strategy"] == "facet"
    assert result["changes"] == [
        {"kind": "clip.changed", "clip": "c1", "field": "duration", "before": 5, "after": 8}
    ]


def test_dataset_diff(reg):
    a = reg.extract("dataset", b"id,name\n1,a\n2,b\n")
    b = reg.extract("dataset", b"id,name\n1,a\n2,b\n3,c\n")
    result = reg.diff("dataset", a, b)
    assert any(c["kind"] == "row.added" for c in result["changes"])


def test_identity_includes_facet_domain_id(reg):
    class FakeFacet:
        id = "fake"

        def extract(self, data):
            return {"doi": "10.1/xyz"}

        def diff(self, before, after):
            return []

        def identity(self, model):
            return {"doi": model["doi"]}

    reg.register_facet(FakeFacet())
    reg.register_type(TypeDescriptor(id="faked", parent="asset", facets=("fake",), identity=("domainId",)))
    model = reg.extract("faked", b"x")
    ident = reg.identity("faked", model, "sha256:abc")
    assert ident == {"contentHash": "sha256:abc", "doi": "10.1/xyz"}


def test_identity_without_model(reg):
    assert reg.identity("paper", None, "sha256:abc") == {"contentHash": "sha256:abc"}
