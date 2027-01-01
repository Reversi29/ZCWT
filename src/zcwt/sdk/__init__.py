# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""驱动 SDK：第三方连接器与驱动插件依赖这一层，不依赖平台核心。"""

from zcwt.sdk.driver import Driver, DriverRegistry

__all__ = ["Driver", "DriverRegistry"]
