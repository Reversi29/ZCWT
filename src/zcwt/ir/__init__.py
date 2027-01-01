# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""配方 IR 校验器（v0.1）。规范见 docs/ir-spec.md。"""

from zcwt.ir.merge import MergeResult, merge_documents
from zcwt.ir.validate import CORE_OPS, ValidationError, is_vendor_op, validate_document

__all__ = [
    "CORE_OPS",
    "MergeResult",
    "ValidationError",
    "is_vendor_op",
    "merge_documents",
    "validate_document",
]
