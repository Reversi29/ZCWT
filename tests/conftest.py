# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""公共 fixture。"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest


@pytest.fixture()
def workdir():
    """独立的临时目录。不使用 pytest 自带的 tmp_path，避免沙箱下 mkdir 冲突。"""
    path = Path(tempfile.mkdtemp(prefix="zcwt-test-"))
    yield path
    shutil.rmtree(path, ignore_errors=True)
