# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""大文件流式读写与校验：chunk_stream / put_stream / put_file / verify_blob / get_to_file，
以及仓库层 verify、同步 pull 与 CLI export 对它们的接入。"""

import hashlib
import io
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from zcwt.core.cas import (
    MAX_CHUNK,
    MIN_CHUNK,
    CasStore,
    CorruptBlobError,
    chunk_bytes,
    chunk_stream,
)
from zcwt.core.repo import Repo
from zcwt.core.sync import CasRemote, pull_cas, push_cas

ROOT = Path(__file__).resolve().parents[1]


def _data(n: int, seed: int = 1) -> bytes:
    return random.Random(seed).randbytes(n)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _CountingStream(io.BytesIO):
    """记录累计读取字节数，用来确认分块是增量读取而不是整份读入。"""

    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:  # type: ignore[override]
        piece = super().read(size)
        self.bytes_read += len(piece)
        return piece


# ---- chunk_stream 与 chunk_bytes 等价 ----


@pytest.mark.parametrize(
    "size",
    [0, 1, 512, MIN_CHUNK - 1, MIN_CHUNK, MIN_CHUNK + 1, 4096, MAX_CHUNK - 1, MAX_CHUNK, MAX_CHUNK + 1, 70_000],
)
def test_chunk_stream_matches_chunk_bytes(size):
    data = _data(size)
    expected = chunk_bytes(data)
    for read_size in (65536, 4096, 7):
        assert list(chunk_stream(io.BytesIO(data), read_size=read_size)) == expected
    assert b"".join(expected) == data


def test_chunk_stream_matches_chunk_bytes_large():
    data = _data(300_000, seed=7)
    assert list(chunk_stream(io.BytesIO(data), read_size=8192)) == chunk_bytes(data)


def test_chunk_stream_matches_custom_min_max():
    data = _data(5000, seed=3)
    for min_size, max_size in ((16, 64), (1, 8), (64, 256), (256, 256)):
        expected = chunk_bytes(data, min_size=min_size, max_size=max_size)
        got = list(chunk_stream(io.BytesIO(data), min_size=min_size, max_size=max_size, read_size=13))
        assert got == expected
        assert b"".join(got) == data


def test_chunk_stream_reads_incrementally():
    data = _data(2 * 1024 * 1024, seed=11)
    stream = _CountingStream(data)
    gen = chunk_stream(stream, read_size=4096)
    first = next(gen)
    assert len(first) <= MAX_CHUNK
    # 只读了「一块 + 少量预读」，远小于整份 2 MiB
    assert stream.bytes_read <= 64 * 1024
    assert b"".join([first, *gen]) == data


def test_chunk_stream_empty_stream():
    assert list(chunk_stream(io.BytesIO(b""))) == []


# ---- put_stream / put_file ----


def test_put_stream_matches_put_bytes(workdir):
    data = _data(120_000, seed=5)
    a = CasStore(workdir / "a")
    b = CasStore(workdir / "b")
    ref_bytes = a.put_bytes(data)
    ref_stream = b.put_stream(io.BytesIO(data))
    assert ref_stream == ref_bytes
    assert b.get_bytes(ref_stream.oid) == data
    assert b.manifest(ref_stream.oid) == a.manifest(ref_bytes.oid)


def test_put_stream_empty(workdir):
    cas = CasStore(workdir)
    ref = cas.put_stream(io.BytesIO(b""))
    assert ref.oid == _sha(b"") and ref.size == 0 and ref.chunk_count == 0
    assert cas.manifest(ref.oid) == {"oid": ref.oid, "size": 0, "chunks": []}
    assert cas.get_bytes(ref.oid) == b""
    assert cas.verify_blob(ref.oid) == ref.oid


def test_put_file_matches_put_bytes(workdir):
    data = _data(90_000, seed=9)
    src = workdir / "big.bin"
    src.write_bytes(data)
    cas = CasStore(workdir / "cas")
    ref = cas.put_file(src)
    assert ref == cas.put_bytes(data)
    assert cas.get_bytes(ref.oid) == data


def test_put_stream_dedupes_chunks(workdir):
    cas = CasStore(workdir)
    base = bytearray(_data(80_000, seed=13))
    cas.put_stream(io.BytesIO(bytes(base)))
    first = cas.stats()
    cas.put_stream(io.BytesIO(bytes(base)))  # 同一份内容重复写入不增加存储
    assert cas.stats() == first

    changed = bytearray(base)
    changed[40_000] ^= 0xFF
    cas.put_stream(io.BytesIO(bytes(changed)))
    stats = cas.stats()
    assert stats["blobs"] == 2
    assert stats["chunks_stored"] < stats["chunk_refs"]
    assert stats["dedup_ratio"] > 1.0


# ---- verify_blob ----


def test_verify_blob_ok_without_get_bytes(workdir, monkeypatch):
    cas = CasStore(workdir)
    ref = cas.put_bytes(_data(50_000, seed=2))

    def _boom(oid: str) -> bytes:  # 整体读取不应被调用
        raise AssertionError("verify_blob 不应整份读取内容")

    monkeypatch.setattr(cas, "get_bytes", _boom)
    assert cas.verify_blob(ref.oid) == ref.oid


def test_verify_blob_missing_blob(workdir):
    cas = CasStore(workdir)
    with pytest.raises(FileNotFoundError):
        cas.verify_blob("0" * 64)


def test_verify_blob_missing_chunk(workdir):
    cas = CasStore(workdir)
    ref = cas.put_bytes(_data(60_000, seed=4))
    h = cas.manifest(ref.oid)["chunks"][0]
    (workdir / "chunks" / h[:2] / h).unlink()
    with pytest.raises(CorruptBlobError, match="缺少块"):
        cas.verify_blob(ref.oid)


def test_verify_blob_corrupt_chunk(workdir):
    cas = CasStore(workdir)
    ref = cas.put_bytes(_data(60_000, seed=4))
    h = cas.manifest(ref.oid)["chunks"][0]
    path = workdir / "chunks" / h[:2] / h
    path.write_bytes(b"x" * path.stat().st_size)  # 长度不变、内容被篡改
    with pytest.raises(CorruptBlobError, match="校验失败"):
        cas.verify_blob(ref.oid)


def test_verify_blob_size_mismatch(workdir):
    cas = CasStore(workdir)
    ref = cas.put_bytes(_data(60_000, seed=4))
    path = workdir / "blobs" / ref.oid[:2] / f"{ref.oid}.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["size"] += 1
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(CorruptBlobError, match="大小"):
        cas.verify_blob(ref.oid)


def test_verify_blob_digest_mismatch(workdir):
    cas = CasStore(workdir)
    ref = cas.put_bytes(_data(60_000, seed=4))
    path = workdir / "blobs" / ref.oid[:2] / f"{ref.oid}.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert len(manifest["chunks"]) >= 2
    manifest["chunks"][0], manifest["chunks"][1] = manifest["chunks"][1], manifest["chunks"][0]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(CorruptBlobError):
        cas.verify_blob(ref.oid)


# ---- read_prefix ----


def test_read_prefix_full_and_partial(workdir):
    cas = CasStore(workdir)
    data = _data(100_000, seed=7)
    ref = cas.put_bytes(data)
    head, total = cas.read_prefix(ref.oid, len(data) + 10)
    assert head == data and total == len(data)
    head, total = cas.read_prefix(ref.oid, 100)
    assert head == data[:100] and total == len(data)
    head, total = cas.read_prefix(ref.oid, 0)
    assert head == b"" and total == len(data)


def test_read_prefix_verifies_whole_blob(workdir):
    cas = CasStore(workdir)
    ref = cas.put_bytes(_data(60_000, seed=4))
    path = workdir / "blobs" / ref.oid[:2] / f"{ref.oid}.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert len(manifest["chunks"]) >= 2
    manifest["chunks"][0], manifest["chunks"][1] = manifest["chunks"][1], manifest["chunks"][0]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    # 只要前 10 字节，也要发现整份摘要与 oid 不符
    with pytest.raises(CorruptBlobError):
        cas.read_prefix(ref.oid, 10)


def test_read_prefix_missing_blob_or_chunk(workdir):
    cas = CasStore(workdir)
    with pytest.raises(FileNotFoundError):
        cas.read_prefix("0" * 64, 10)
    ref = cas.put_bytes(_data(60_000, seed=4))
    h = cas.manifest(ref.oid)["chunks"][0]
    (workdir / "chunks" / h[:2] / h).unlink()
    with pytest.raises(CorruptBlobError, match="缺少块"):
        cas.read_prefix(ref.oid, 10)


# ---- get_to_file ----


def test_get_to_file_roundtrip(workdir):
    cas = CasStore(workdir / "cas")
    data = _data(100_000, seed=6)
    ref = cas.put_bytes(data)
    target = workdir / "out" / "sub" / "result.bin"
    assert cas.get_to_file(ref.oid, target) == len(data)
    assert target.read_bytes() == data
    assert [p.name for p in target.parent.iterdir()] == ["result.bin"]  # 没有残留临时文件


def test_get_to_file_overwrites_existing(workdir):
    cas = CasStore(workdir)
    ref = cas.put_bytes(b"new content")
    target = workdir / "result.bin"
    target.write_bytes(b"old")
    assert cas.get_to_file(ref.oid, target) == len(b"new content")
    assert target.read_bytes() == b"new content"


def test_get_to_file_failure_leaves_target_and_no_temp(workdir):
    cas = CasStore(workdir)
    ref = cas.put_bytes(_data(60_000, seed=8))
    h = cas.manifest(ref.oid)["chunks"][-1]
    (workdir / "chunks" / h[:2] / h).write_bytes(b"broken")
    target = workdir / "result.bin"
    target.write_bytes(b"keep me")
    with pytest.raises(CorruptBlobError):
        cas.get_to_file(ref.oid, target)
    assert target.read_bytes() == b"keep me"  # 校验失败不覆盖目标
    leftovers = [p.name for p in workdir.iterdir() if p.name.startswith(".")]
    assert leftovers == []  # 临时文件已清理


def test_get_to_file_missing_blob(workdir):
    cas = CasStore(workdir)
    target = workdir / "nope.bin"
    with pytest.raises(FileNotFoundError):
        cas.get_to_file("0" * 64, target)
    assert not target.exists()


# ---- 仓库层：verify 流式校验 ----


def test_repo_verify_content_uses_streaming(workdir, monkeypatch):
    repo = Repo.init(workdir / "repo", actor="alice")
    info = repo.commit_content("doc", _data(70_000, seed=21), "binary", "v1")

    def _boom(oid: str) -> bytes:
        raise AssertionError("verify 不应把整份内容拼进内存")

    monkeypatch.setattr(repo.cas, "get_bytes", _boom)
    result = repo.verify("doc", "HEAD")
    assert result.ok is True
    assert result.rebuild_hash == info.content_hash == result.stored_hash

    # 块被篡改后校验失败
    oid = info.content_hash.removeprefix("sha256:")
    h = repo.cas.manifest(oid)["chunks"][0]
    (repo.root / ".zcwt" / "cas" / "chunks" / h[:2] / h).write_bytes(b"tampered")
    bad = repo.verify("doc", "HEAD")
    assert bad.ok is False and bad.kind == "content" and bad.stored_hash == info.content_hash


def test_repo_export_snapshot(workdir):
    repo = Repo.init(workdir / "repo", actor="alice")
    data = _data(40_000, seed=22)
    repo.commit_content("doc", data, "binary", "v1")
    out = workdir / "exported.bin"
    assert repo.export_snapshot("doc", out) == len(data)
    assert out.read_bytes() == data


# ---- 同步 pull 用流式校验 ----


def test_pull_cas_verifies_without_joining(workdir, monkeypatch):
    alice = Repo.init(workdir / "alice", actor="alice")
    alice.commit_content("doc", _data(70_000, seed=23), "binary", "v1")
    remote = workdir / "remote-cas"
    push_cas(alice, remote, rev="HEAD")

    bob = Repo.init(workdir / "bob", actor="bob")
    # 让 bob 的 HEAD 指向与 alice 相同的提交（只搬 refs 与工作区，不搬 CAS）
    subprocess.run(["git", "-C", str(bob.root), "fetch", "-q", str(alice.root), "HEAD"], check=True)
    subprocess.run(["git", "-C", str(bob.root), "reset", "--hard", "-q", "FETCH_HEAD"], check=True)

    def _boom(oid: str) -> bytes:
        raise AssertionError("pull 不应把整份内容拼进内存做整体校验")

    monkeypatch.setattr(bob.cas, "get_bytes", _boom)
    stats = pull_cas(bob, CasRemote(remote), ["HEAD"])
    assert stats.blobs_sent == 1
    assert bob.verify("doc", "HEAD").ok is True


# ---- CLI export ----


def _run(*args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    env.pop("ZCWT_USER", None)
    env.pop("ZCWT_COORD_REMOTE", None)
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
    )


def test_cli_export(workdir):
    repo_dir = workdir / "repo"
    repo = Repo.init(repo_dir, actor="alice")
    data = _data(30_000, seed=24)
    repo.commit_content("doc", data, "binary", "v1")
    out = workdir / "out.bin"
    res = _run("-C", str(repo_dir), "export", "--asset", "doc", str(out))
    assert res.returncode == 0, res.stderr
    assert f"{len(data)} 字节" in res.stdout
    assert out.read_bytes() == data
