# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""驱动插件目录（Apache-2.0）。首个驱动：FreeCAD。

default_drivers() 汇总内置驱动（cylinder / freecad）与 entry point 组 zcwt.drivers 的插件。
"""

from zcwt.sdk.plugins import load_entry_points, materialize
from zcwt.drivers.cylinder import CylinderDriver
from zcwt.drivers.freecad import FreeCADDriver
from zcwt.sdk.driver import DriverError, DriverRegistry


def default_drivers() -> DriverRegistry:
    """内置驱动 + 插件驱动（entry point 组 zcwt.drivers）。"""
    registry = DriverRegistry()
    registry.register(CylinderDriver())
    registry.register(FreeCADDriver())
    for name, obj in load_entry_points("zcwt.drivers"):
        driver = materialize(obj)
        if not (callable(getattr(driver, "extract", None)) and callable(getattr(driver, "diff", None))):
            raise DriverError(f"插件驱动 zcwt.drivers:{name} 不符合 Driver 协议")
        registry.register(driver)
    return registry


__all__ = ["CylinderDriver", "FreeCADDriver", "default_drivers"]
