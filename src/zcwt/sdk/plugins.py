# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""插件发现与加载：通过 Python entry points 扩展内核、驱动、facet 与类型。

entry point 组（名称即插件 id，除 zcwt.types 外）：

    zcwt.kernels   对象为 Kernel 实例，或返回 Kernel 的无参工厂；可选属性 source 标记来源软件
    zcwt.drivers   对象为 Driver 实例，或返回 Driver 的无参工厂
    zcwt.facets    对象为 facet 实例，或返回 facet 的无参工厂（id 以对象自身 id 为准）
    zcwt.types     对象为 TypeDescriptor，或 TypeDescriptor 的可迭代对象（按给出的顺序注册）

约定：可调用对象一律视为无参工厂（类、函数都算）；实例直接使用。
加载失败不静默：抛 PluginError。设置环境变量 ZCWT_PLUGINS=0 可临时禁用插件加载（排障 / 测试隔离）。
"""

from __future__ import annotations

import os
from importlib.metadata import entry_points
from typing import Any

PLUGIN_GROUPS = ("zcwt.kernels", "zcwt.drivers", "zcwt.facets", "zcwt.types")
PLUGINS_ENV = "ZCWT_PLUGINS"
_FALSE = {"0", "false", "no", "off"}


class PluginError(RuntimeError):
    """插件加载失败。"""


def plugins_enabled() -> bool:
    return os.environ.get(PLUGINS_ENV, "1").strip().lower() not in _FALSE


def materialize(obj: Any) -> Any:
    """插件对象可以是实例，也可以是返回实例的无参工厂。"""
    return obj() if callable(obj) else obj


def load_entry_points(group: str) -> list[tuple[str, Any]]:
    """加载某个 entry point 组，返回 [(名称, 原始对象)]；插件加载失败抛 PluginError。"""
    if not plugins_enabled():
        return []
    eps = entry_points()
    if hasattr(eps, "select"):
        selected = list(eps.select(group=group))
    else:  # pragma: no cover - 兼容没有 select 的旧接口
        selected = list(eps.get(group, []))  # type: ignore[union-attr]
    out: list[tuple[str, Any]] = []
    for ep in selected:
        try:
            obj = ep.load()
        except Exception as exc:
            raise PluginError(f"加载插件 {group}:{ep.name} 失败：{exc}") from exc
        out.append((ep.name, obj))
    return out
