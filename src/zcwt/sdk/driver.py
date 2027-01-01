# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""驱动接口与注册表。

驱动以独立进程或独立 SDK 接入，核心代码不外溢到第三方实现。
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

VALID_MODES = frozenset({"recipe", "hybrid", "snapshot"})


class DriverError(RuntimeError):
    """驱动提取、桥接或重放失败。"""


@runtime_checkable
class Driver(Protocol):
    """文件类型驱动。"""

    id: str
    mode: str  # recipe | hybrid | snapshot

    def extract(self, path: str) -> dict[str, Any]:
        """把原生文件提取为通用配方 IR。"""
        ...

    def diff(self, before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
        """对两份 IR 做操作级 diff。"""
        ...


class DriverRegistry:
    """进程内的驱动注册表。"""

    def __init__(self) -> None:
        self._drivers: dict[str, Driver] = {}

    def register(self, driver: Driver) -> None:
        if driver.mode not in VALID_MODES:
            raise ValueError(f"驱动 {driver.id} 的 mode 不合法：{driver.mode!r}")
        if driver.id in self._drivers:
            raise ValueError(f"驱动 id 重复：{driver.id}")
        self._drivers[driver.id] = driver

    def get(self, driver_id: str) -> Driver:
        return self._drivers[driver_id]

    def __contains__(self, driver_id: str) -> bool:
        return driver_id in self._drivers

    def ids(self) -> list[str]:
        return sorted(self._drivers)
