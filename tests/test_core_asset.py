# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""核心 Asset 对象测试。"""

from zcwt.core import Asset, AssetMeta


def test_mode_inference():
    assert Asset().mode == "snapshot"
    assert Asset(recipe={"irVersion": "0.1"}).mode == "recipe"
    assert Asset(recipe={"irVersion": "0.1"}, snapshot="sha256:abc").mode == "hybrid"


def test_meta_defaults():
    meta = AssetMeta()
    assert meta.type_id == "asset"
    assert meta.facets == ()
    assert meta.lineage == ()
