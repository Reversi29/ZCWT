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
    """重放内核。

    可选能力声明 rebind_refs = True：内核自己按 refs.hint 做拓扑重绑定，
    此时重放引擎不再把带 refs 的节点一律判为 unresolved；
    绑定失败应由内核在 execute 时抛出 DriverError。
    """

    name: str

    def supports(self, op: str) -> bool:
        """是否支持该算子。"""
        ...

    def execute(self, doc: dict[str, Any]) -> bytes:
        """执行配方，返回确定性、规范化的结果字节串。"""
        ...
