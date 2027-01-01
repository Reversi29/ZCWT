# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""HTTP CAS 端点测试：服务端协议、客户端 HttpCasRemote、经 HTTP 的 push / pull / fetch 与 CLI。"""

import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from zcwt.core.cas import chunk_bytes
from zcwt.core.cas_http import CasHttpServer, HttpCasRemote
from zcwt.core.repo import Repo
from zcwt.core.sync import CasRemote, SyncError, _as_remote, fetch, oids_at, pull, push
from zcwt.drivers.cylinder import CylinderKernel, cylinder_ir

ROOT = Path(__file__).resolve().parents[1]
KERNEL = CylinderKernel()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _big_text(version: int = 0, lines: int = 3000) -> bytes:
    return "\n".join(f"line {i:05d} value={i * 7919 % 100000} v{version}" for i in range(lines)).encode()


def _raw(server: CasHttpServer, method: str, path: str, body=None, headers: dict | None = None):
    """发一个原始 HTTP 请求（路径不做规范化），返回 (状态码, 响应体, 响应头)。"""
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read(), dict(resp.getheaders())
    finally:
        conn.close()


@pytest.fixture()
def server(workdir):
    srv = CasHttpServer(workdir / "remote", port=0).start()
    yield srv
    srv.stop()


@pytest.fixture()
def remote(server):
    return HttpCasRemote(server.url)


# ---- 客户端基础 ----


def test_client_rejects_bad_url():
    with pytest.raises(ValueError):
        HttpCasRemote("ftp://example.com/cas")
    with pytest.raises(ValueError):
        HttpCasRemote("127.0.0.1:8787")


def test_health_and_require_exists(server, remote):
    assert remote.exists is True
    remote.require_exists()
    assert HttpCasRemote(server.url + "/").exists is True  # 尾部斜杠兼容
    dead = HttpCasRemote("http://127.0.0.1:1", timeout=1.0)
    assert dead.exists is False
    with pytest.raises(SyncError) as excinfo:
        dead.require_exists()
    assert "无法连接 CAS 远端" in str(excinfo.value)


def test_chunk_put_get_and_dedupe(server, remote):
    chunk = chunk_bytes(_big_text())[0]
    h = _sha(chunk)
    assert remote.has_chunk(h) is False
    assert remote.put_chunk(h, chunk) is True  # 新建
    assert remote.put_chunk(h, chunk) is False  # 已存在
    assert remote.has_chunk(h) is True
    assert remote.get_chunk(h) == chunk
    assert server.store.has_chunk(h) is True


def test_chunk_mismatch_rejected(server, remote):
    h = "a" * 64
    with pytest.raises(SyncError) as excinfo:
        remote.put_chunk(h, b"not-the-hash-content")
    assert "chunk_mismatch" in str(excinfo.value) or "不一致" in str(excinfo.value)
    assert server.store.has_chunk(h) is False

    body = b"hello"
    status, payload, _ = _raw(server, "PUT", "/v1/chunks/" + _sha(b"other"), body=body)
    assert status == 400 and json.loads(payload)["error"] == "chunk_mismatch"


def test_get_missing_chunk_raises_file_not_found(remote):
    with pytest.raises(FileNotFoundError):
        remote.get_chunk("b" * 64)


# ---- 清单 ----


def _upload_blob(remote: HttpCasRemote, data: bytes) -> tuple[str, list[str]]:
    hashes = []
    for chunk in chunk_bytes(data):
        h = _sha(chunk)
        remote.put_chunk(h, chunk)
        hashes.append(h)
    return _sha(data), hashes


def test_manifest_roundtrip(server, remote):
    data = _big_text()
    oid, hashes = _upload_blob(remote, data)
    assert remote.has_blob(oid) is False
    remote.write_manifest(oid, len(data), hashes)
    assert remote.has_blob(oid) is True
    assert remote.manifest(oid) == {"oid": oid, "size": len(data), "chunks": hashes}
    assert server.store.get_bytes(oid) == data
    assert remote.manifest("c" * 64) is None


