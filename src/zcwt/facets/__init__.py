# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""内置 facet：text / structure / citation / timeline / dataset。"""

from zcwt.facets.citation import CitationFacet
from zcwt.facets.dataset import DatasetFacet
from zcwt.facets.structure import StructureFacet
from zcwt.facets.text import TextFacet
from zcwt.facets.timeline import TimelineFacet


def builtin_facets() -> list[object]:
    return [TextFacet(), StructureFacet(), CitationFacet(), TimelineFacet(), DatasetFacet()]


__all__ = [
    "CitationFacet",
    "DatasetFacet",
    "StructureFacet",
    "TextFacet",
    "TimelineFacet",
    "builtin_facets",
]
