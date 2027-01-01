# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""内容寻址存储（CAS）：内容定义分块 + 块级去重。

布局：
    <root>/chunks/<h[:2]>/<h>      块文件，h 为块的 sha256
    <root>/blobs/<o[:2]>/<o>.json  清单：{"oid", "size", "chunks": [h, ...]}
blob 的 oid 是整份内容的 sha256。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path

MIN_CHUNK = 1024
MAX_CHUNK = 16384
_AVG_BITS = 12  # 平均块大小 2^12 = 4096 字节


def _build_gear() -> tuple[int, ...]:
    return tuple(int.from_bytes(hashlib.sha256(bytes([i])).digest()[:4], "big") for i in range(256))


_GEAR = _build_gear()


class CorruptBlobError(RuntimeError):
    """读取时完整性校验失败。"""


@dataclass(frozen=True)
class BlobRef:
    oid: str
    size: int
    chunk_count: int


def chunk_bytes(data: bytes, min_size: int = MIN_CHUNK, max_size: int = MAX_CHUNK) -> list[bytes]:
    """用滚动哈希（gear）做内容定义分块，边界由内容决定，插入内容后能重新对齐。"""
    mask = (1 << _AVG_BITS) - 1
    chunks: list[bytes] = []
    start = 0
    n = len(data)
    while start < n:
        end = min(start + max_size, n)
        cut = end
        if end - start > min_size:
            h = 0
            i = start + min_size
            while i < end:
                h = ((h << 1) + _GEAR[data[i]]) & 0xFFFFFFFF
                i += 1
                if (h & mask) == 0:
                    cut = i
                    break
        chunks.append(data[start:cut])
        start = cut
    return chunks


class CasStore:
    """本地内容寻址存储。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    def _chunk_path(self, h: str) -> Path:
        return self.root / "chunks" / h[:2] / h

    def _blob_path(self, oid: str) -> Path:
        return self.root / "blobs" / oid[:2] / f"{oid}.json"

    def has(self, oid: str) -> bool:
        return self._blob_path(oid).is_file()

    def put_bytes(self, data: bytes) -> BlobRef:
        oid = hashlib.sha256(data).hexdigest()
        manifest_path = self._blob_path(oid)
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            return BlobRef(oid=oid, size=manifest["size"], chunk_count=len(manifest["chunks"]))

        hashes: list[str] = []
        for chunk in chunk_bytes(data):
            h = hashlib.sha256(chunk).hexdigest()
            hashes.append(h)
            path = self._chunk_path(h)
            if not path.is_file():
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(chunk)

        manifest = {"oid": oid, "size": len(data), "chunks": hashes}
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        return BlobRef(oid=oid, size=len(data), chunk_count=len(hashes))

    def get_bytes(self, oid: str) -> bytes:
        manifest_path = self._blob_path(oid)
        if not manifest_path.is_file():
            raise FileNotFoundError(f"blob 不存在：{oid}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        parts: list[bytes] = []
        for h in manifest["chunks"]:
            chunk_path = self._chunk_path(h)
            if not chunk_path.is_file():
                raise CorruptBlobError(f"缺少块 {h}（blob {oid}）")
            parts.append(chunk_path.read_bytes())
        data = b"".join(parts)
        if hashlib.sha256(data).hexdigest() != oid:
            raise CorruptBlobError(f"blob {oid} 校验失败")
        return data

    def stats(self) -> dict[str, object]:
        chunk_dir = self.root / "chunks"
        blob_dir = self.root / "blobs"
        chunk_files = [p for p in chunk_dir.rglob("*") if p.is_file()] if chunk_dir.exists() else []
        blob_files = list(blob_dir.rglob("*.json")) if blob_dir.exists() else []

        physical = sum(p.stat().st_size for p in chunk_files)
        logical = 0
        chunk_refs = 0
        for bf in blob_files:
            manifest = json.loads(bf.read_text(encoding="utf-8"))
            logical += manifest["size"]
            chunk_refs += len(manifest["chunks"])
        return {
            "blobs": len(blob_files),
            "logical_bytes": logical,
            "chunk_refs": chunk_refs,
            "chunks_stored": len(chunk_files),
            "physical_bytes": physical,
            "dedup_ratio": round(logical / physical, 3) if physical else 1.0,
        }
