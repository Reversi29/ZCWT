# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""仓库浏览服务测试：只读 JSON API、单页网页、内容流式下载与校验、
锁 / 审阅（本地与协调服务、不可达降级）、token 鉴权、只读约束、空仓库与 CLI serve。"""

import hashlib
import http.client
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from zcwt.core.cas_http import CasHttpServer
from zcwt.core.kernels import KernelRegistryError
from zcwt.core.repo import Repo, RepoError
from zcwt.core.web import RepoWebServer
from zcwt.drivers.cylinder import CylinderDriver, CylinderKernel
from zcwt.sdk.driver import DriverError

ROOT = Path(__file__).resolve().parents[1]
PAPER = "# 标题\n\n正文。\n".encode("utf-8")
DATA = random.Random(5).randbytes(100_000)


def _raw(server, method: str, path: str, headers: dict | None = None):
    """发一个原始 HTTP 请求，返回 (状态码, 响应体, 响应头)。"""
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read(), dict(resp.getheaders())
    finally:
        conn.close()


def _call(server, path: str, method: str = "GET", headers: dict | None = None):
    """发一个期望 JSON 的请求，返回 (状态码, 解析后的 JSON 或 None, 响应头)。"""
    status, body, resp_headers = _raw(server, method, path, headers=headers)
    return status, (json.loads(body.decode("utf-8")) if body else None), resp_headers


@pytest.fixture()
def repo(workdir):
    """含三个资产的仓库：配方资产 cyl-001（两次提交）、文本 paper-001、二进制 data-001。"""
    r = Repo.init(workdir / "repo", actor="alice")
    driver = CylinderDriver()
    kernel = CylinderKernel()
    native = workdir / "cyl.json"
    native.write_text(json.dumps({"radius": 10, "height": 20}), encoding="utf-8")
    r.commit_asset("cyl-001", driver.extract(str(native)), kernel, "feat: 初始圆柱")
    native.write_text(json.dumps({"radius": 12, "height": 20}), encoding="utf-8")
    r.commit_asset("cyl-001", driver.extract(str(native)), kernel, "feat: 半径 10 → 12")
    r.commit_content("paper-001", PAPER, "text", "feat: 论文初稿")
    r.commit_content("data-001", DATA, "binary", "feat: 数据集")
    return r


@pytest.fixture()
def web(repo):
    srv = RepoWebServer(repo.root, port=0).start()
    yield srv
    srv.stop()


# ---- 网页与基础路由 ----


def test_page_served(web):
    status, body, headers = _raw(web, "GET", "/")
    assert status == 200
    assert headers["Content-Type"].startswith("text/html")
    assert headers["X-Content-Type-Options"] == "nosniff"
    html = body.decode("utf-8")
    assert "ZCWT 仓库浏览" in html and "/api/assets" in html and "/api/locks" in html

    status, body, headers = _raw(web, "HEAD", "/")
    assert status == 200 and body == b""
    assert int(headers["Content-Length"]) == len(html.encode("utf-8"))

    status, body, headers = _raw(web, "GET", "/index.html")
    assert status == 200 and body.decode("utf-8") == html


def test_unknown_paths(web):
    for path in ("/nope", "/api/nope", "/api/assets/cyl-001/bogus", "/api/assets/cyl-001/log/extra"):
        status, err, _ = _call(web, path)
        assert status == 404, path
        assert err["error"] == "not_found"


def test_repo_info(web, repo):
    status, info, headers = _call(web, "/api/repo")
    assert status == 200
    assert headers["Cache-Control"] == "no-store"
    assert info["service"] == "zcwt-web" and info["version"] == "0.1"
    assert info["repo"] == "repo"
    assert info["head"] == repo.head()
    assert info["branch"] == repo.branch()
    assert info["assets"] == 3
    assert info["coord"] is None
    assert info["token_required"] is False


def test_repo_read_helpers(repo, workdir):
    assert repo.assets() == ["cyl-001", "data-001", "paper-001"]
    # 提交顺序：cyl r=10 → cyl r=12 → paper → data
    assert repo.assets("HEAD~1") == ["cyl-001", "paper-001"]
    assert repo.assets("HEAD~2") == ["cyl-001"]
    assert repo.has_commits()
    assert repo.head() == repo.log()[0].sha
    assert repo.branch()

    fresh = Repo.init(workdir / "fresh-helpers")
    assert fresh.assets() == []
    assert fresh.head() is None
    assert not fresh.has_commits()
    with pytest.raises(RepoError, match="未知版本"):
        fresh.assets("HEAD~1")


# ---- 资产列表与详情 ----


def test_assets_list(web, repo):
    status, data, _ = _call(web, "/api/assets")
    assert status == 200 and data["rev"] == "HEAD"
    items = {item["id"]: item for item in data["assets"]}
    assert list(items) == ["cyl-001", "data-001", "paper-001"]

    cyl = items["cyl-001"]
    assert cyl["kind"] == "recipe" and cyl["type"] is None
    assert cyl["oid"] == repo.read_pointer("cyl-001")["oid"]
    assert cyl["size"] == len(repo.read_snapshot("cyl-001"))

    paper = items["paper-001"]
    assert paper["kind"] == "content" and paper["type"] == "text"
    assert paper["size"] == len(PAPER) and paper["oid"] == repo.read_pointer("paper-001")["oid"]
    assert items["data-001"]["type"] == "binary" and items["data-001"]["size"] == len(DATA)

    # 指定旧版本：HEAD~1 还没有数据集，HEAD~2 只有圆柱
    status, old, _ = _call(web, "/api/assets?rev=HEAD~1")
    assert status == 200 and [item["id"] for item in old["assets"]] == ["cyl-001", "paper-001"]
    status, old, _ = _call(web, "/api/assets?rev=HEAD~2")
    assert status == 200 and [item["id"] for item in old["assets"]] == ["cyl-001"]
    status, err, _ = _call(web, "/api/assets?rev=HEAD~9")
    assert status == 400 and err["error"] == "unknown_rev"


def test_asset_detail(web, repo):
    status, detail, _ = _call(web, "/api/assets/cyl-001")
    assert status == 200
    assert detail["kind"] == "recipe" and detail["type"] is None and detail["meta"] is None
    assert detail["recipe"] == repo.read_recipe("cyl-001")
    assert detail["rev"] == "HEAD"
    assert detail["pointer"] == {
        "version": "zcwt-cas/v1",
        "oid": repo.read_pointer("cyl-001")["oid"],
        "size": len(repo.read_snapshot("cyl-001")),
    }

    status, detail, _ = _call(web, "/api/assets/paper-001")
    assert status == 200
    assert detail["kind"] == "content" and detail["type"] == "text" and detail["recipe"] is None
    assert detail["meta"] == repo.read_meta("paper-001")
    assert detail["meta"]["facets"]

    # 旧版本里还没有论文（HEAD~2 是圆柱的第二次提交）
    status, err, _ = _call(web, "/api/assets/paper-001?rev=HEAD~2")
    assert status == 404 and err["error"] == "asset_not_found"
    status, err, _ = _call(web, "/api/assets/paper-001?rev=deadbeef")
    assert status == 400 and err["error"] == "unknown_rev"
    status, err, _ = _call(web, "/api/assets/bad%20id")
    assert status == 400 and err["error"] == "invalid_asset"
    status, err, _ = _call(web, "/api/assets/ghost")
    assert status == 404 and err["error"] == "asset_not_found"


# ---- 日志 / diff / 校验 ----


def test_log(web, repo):
    status, data, _ = _call(web, "/api/assets/cyl-001/log")
    assert status == 200
    assert [c["message"] for c in data["commits"]] == ["feat: 半径 10 → 12", "feat: 初始圆柱"]
    assert data["commits"][0]["sha"] == repo.log("cyl-001")[0].sha
    assert data["commits"][1]["sha"] == repo.log("cyl-001")[1].sha

    status, data, _ = _call(web, "/api/assets/cyl-001/log?limit=1")
    assert status == 200 and len(data["commits"]) == 1

    for bad in ("0", "201", "abc", "-1"):
        status, err, _ = _call(web, f"/api/assets/cyl-001/log?limit={bad}")
        assert status == 400 and err["error"] == "invalid_request", bad
    status, err, _ = _call(web, "/api/assets/ghost/log")
    assert status == 404 and err["error"] == "asset_not_found"


def test_diff_defaults_to_previous_commit_of_asset(web, repo):
    prev = repo.log("cyl-001")[1].sha
    status, data, _ = _call(web, "/api/assets/cyl-001/diff")
    assert status == 200
    assert data["from"] == prev and data["to"] == "HEAD"
    assert data["diff"] == repo.diff("cyl-001", prev, "HEAD")
    assert data["diff"]["summary"]["total"] >= 1
    assert "radius" in json.dumps(data["diff"]["changes"], ensure_ascii=False)

    status, data, _ = _call(web, "/api/assets/cyl-001/diff?from=HEAD~1&to=HEAD")
    assert status == 200 and data["from"] == "HEAD~1"
    assert data["diff"] == repo.diff("cyl-001", "HEAD~1", "HEAD")

    # 只有一个提交的资产：没有可对比的基线
    status, err, _ = _call(web, "/api/assets/paper-001/diff")
    assert status == 409 and err["error"] == "no_baseline"
    assert "paper-001" in err["message"]

    status, err, _ = _call(web, "/api/assets/cyl-001/diff?from=HEAD~9")
    assert status == 400 and err["error"] == "unknown_rev"
    status, err, _ = _call(web, "/api/assets/cyl-001/diff?to=HEAD~9")
    assert status == 400 and err["error"] == "unknown_rev"
    status, err, _ = _call(web, "/api/assets/ghost/diff")
    assert status == 404 and err["error"] == "asset_not_found"


def test_diff_content_asset(web, repo):
    repo.commit_content("paper-001", "# 标题\n\n正文（修订）。\n".encode("utf-8"), "text", "feat: 修订正文")
    prev = repo.log("paper-001")[1].sha
    status, data, _ = _call(web, "/api/assets/paper-001/diff")
    assert status == 200
    assert data["from"] == prev and data["to"] == "HEAD"
    assert data["diff"] == repo.diff("paper-001", prev, "HEAD")
    assert data["diff"]["summary"]["total"] >= 1


def test_verify(web, repo):
    status, v, _ = _call(web, "/api/assets/cyl-001/verify")
    assert status == 200 and v["ok"] is True and v["kind"] == "recipe"
    assert v["rebuild_hash"] == v["stored_hash"] == repo.read_pointer("cyl-001")["oid"]
    assert v["degraded"] == [] and v["unresolved"] == []

    status, v, _ = _call(web, "/api/assets/paper-001/verify")
    assert status == 200 and v["ok"] is True and v["kind"] == "content"
    expected = "sha256:" + hashlib.sha256(PAPER).hexdigest()
    assert v["rebuild_hash"] == v["stored_hash"] == expected

    # 旧版本（配方 r=10，第一次提交）也能校验
    status, v, _ = _call(web, "/api/assets/cyl-001/verify?rev=HEAD~3")
    assert status == 200 and v["ok"] is True and v["rev"] == "HEAD~3"

    status, err, _ = _call(web, "/api/assets/ghost/verify")
    assert status == 404 and err["error"] == "asset_not_found"
    status, err, _ = _call(web, "/api/assets/cyl-001/verify?rev=HEAD~9")
    assert status == 400 and err["error"] == "unknown_rev"


def test_verify_content_tampered(web, repo):
    oid = repo.read_pointer("data-001")["oid"].removeprefix("sha256:")
    chunk = repo.cas.manifest(oid)["chunks"][0]
    repo.cas._chunk_path(chunk).unlink()
    status, v, _ = _call(web, "/api/assets/data-001/verify")
    assert status == 200 and v["ok"] is False and v["kind"] == "content"
    assert v["stored_hash"] == repo.read_pointer("data-001")["oid"]


def test_verify_recipe_kernel_failure(web, monkeypatch):
    def boom(*args, **kwargs):
        raise KernelRegistryError("没有可用的重放内核")

    monkeypatch.setattr("zcwt.core.web.kernel_for", boom)
    status, err, _ = _call(web, "/api/assets/cyl-001/verify")
    assert status == 422 and err["error"] == "verify_error" and "重放内核" in err["message"]


def test_verify_recipe_driver_failure(web, monkeypatch):
    def boom(*args, **kwargs):
        raise DriverError("未找到 FreeCAD（freecadcmd）")

    monkeypatch.setattr("zcwt.core.repo.replay", boom)
    status, err, _ = _call(web, "/api/assets/cyl-001/verify")
    assert status == 422 and err["error"] == "verify_error" and "FreeCAD" in err["message"]


# ---- 内容下载 ----


def test_content_download(web, repo):
    status, body, headers = _raw(web, "GET", "/api/assets/paper-001/content")
    assert status == 200 and body == PAPER
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Disposition"] == 'attachment; filename="paper-001"'
    assert headers["X-ZCWT-Oid"] == repo.read_pointer("paper-001")["oid"].removeprefix("sha256:")
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert int(headers["Content-Length"]) == len(PAPER)

    # 多块二进制：完整往返
    status, body, headers = _raw(web, "GET", "/api/assets/data-001/content")
    assert status == 200 and body == DATA
    assert int(headers["Content-Length"]) == len(DATA)

    # 旧版本（配方 r=10，第一次提交）
    status, body, _ = _raw(web, "GET", "/api/assets/cyl-001/content?rev=HEAD~3")
    assert status == 200 and body == repo.read_snapshot("cyl-001", "HEAD~3")

    status, body, headers = _raw(web, "HEAD", "/api/assets/data-001/content")
    assert status == 200 and body == b""
    assert int(headers["Content-Length"]) == len(DATA)

    status, body, _ = _raw(web, "GET", "/api/assets/paper-001/content?rev=HEAD~2")
    assert status == 404 and json.loads(body)["error"] == "asset_not_found"
    status, body, _ = _raw(web, "GET", "/api/assets/paper-001/content?rev=HEAD~9")
    assert status == 400 and json.loads(body)["error"] == "unknown_rev"


def test_content_download_corrupt_and_missing(web, repo):
    oid = repo.read_pointer("data-001")["oid"].removeprefix("sha256:")
    chunk = repo.cas.manifest(oid)["chunks"][0]
    chunk_path = repo.cas._chunk_path(chunk)
    chunk_path.write_bytes(b"\x00" * len(chunk_path.read_bytes()))

    # 校验不通过：整份拒绝，不发出半个字节
    status, body, _ = _raw(web, "GET", "/api/assets/data-001/content")
    assert status == 500 and json.loads(body)["error"] == "corrupt_blob"

    # 清单缺失
    repo.cas._blob_path(oid).unlink()
    status, body, _ = _raw(web, "GET", "/api/assets/data-001/content")
    assert status == 404 and json.loads(body)["error"] == "blob_not_found"


# ---- 锁与审阅 ----


def test_locks_local(web, repo):
    status, data, _ = _call(web, "/api/locks")
    assert status == 200 and data == {"source": "local", "locks": []}

    repo.lock_asset("cyl-001", "改半径")
    status, data, _ = _call(web, "/api/locks")
    assert data["source"] == "local"
    assert len(data["locks"]) == 1
    lock = data["locks"][0]
    assert (lock["asset"], lock["owner"], lock["reason"]) == ("cyl-001", "alice", "改半径")
    assert lock["created"]


def test_reviews_local(web, repo):
    status, data, _ = _call(web, "/api/reviews")
    assert status == 200 and data == {"source": "local", "reviews": []}

    review = repo.reviews().open("alice", "cyl-001", "HEAD~1", "HEAD", "初审")
    status, data, _ = _call(web, "/api/reviews")
    assert data["source"] == "local"
    assert [r["id"] for r in data["reviews"]] == [review.id]
    item = data["reviews"][0]
    assert (item["asset"], item["title"], item["status"], item["author"]) == ("cyl-001", "初审", "open", "alice")

    status, data, _ = _call(web, "/api/reviews?status=open")
    assert status == 200 and len(data["reviews"]) == 1
    status, data, _ = _call(web, "/api/reviews?status=approved")
    assert status == 200 and data["reviews"] == []
    status, err, _ = _call(web, "/api/reviews?status=bogus")
    assert status == 400 and err["error"] == "invalid_request"


def test_locks_and_reviews_via_coord(workdir, repo):
    coord = CasHttpServer(workdir / "remote", port=0).start()
    server = None
    try:
        bob = Repo(repo.root, actor="bob", coord=coord.url)
        bob.lock_asset("paper-001", "写第二章")
        review = bob.reviews().open("bob", "paper-001", "HEAD~1", "HEAD", "跨机审阅")

        server = RepoWebServer(repo.root, port=0, coord=coord.url).start()
        status, info, _ = _call(server, "/api/repo")
        assert status == 200 and info["coord"] == coord.url

        status, data, _ = _call(server, "/api/locks")
        assert status == 200 and data["source"] == "remote" and "error" not in data
        assert [(lock["asset"], lock["owner"]) for lock in data["locks"]] == [("paper-001", "bob")]

        status, data, _ = _call(server, "/api/reviews")
        assert status == 200 and data["source"] == "remote" and "error" not in data
        assert [r["id"] for r in data["reviews"]] == [review.id]
        assert data["reviews"][0]["asset"] == "paper-001"

        # 协调服务停掉后：仍然 200，但降级为空列表 + error（不回退到本地文件）
        coord.stop()
        status, data, _ = _call(server, "/api/locks")
        assert status == 200 and data["source"] == "remote" and data["locks"] == []
        assert "无法连接协调服务" in data["error"]
        status, data, _ = _call(server, "/api/reviews")
        assert status == 200 and data["reviews"] == []
        assert "无法连接协调服务" in data["error"]
    finally:
        if server is not None:
            server.stop()
        coord.stop()


# ---- token 鉴权与只读约束 ----


def test_token_auth(repo):
    srv = RepoWebServer(repo.root, port=0, token="s3cret").start()
    try:
        status, body, headers = _raw(srv, "GET", "/api/repo")
        assert status == 401
        assert headers.get("WWW-Authenticate") == "Bearer"
        assert json.loads(body)["error"] == "unauthorized"

        status, _, _ = _raw(srv, "GET", "/api/repo", headers={"Authorization": "Bearer wrong"})
        assert status == 401
        status, _, _ = _raw(srv, "GET", "/api/repo", headers={"Authorization": "Basic s3cret"})
        assert status == 401

        status, info, _ = _call(srv, "/api/repo", headers={"Authorization": "Bearer s3cret"})
        assert status == 200 and info["token_required"] is True

        # 网页本身是不含数据的静态壳子，不设防；数据接口全部要 token
        status, body, _ = _raw(srv, "GET", "/")
        assert status == 200 and "ZCWT 仓库浏览".encode("utf-8") in body
        for path in (
            "/api/assets",
            "/api/assets/cyl-001",
            "/api/assets/cyl-001/log",
            "/api/assets/cyl-001/diff",
            "/api/assets/cyl-001/verify",
            "/api/assets/paper-001/content",
            "/api/locks",
            "/api/reviews",
        ):
            status, _, _ = _raw(srv, "GET", path)
            assert status == 401, path
    finally:
        srv.stop()


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/api/assets"),
        ("PUT", "/api/assets/cyl-001"),
        ("DELETE", "/api/assets/cyl-001/content"),
        ("PATCH", "/api/assets/cyl-001/verify"),
        ("POST", "/api/repo"),
        ("DELETE", "/api/locks"),
        ("POST", "/api/reviews"),
        ("POST", "/"),
    ],
)
def test_read_only(web, method, path):
    status, body, headers = _raw(web, method, path)
    assert status == 405
    assert headers.get("Allow") == "GET, HEAD"
    assert json.loads(body)["error"] == "method_not_allowed"


def test_head_requests(web):
    paths = (
        "/api/repo",
        "/api/assets",
        "/api/assets/cyl-001",
        "/api/assets/cyl-001/log",
        "/api/assets/cyl-001/diff",
        "/api/assets/cyl-001/verify",
        "/api/locks",
        "/api/reviews",
    )
    for path in paths:
        get_status, get_body, _ = _raw(web, "GET", path)
        status, body, headers = _raw(web, "HEAD", path)
        assert status == get_status == 200, path
        assert body == b"", path
        assert int(headers["Content-Length"]) == len(get_body), path


# ---- 空仓库 ----


def test_empty_repo(workdir):
    fresh = Repo.init(workdir / "fresh")
    srv = RepoWebServer(fresh.root, port=0).start()
    try:
        status, info, _ = _call(srv, "/api/repo")
        assert status == 200 and info["head"] is None and info["assets"] == 0
        status, data, _ = _call(srv, "/api/assets")
        assert status == 200 and data == {"rev": "HEAD", "assets": []}
        for path in (
            "/api/assets/ghost",
            "/api/assets/ghost/log",
            "/api/assets/ghost/diff",
            "/api/assets/ghost/verify",
            "/api/assets/ghost/content",
        ):
            status, err, _ = _call(srv, path)
            assert status == 404 and err["error"] == "asset_not_found", path
        status, err, _ = _call(srv, "/api/assets?rev=HEAD~1")
        assert status == 400 and err["error"] == "unknown_rev"
        status, data, _ = _call(srv, "/api/locks")
        assert status == 200 and data["locks"] == []
        status, data, _ = _call(srv, "/api/reviews")
        assert status == 200 and data["reviews"] == []
    finally:
        srv.stop()


def test_rejects_non_repo_dir(workdir):
    with pytest.raises(RepoError):
        RepoWebServer(workdir / "not-a-repo", port=0)


# ---- CLI serve ----


def _spawn_serve(*args: str) -> tuple[subprocess.Popen, str]:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    for key in ("ZCWT_USER", "ZCWT_COORD_REMOTE", "ZCWT_CAS_REMOTE", "ZCWT_CAS_TOKEN"):
        env.pop(key, None)
    proc = subprocess.Popen(
        [sys.executable, "-m", "zcwt.cli", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=ROOT,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    match = re.search(r"http://127\.0\.0\.1:\d+", line)
    assert match, f"未从输出中解析到地址：{line!r}"
    return proc, match.group(0)


def _stop(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:  # pragma: no cover
        proc.kill()


def _get_json(url: str, headers: dict | None = None, timeout: float = 5.0):
    deadline = time.time() + timeout
    while True:
        try:
            req = urllib.request.Request(url, headers=headers or {})
            with urllib.request.urlopen(req, timeout=2) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except OSError:
            if time.time() > deadline:
                raise
            time.sleep(0.05)


def test_cli_serve(repo):
    proc, url = _spawn_serve("-C", str(repo.root), "serve", "--port", "0")
    try:
        status, info = _get_json(url + "/api/repo")
        assert status == 200 and info["assets"] == 3
        assert info["head"] == repo.head()
        status, data = _get_json(url + "/api/assets/cyl-001/diff")
        assert status == 200 and data["diff"]["summary"]["total"] >= 1
        with urllib.request.urlopen(url + "/", timeout=2) as resp:
            assert "ZCWT 仓库浏览" in resp.read().decode("utf-8")
    finally:
        _stop(proc)


def test_cli_serve_token(repo):
    proc, url = _spawn_serve("-C", str(repo.root), "serve", "--port", "0", "--token", "s3cret")
    try:
        status, err = _get_json(url + "/api/repo")
        assert status == 401 and err["error"] == "unauthorized"
        status, info = _get_json(url + "/api/repo", headers={"Authorization": "Bearer s3cret"})
        assert status == 200 and info["token_required"] is True
    finally:
        _stop(proc)
