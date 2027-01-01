# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""CAS 内容寻址存储测试。"""

import hashlib

import pytest

from zcwt.core.cas import CorruptBlobError, CasStore, chunk_bytes


def _data(n: int) -> bytes:
    return bytes((i * 37 + 11) % 256 for i in range(n))


def test_put_get_roundtrip(workdir):
    cas = CasStore(workdir)
    data = _data(70_000)
    ref = cas.put_bytes(data)
    assert ref.oid == hashlib.sha256(data).hexdigest()
    assert ref.size == len(data)
    assert ref.chunk_count > 1
    assert cas.has(ref.oid)
    assert cas.get_bytes(ref.oid) == data


def test_put_same_twice_no_extra_storage(workdir):
    cas = CasStore(workdir)
    data = _data(50_000)
    cas.put_bytes(data)
    first = cas.stats()
    cas.put_bytes(data)
    assert cas.stats() == first


def test_chunking_is_deterministic():
    data = _data(70_000)
    assert chunk_bytes(data) == chunk_bytes(data)
    assert b"".join(chunk_bytes(data)) == data


def test_small_change_shares_chunks(workdir):
    cas = CasStore(workdir)
    base = bytearray(_data(80_000))
    cas.put_bytes(bytes(base))
    changed = bytearray(base)
    changed[40_000] ^= 0xFF
    cas.put_bytes(bytes(changed))
    stats = cas.stats()
    assert stats["blobs"] == 2
    assert stats["chunks_stored"] < stats["chunk_refs"]
    assert stats["dedup_ratio"] > 1.0


def test_corrupt_chunk_detected(workdir):
    cas = CasStore(workdir)
    ref = cas.put_bytes(b"hello world")
    chunk = next(p for p in (workdir / "chunks").rglob("*") if p.is_file())
    chunk.write_bytes(b"tampered")
    with pytest.raises(CorruptBlobError):
        cas.get_bytes(ref.oid)


def test_missing_blob_raises(workdir):
    cas = CasStore(workdir)
    with pytest.raises(FileNotFoundError):
        cas.get_bytes("0" * 64)
