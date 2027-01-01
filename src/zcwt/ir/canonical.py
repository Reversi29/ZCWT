# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""规范 JSON 序列化与哈希：同样的对象永远得到同样的字节。"""

from __future__ import annotations

import hashlib
import json
from typing import Any


def canonical_json(obj: Any) -> bytes:
    """键排序、无多余空白的 UTF-8 JSON 字节串。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_hash(obj: Any) -> str:
    """对象的规范哈希（纯十六进制，不带算法前缀）。"""
    return sha256_hex(canonical_json(obj))
