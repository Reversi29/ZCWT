# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""配方 IR 校验器（v0.1）。规范见 docs/ir-spec.md。"""

from zcwt.ir.validate import CORE_OPS, ValidationError, is_vendor_op, validate_document

__all__ = ["CORE_OPS", "ValidationError", "is_vendor_op", "validate_document"]
