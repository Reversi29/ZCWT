# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""驱动注册表测试。"""

import pytest

from zcwt.sdk import Driver, DriverRegistry


class FakeDriver:
    def __init__(self, driver_id: str, mode: str = "recipe") -> None:
        self.id = driver_id
        self.mode = mode

    def extract(self, path: str) -> dict:
        return {"irVersion": "0.1", "asset": {"id": path}, "nodes": [], "output": ""}

    def diff(self, before: dict, after: dict) -> dict:
        return {"changes": []}


def test_register_and_get():
    registry = DriverRegistry()
    driver = FakeDriver("freecad")
    registry.register(driver)
    assert isinstance(driver, Driver)
    assert registry.get("freecad") is driver
    assert "freecad" in registry
    assert registry.ids() == ["freecad"]


def test_duplicate_id_rejected():
    registry = DriverRegistry()
    registry.register(FakeDriver("freecad"))
    with pytest.raises(ValueError):
        registry.register(FakeDriver("freecad"))


def test_invalid_mode_rejected():
    registry = DriverRegistry()
    with pytest.raises(ValueError):
        registry.register(FakeDriver("freecad", mode="magic"))
