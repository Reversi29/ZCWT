# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""驱动 SDK：第三方连接器与驱动插件依赖这一层，不依赖平台核心。"""

from zcwt.sdk.driver import Driver, DriverError, DriverRegistry
from zcwt.sdk.facet import AutoMergeResult, Facet, FacetMerge, MergeableFacet, facet_identity, is_mergeable
from zcwt.sdk.kernel import Kernel
from zcwt.sdk.plugins import PLUGIN_GROUPS, PluginError, load_entry_points, materialize, plugins_enabled

__all__ = [
    "AutoMergeResult",
    "Driver",
    "DriverError",
    "DriverRegistry",
    "Facet",
    "FacetMerge",
    "Kernel",
    "MergeableFacet",
    "PLUGIN_GROUPS",
    "PluginError",
    "facet_identity",
    "is_mergeable",
    "load_entry_points",
    "materialize",
    "plugins_enabled",
]
