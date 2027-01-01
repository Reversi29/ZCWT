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
import os
import threading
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


def _atomic_write(path: Path, data: bytes) -> None:
    """先写同目录临时文件再原子替换，避免并发读看到写了一半的内容。"""
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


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

    # ---- 块与清单级读写（供远程同步使用） ----

    def has_chunk(self, h: str) -> bool:
        return self._chunk_path(h).is_file()

    def put_chunk(self, h: str, data: bytes) -> bool:
        """写入一个块（校验 sha256 与 h 一致）；块已存在返回 False。"""
        digest = hashlib.sha256(data).hexdigest()
        if digest != h:
            raise CorruptBlobError(f"块校验失败：期望 {h}，实际 {digest}")
        path = self._chunk_path(h)
        if path.is_file():
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, data)
        return True

    def get_chunk(self, h: str) -> bytes:
        path = self._chunk_path(h)
        if not path.is_file():
            raise FileNotFoundError(f"块不存在：{h}")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != h:
            raise CorruptBlobError(f"块 {h} 校验失败")
        return data

    def manifest(self, oid: str) -> dict | None:
        """读取 blob 清单；不存在返回 None。"""
        manifest_path = self._blob_path(oid)
        if not manifest_path.is_file():
            return None
        return json.loads(manifest_path.read_text(encoding="utf-8"))

    def write_manifest(self, oid: str, size: int, chunks: list[str]) -> None:
        """写入 blob 清单（不检查块是否齐全）。"""
        manifest_path = self._blob_path(oid)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest = {"oid": oid, "size": size, "chunks": list(chunks)}
        _atomic_write(manifest_path, json.dumps(manifest).encode("utf-8"))

    def check_manifest(self, oid: str, size: int, chunks: list[str]) -> str | None:
        """校验一份清单是否自洽：块齐全且完好、拼接后长度与 sha256 与 oid 一致。

        通过返回 None，否则返回错误说明（不落盘）。HTTP 远端写入清单前用它做完整性把关。
        """
        missing = [h for h in chunks if not self.has_chunk(h)]
        if missing:
            more = f" 等 {len(missing)} 块" if len(missing) > 5 else ""
            return f"缺少块：{', '.join(missing[:5])}{more}"
        digest = hashlib.sha256()
        total = 0
        for h in chunks:
            try:
                data = self.get_chunk(h)
            except CorruptBlobError as exc:
                return f"块 {h} 损坏：{exc}"
            digest.update(data)
            total += len(data)
        if total != size:
            return f"大小不一致：清单 {size}，块拼接 {total}"
        actual = digest.hexdigest()
        if actual != oid:
            return f"oid 不一致：清单 {oid}，块拼接 {actual}"
        return None

    def all_oids(self) -> list[str]:
        blob_dir = self.root / "blobs"
        if not blob_dir.exists():
            return []
        return sorted(p.stem for p in blob_dir.rglob("*.json") if p.is_file())

    def all_chunks(self) -> list[str]:
        chunk_dir = self.root / "chunks"
        if not chunk_dir.exists():
            return []
        return sorted(p.name for p in chunk_dir.rglob("*") if p.is_file())

    def remove_blob(self, oid: str) -> bool:
        path = self._blob_path(oid)
        if not path.is_file():
            return False
        path.unlink()
        return True

    def chunk_size(self, h: str) -> int:
        """块文件大小；块不存在返回 0。"""
        path = self._chunk_path(h)
        return path.stat().st_size if path.is_file() else 0

    def remove_chunk(self, h: str) -> bool:
        path = self._chunk_path(h)
        if not path.is_file():
            return False
        path.unlink()
        return True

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