def test_manifest_requires_all_chunks(server, remote):
    data = _big_text()
    hashes = [_sha(c) for c in chunk_bytes(data)]
    oid = _sha(data)
    # 只上传第一块就写清单 → 422 缺少块
    first = chunk_bytes(data)[0]
    remote.put_chunk(hashes[0], first)
    with pytest.raises(SyncError) as excinfo:
        remote.write_manifest(oid, len(data), hashes)
    msg = str(excinfo.value)
    assert "422" in msg and "manifest_invalid" in msg and "缺少块" in msg
    assert remote.has_blob(oid) is False
    assert server.store.manifest(oid) is None


def test_manifest_rejects_inconsistent_oid(server, remote):
    data_a = _big_text(version=1)
    data_b = _big_text(version=2)
    _, hashes = _upload_blob(remote, data_a)
    with pytest.raises(SyncError) as excinfo:
        remote.write_manifest(_sha(data_b), len(data_a), hashes)  # 块属于 A，清单声称是 B
    msg = str(excinfo.value)
    assert "422" in msg and "oid 不一致" in msg
    assert remote.has_blob(_sha(data_b)) is False

    # 大小也对不上 → 同样拒绝
    with pytest.raises(SyncError) as excinfo:
        remote.write_manifest(_sha(data_a), len(data_a) + 1, hashes)
    assert "大小不一致" in str(excinfo.value)


def test_empty_blob_allowed(server, remote):
    oid = _sha(b"")
    remote.write_manifest(oid, 0, [])
    assert remote.manifest(oid) == {"oid": oid, "size": 0, "chunks": []}


def test_manifest_rejects_bad_payload(server):
    oid = "d" * 64
    cases = [
        (b"not json", "invalid_json"),
        (json.dumps([1, 2]).encode(), "invalid_manifest"),
        (json.dumps({"size": -1, "chunks": []}).encode(), "invalid_manifest"),
        (json.dumps({"size": "3", "chunks": ["a" * 64]}).encode(), "invalid_manifest"),
        (json.dumps({"size": 3, "chunks": "nope"}).encode(), "invalid_manifest"),
        (json.dumps({"size": 3, "chunks": []}).encode(), "invalid_manifest"),
        (json.dumps({"size": 3, "chunks": ["XYZ"]}).encode(), "invalid_manifest"),
        (json.dumps({"size": True, "chunks": []}).encode(), "invalid_manifest"),
    ]
    for body, code in cases:
        status, payload, _ = _raw(server, "PUT", f"/v1/blobs/{oid}", body=body, headers={"Content-Type": "application/json"})
        assert status == 400, (body, status)
        assert json.loads(payload)["error"] == code, body
    assert server.store.manifest(oid) is None


# ---- 路由、方法、鉴权、上限 ----


def test_invalid_paths_and_unknown_routes(server):
    status, payload, _ = _raw(server, "GET", "/v1/chunks/not-a-hash")
    assert status == 400 and json.loads(payload)["error"] == "invalid_hash"
    status, payload, _ = _raw(server, "GET", "/v1/chunks/../../etc/passwd")
    assert status == 400 and json.loads(payload)["error"] == "invalid_hash"
    status, payload, _ = _raw(server, "GET", "/v1/blobs/" + "A" * 64)  # 大写不合法
    assert status == 400 and json.loads(payload)["error"] == "invalid_hash"
    status, payload, _ = _raw(server, "GET", "/v1/nope")
    assert status == 404 and json.loads(payload)["error"] == "not_found"
    status, payload, _ = _raw(server, "GET", "/v1/blobs/" + "e" * 64)
    assert status == 404 and json.loads(payload)["error"] == "blob_not_found"
    status, payload, _ = _raw(server, "GET", "/v1/chunks/" + "e" * 64)
    assert status == 404 and json.loads(payload)["error"] == "chunk_not_found"


