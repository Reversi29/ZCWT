# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""重放内核接口。

内核负责把配方 IR 确定性地执行为结果字节串。
不认识的算子由重放引擎跳过并标记 degraded，内核不需要自己处理。
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Kernel(Protocol):
    """重放内核。"""

    name: str

    def supports(self, op: str) -> bool:
        """是否支持该算子。"""
        ...

    def execute(self, doc: dict[str, Any]) -> bytes:
        """执行配方，返回确定性、规范化的结果字节串。"""
        ...
