# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""内置 facet 的直接测试。"""

import json

from zcwt.facets import CitationFacet, DatasetFacet, StructureFacet, TextFacet, TimelineFacet


def test_text_facet():
    facet = TextFacet()
    assert facet.extract(b"hello") == "hello"
    assert facet.extract(b"\xff\xfe") is None
    assert facet.diff("a\nb", "a\nc") is not None
    assert facet.diff("same", "same") == []


def test_structure_facet():
    facet = StructureFacet()
    assert facet.extract(b"no headings here") is None
    model = facet.extract(b"# T\n\nbody\n\n## S\n\nmore")
    assert [s["title"] for s in model["sections"]] == ["T", "S"]
    changes = facet.diff(model, facet.extract(b"# T\n\nbody2\n\n## S\n\nmore"))
    assert changes == [{"kind": "section.changed", "section": "T", "before": "body", "after": "body2"}]


def test_citation_facet():
    facet = CitationFacet()
    assert facet.extract(b"no cites") is None
    model = facet.extract(b"see [@b] and [@a] and [@a]")
    assert model == {"citations": ["a", "b"]}
    changes = facet.diff({"citations": ["a"]}, {"citations": ["b"]})
    assert {"kind": "citation.added", "key": "b"} in changes
    assert {"kind": "citation.removed", "key": "a"} in changes


def test_timeline_facet():
    facet = TimelineFacet()
    assert facet.extract(b"not json") is None
    assert facet.extract(json.dumps({"tracks": "x"}).encode()) is None
    good = {"tracks": [{"name": "V1", "clips": [{"id": "c1", "start": 0, "duration": 5, "source": "a"}]}]}
    model = facet.extract(json.dumps(good).encode())
    assert model == good
    assert facet.diff(model, model) == []


def test_dataset_facet():
    facet = DatasetFacet()
    assert facet.extract(b"\xff\xfe") is None
    assert facet.extract(b"single\n") is None
    assert facet.extract(b"a,b\n1,2,3\n") is None
    model = facet.extract(b"id,name\n1,a\n2,b\n")
    assert model == {"schema": ["id", "name"], "rows": [["1", "a"], ["2", "b"]]}
    changes = facet.diff(model, {"schema": ["id", "name"], "rows": [["1", "a"]]})
    assert changes == [{"kind": "row.removed", "row": 2, "data": ["2", "b"]}]