def test_method_not_allowed(server):
    h = "f" * 64
    status, payload, headers = _raw(server, "POST", f"/v1/chunks/{h}")
    assert status == 405 and json.loads(payload)["error"] == "method_not_allowed"
    assert "PUT" in headers.get("Allow", "")
    status, payload, headers = _raw(server, "DELETE", f"/v1/blobs/{h}")
    assert status == 405 and "GET" in headers.get("Allow", "")
    status, payload, _ = _raw(server, "POST", "/v1/health")
    assert status == 405


def test_oversized_chunk_rejected(workdir):
    srv = CasHttpServer(workdir / "small", port=0, max_chunk_bytes=64).start()
    try:
        data = b"x" * 100
        client = HttpCasRemote(srv.url)
        with pytest.raises(SyncError) as excinfo:
            client.put_chunk(_sha(data), data)
        msg = str(excinfo.value)
        assert "413" in msg and "too_large" in msg
        assert srv.store.has_chunk(_sha(data)) is False
        # 上限内的块正常写入
        ok = b"y" * 32
        assert client.put_chunk(_sha(ok), ok) is True
    finally:
        srv.stop()


def test_token_auth(workdir):
    srv = CasHttpServer(workdir / "auth", port=0, token="s3cret").start()
    try:
        anon = HttpCasRemote(srv.url)
        good = HttpCasRemote(srv.url, token="s3cret")
        wrong = HttpCasRemote(srv.url, token="nope")
        chunk = b"hello world"
        h = _sha(chunk)

        # 探活不需要 token；其余接口需要
        assert anon.exists is True
        status, _, _ = _raw(srv, "GET", "/v1/health")
        assert status == 200
        status, _, headers = _raw(srv, "HEAD", f"/v1/chunks/{h}")
        assert status == 401 and headers.get("WWW-Authenticate") == "Bearer"
        status, _, _ = _raw(srv, "GET", f"/v1/blobs/{'0' * 64}")
        assert status == 401

        with pytest.raises(SyncError) as excinfo:
            anon.has_chunk(h)
        assert "401" in str(excinfo.value)
        with pytest.raises(SyncError) as excinfo:
            wrong.put_chunk(h, chunk)
        assert "401" in str(excinfo.value)
        assert srv.store.has_chunk(h) is False

        assert good.put_chunk(h, chunk) is True
        assert good.has_chunk(h) is True
        assert good.get_chunk(h) == chunk
    finally:
        srv.stop()


def test_concurrent_puts_same_chunk(server):
    chunk = b"z" * 4096
    h = _sha(chunk)
    results: list[bool] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            created = HttpCasRemote(server.url).put_chunk(h, chunk)
            with lock:
                results.append(created)
        except Exception as exc:  # pragma: no cover - 失败时用于定位
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert errors == []
    assert len(results) == 8 and any(results)
    assert HttpCasRemote(server.url).get_chunk(h) == chunk


# ---- sync 远端归一 ----


def test_as_remote_http_url_and_env_token(monkeypatch, workdir):
    monkeypatch.setenv("ZCWT_CAS_TOKEN", "env-token")
    by_url = _as_remote("http://127.0.0.1:9/cas")
    assert isinstance(by_url, HttpCasRemote)
    assert by_url.url == "http://127.0.0.1:9/cas" and by_url.token == "env-token"
    assert isinstance(_as_remote("https://cas.example.org"), HttpCasRemote)
    by_dir = _as_remote(str(workdir / "dir"))
    assert isinstance(by_dir, CasRemote)
    existing = HttpCasRemote("http://127.0.0.1:9")
    assert _as_remote(existing) is existing


# ---- 经 HTTP 的 push / pull / fetch ----


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True).stdout


def _branch(repo: Repo) -> str:
    return _git(repo.root, "symbolic-ref", "--short", "HEAD").strip()


def _setup(workdir: Path):
    alice = Repo.init(workdir / "alice", actor="alice")
    branch = _branch(alice)
    origin = workdir / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", branch, str(origin)], check=True)
    _git(alice.root, "remote", "add", "origin", str(origin))
    return origin, alice, branch


def _clone(origin: Path, workdir: Path, name: str = "bob") -> Repo:
    target = workdir / name
    subprocess.run(["git", "clone", "-q", str(origin), str(target)], check=True)
    return Repo(target, actor=name)


def test_push_pull_roundtrip_over_http(workdir, server):
    origin, alice, _branch_name = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "init")
    alice.commit_content("doc", _big_text(), "text", "doc v1")

    pushed = push(alice, server.url)
    assert pushed.git_pushed
    assert pushed.stats.blobs == 2 and pushed.stats.blobs_sent == 2
    assert pushed.stats.chunks_sent == pushed.stats.chunks and pushed.stats.bytes_sent > 0
    for oid in oids_at(alice, "HEAD"):
        assert server.store.has(oid)

    bob = _clone(origin, workdir)
    assert not any(bob.cas.has(oid) for oid in oids_at(bob, "HEAD"))
    pulled = pull(bob, server.url)
    assert pulled.git_pulled
    assert pulled.stats.blobs_sent == 2 and pulled.stats.chunks_sent == pulled.stats.chunks
    assert bob.read_snapshot("cyl-001") == alice.read_snapshot("cyl-001")
    assert bob.read_snapshot("doc") == _big_text()
    assert bob.verify("doc", "HEAD").ok


def _edit_line(data: bytes, index: int, value: str) -> bytes:
    lines = data.decode("utf-8").splitlines()
    lines[index] = value
    return "\n".join(lines).encode("utf-8")


def test_push_skips_chunks_already_on_server(workdir, server):
    _origin, alice, _b = _setup(workdir)
    base = _big_text()
    alice.commit_content("doc", base, "text", "v0")
    first = push(alice, server.url, git=False)
    assert first.stats.chunks_sent == first.stats.chunks

    alice.commit_content("doc", _edit_line(base, 10, "line 00010 value=CHANGED"), "text", "v1")
    second = push(alice, server.url, git=False)
    assert second.stats.blobs == 1 and second.stats.blobs_sent == 1
    assert second.stats.chunks > 1
    assert second.stats.chunks_skipped >= 1
    assert 1 <= second.stats.chunks_sent < second.stats.chunks
    assert second.stats.bytes_sent > 0


def test_pull_missing_remote_blob_over_http(workdir, server):
    origin, alice, _b = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "init")
    alice.commit_content("doc", _big_text(), "text", "doc")
    push(alice, server.url)
    text_oid = _sha(_big_text())
    assert server.store.remove_blob(text_oid) is True

    bob = _clone(origin, workdir)
    with pytest.raises(SyncError) as excinfo:
        pull(bob, server.url)
    assert "远端缺少 blob" in str(excinfo.value)
    assert bob.cas.has(text_oid) is False


def test_pull_rejects_corrupt_chunk_from_server(workdir, server):
    origin, alice, _b = _setup(workdir)
    alice.commit_content("doc", _big_text(), "text", "doc")
    push(alice, server.url)
    oid = _sha(_big_text())
    manifest = server.store.manifest(oid)
    assert manifest is not None
    h = manifest["chunks"][0]
    (server.store.root / "chunks" / h[:2] / h).write_bytes(b"garbage")  # 服务端块被篡改

    bob = _clone(origin, workdir)
    with pytest.raises(SyncError) as excinfo:
        pull(bob, server.url)
    msg = str(excinfo.value)
    assert "读取块" in msg and "500" in msg and "corrupt_chunk" in msg
    assert bob.cas.has(oid) is False  # 不留半成品清单


def test_fetch_over_http(workdir, server):
    origin, alice, branch = _setup(workdir)
    alice.commit_content("doc", _big_text(version=0), "text", "v0")
    push(alice, server.url)
    bob = _clone(origin, workdir)
    pull(bob, server.url)
    head_before = _git(bob.root, "rev-parse", "HEAD").strip()

    alice.commit_content("doc", _big_text(version=1), "text", "v1")
    push(alice, server.url)
    fetched = fetch(bob, server.url, branch=branch)
    assert fetched.git_fetched
    assert fetched.stats.blobs_sent == 1
    assert _git(bob.root, "rev-parse", "HEAD").strip() == head_before  # 工作区未动
    new_oid = oids_at(bob, "FETCH_HEAD")[0]
    assert bob.cas.has(new_oid)


# ---- CLI ----


def _run(*args: str, env: dict[str, str] | None = None, cwd: Path = ROOT) -> subprocess.CompletedProcess:
    merged = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    merged.pop("ZCWT_CAS_REMOTE", None)
    merged.pop("ZCWT_CAS_TOKEN", None)
    merged.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=merged,
        cwd=cwd,
    )


def test_cli_push_pull_with_http_url(workdir, server):
    origin, alice, _b = _setup(workdir)
    alice.commit_asset("cyl-001", cylinder_ir(10, 20, asset_id="cyl-001"), KERNEL, "init")

    res = _run("-C", str(alice.root), "push", "--cas", server.url)
    assert res.returncode == 0, res.stderr
    assert "push " in res.stdout and "blobs=1 传输=1" in res.stdout

    bob = _clone(origin, workdir)
    res = _run("-C", str(bob.root), "pull", env={"ZCWT_CAS_REMOTE": server.url})
    assert res.returncode == 0, res.stderr
    assert "pull " in res.stdout and "传输=1" in res.stdout
    assert json.loads(bob.read_snapshot("cyl-001"))["radius"] == 10


def test_cli_cas_serve_subprocess(workdir):
    root = workdir / "served"
    proc = subprocess.Popen(
        [sys.executable, "-m", "zcwt.cli", "cas", "serve", "--root", str(root), "--port", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "ZCWT_CAS_TOKEN": ""},
        cwd=ROOT,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        match = re.search(r"http://127\.0\.0\.1:\d+", line)
        assert match, f"未从输出中解析到地址：{line!r}"
        url = match.group(0)
        assert "鉴权关闭" in line

        client = HttpCasRemote(url)
        deadline = time.time() + 5
        while not client.exists and time.time() < deadline:
            time.sleep(0.05)
        assert client.exists is True
        chunk = b"served over http"
        h = _sha(chunk)
        assert client.put_chunk(h, chunk) is True
        assert client.get_chunk(h) == chunk
        assert (root / "chunks" / h[:2] / h).read_bytes() == chunk
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
            proc.wait(timeout=5)
    assert HttpCasRemote(url, timeout=1.0).exists is False  # 已停止监听


def test_cli_cas_serve_token_env(workdir):
    """--token 未给时取 ZCWT_CAS_TOKEN；客户端用同一环境变量鉴权。"""
    root = workdir / "served-auth"
    proc = subprocess.Popen(
        [sys.executable, "-m", "zcwt.cli", "cas", "serve", "--root", str(root), "--port", "0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "ZCWT_CAS_TOKEN": "tok-123"},
        cwd=ROOT,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        match = re.search(r"http://127\.0\.0\.1:\d+", line)
        assert match, f"未从输出中解析到地址：{line!r}"
        url = match.group(0)
        assert "鉴权开启" in line
        chunk = b"authed"
        h = _sha(chunk)
        with pytest.raises(SyncError):
            HttpCasRemote(url).put_chunk(h, chunk)
        assert HttpCasRemote(url, token="tok-123").put_chunk(h, chunk) is True
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
            proc.wait(timeout=5)
