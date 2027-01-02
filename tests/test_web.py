# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""仓库服务测试：JSON API（读 + 写）、单页网页、内容流式下载与校验、预览（内联 MIME / 文本 / PDF / 模型）、
锁 / 审阅（本地与协调服务、不可达降级）、离线队列只读视图与网页端重放、token 与写令牌鉴权、每用户登录（令牌绑定操作者）、
RBAC、方法约束、空仓库与 CLI serve。"""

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
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from zcwt.core.cas_http import CasHttpServer
from zcwt.core.kernels import KernelRegistryError
from zcwt.core.coord import CoordRemote, OfflineQueue
from zcwt.core.repo import Repo, RepoError
from zcwt.core.users import UserStore, UserStoreError
from zcwt.core.web import RepoWebServer
from zcwt.drivers.cylinder import (
    CylinderDriver,
    CylinderKernel,
    box_ir,
    chamfered_box_ir,
    chamfered_cylinder_ir,
    cylinder_ir,
    filleted_box_ir,
    filleted_cylinder_ir,
    intersect_ir,
    plate_ir,
    shaft_ir,
    sphere_ir,
    stepped_box_ir,
    torus_ir,
    tube_ir,
)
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


def _exchange(server, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    """带请求体的请求，返回 (状态码, 解析后的 JSON 或 None, 响应头)。"""
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw.decode("utf-8")) if raw else None), dict(resp.getheaders())
    finally:
        conn.close()


def _send_json(server, method: str, path: str, payload: dict | None = None, headers: dict | None = None):
    hdrs = dict(headers or {})
    body = None
    if payload is not None:
        hdrs["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    return _exchange(server, method, path, body=body, headers=hdrs)


def _post_bytes(server, path: str, data: bytes, headers: dict | None = None):
    return _exchange(server, "POST", path, body=data, headers=headers)


def _git(root, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _write_members(repo) -> None:
    """建立成员策略：alice owner、bob maintainer、carol contributor、dave viewer。"""
    (repo.root / "members.json").write_text(
        json.dumps(
            {
                "version": 1,
                "members": {"alice": "owner", "bob": "maintainer", "carol": "contributor", "dave": "viewer"},
            }
        ),
        encoding="utf-8",
    )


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
    assert "ZCWT 仓库" in html and "/api/assets" in html and "/api/locks" in html and "/api/reviews" in html
    # 离线队列面板：只读视图 + 重放我的条目（试运行 / 重放）
    assert "/api/queue" in html and 'id="queue"' in html and "loadQueue" in html and "zcwt coord flush" in html
    assert "/api/queue/flush" in html and "flushQueue" in html and "renderFlushResult" in html
    assert 'id="queue-out"' in html and "重放我的条目" in html and "试运行" in html
    assert "set-write-token" in html and "X-ZCWT-Actor" in html
    # 每用户登录界面与接口
    assert "login-token" in html and "/api/auth" in html and "/api/me" in html and "logout-btn" in html
    # 预览：文本预览接口、内联内容与模型 SVG（圆柱 / 长方体 / 回转体）、PDF iframe
    assert 'assetPath(detail.id, "preview")' in html and "inline=1" in html and "renderCylinder" in html
    assert "renderBox" in html and "modelFromRecipe" in html and "paramValue" in html
    assert "recipeSpec" in html and "revolveSpec" in html and "sketchCenterX" in html and "booleanSpec" in html
    assert "renderSphere" in html and "renderTorus" in html and "renderTube" in html
    assert "renderSteppedCylinder" in html and "renderSteppedBox" in html and "renderBoxWithHole" in html
    # 倒角（feature.chamfer）与求交（bool.intersect）的求值规则与示意图
    assert "chamferSpec" in html and "renderChamferedCylinder" in html and "renderChamferedBox" in html
    assert "face-chamfer" in html and 'op === "bool.intersect"' in html and "chamfered_cylinder: renderChamferedCylinder" in html
    # 圆角（feature.fillet）的求值规则与示意图
    assert "filletSpec" in html and "renderFilletedCylinder" in html and "renderFilletedBox" in html
    assert "face-fillet" in html and 'op === "feature.fillet"' in html and "filleted_cylinder: renderFilletedCylinder" in html
    assert 'p.preview === "pdf"' in html and 'el("iframe"' in html
    # 资产列表：搜索框、kind 过滤、分页按钮
    assert 'id="asset-q"' in html and 'id="asset-kind"' in html and 'id="asset-next"' in html
    assert "URLSearchParams" in html and 'params.set("limit"' in html and "bindAssetList" in html

    status, body, headers = _raw(web, "HEAD", "/")
    assert status == 200 and body == b""
    assert int(headers["Content-Length"]) == len(html.encode("utf-8"))

    status, body, headers = _raw(web, "GET", "/index.html")
    assert status == 200 and body.decode("utf-8") == html


def test_unknown_paths(web):
    for path in ("/nope", "/api/nope", "/api/assets/cyl-001/bogus", "/api/assets/cyl-001/log/extra", "/api/queue/nope"):
        status, err, _ = _call(web, path)
        assert status == 404, path
        assert err["error"] == "not_found"


def test_repo_info(web, repo):
    status, info, headers = _call(web, "/api/repo")
    assert status == 200
    assert headers["Cache-Control"] == "no-store"
    assert info["service"] == "zcwt-web" and info["version"] == "0.7"
    assert info["repo"] == "repo"
    assert info["head"] == repo.head()
    assert info["branch"] == repo.branch()
    assert info["assets"] == 3
    assert info["coord"] is None
    assert info["token_required"] is False
    assert info["write_token_required"] is False
    assert info["separate_write_token"] is False
    assert info["auth_required"] is False
    assert info["user_tokens"] is False
    assert info["default_actor"] == web.actor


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


def test_assets_pagination_and_search(repo, web):
    """资产列表：q 按 id 子串搜索（不区分大小写）、kind / type 过滤、limit / offset 分页与参数校验。"""
    for i in range(12):
        repo.commit_content(f"item-{i:02d}", f"line {i}\n".encode("utf-8"), "text", f"feat: 条目 {i}")
    repo.commit_content("shot-001", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image", "feat: 截图")
    all_ids = repo.assets()
    assert len(all_ids) == 16 and all_ids == sorted(all_ids)

    # 缺省：全部返回（≤100 条），并带分页元数据
    status, data, _ = _call(web, "/api/assets")
    assert status == 200 and data["rev"] == "HEAD"
    assert [item["id"] for item in data["assets"]] == all_ids
    assert data["total"] == 16 and data["limit"] == 100 and data["offset"] == 0 and data["has_more"] is False
    assert data["query"] == {"q": None, "kind": None, "type": None}

    # limit / offset 分页：total 是过滤后的总数，has_more 表示后面还有
    status, data, _ = _call(web, "/api/assets?limit=5&offset=5")
    assert status == 200 and [item["id"] for item in data["assets"]] == all_ids[5:10]
    assert data["total"] == 16 and data["limit"] == 5 and data["offset"] == 5 and data["has_more"] is True
    status, data, _ = _call(web, "/api/assets?limit=5&offset=15")
    assert [item["id"] for item in data["assets"]] == all_ids[15:] and data["has_more"] is False
    status, data, _ = _call(web, "/api/assets?limit=5&offset=99")
    assert status == 200 and data["assets"] == [] and data["total"] == 16 and data["offset"] == 99
    assert data["has_more"] is False
    # 分页元数据不影响资产摘要字段
    status, data, _ = _call(web, "/api/assets?limit=1")
    assert set(data["assets"][0]) == {"id", "kind", "type", "oid", "size"}

    # q：id 子串，不区分大小写；total 是过滤后的总数
    status, data, _ = _call(web, "/api/assets?q=ITEM-0")
    assert [item["id"] for item in data["assets"]] == [f"item-{i:02d}" for i in range(10)]
    assert data["total"] == 10 and data["has_more"] is False and data["query"]["q"] == "ITEM-0"
    status, data, _ = _call(web, "/api/assets?q=item-1")
    assert [item["id"] for item in data["assets"]] == ["item-10", "item-11"]
    status, data, _ = _call(web, "/api/assets?q=item-&limit=4&offset=4")
    assert [item["id"] for item in data["assets"]] == ["item-04", "item-05", "item-06", "item-07"]
    assert data["total"] == 12 and data["has_more"] is True
    status, data, _ = _call(web, "/api/assets?q=item-&limit=4&offset=8")
    assert [item["id"] for item in data["assets"]] == ["item-08", "item-09", "item-10", "item-11"]
    assert data["total"] == 12 and data["has_more"] is False and data["offset"] == 8
    status, data, _ = _call(web, "/api/assets?q=zzz")
    assert status == 200 and data["assets"] == [] and data["total"] == 0 and data["has_more"] is False
    # 前后空白会被去掉；URL 编码的搜索词可用；空 q 等同不搜索
    status, data, _ = _call(web, "/api/assets?q=%20item-11%20")
    assert [item["id"] for item in data["assets"]] == ["item-11"] and data["query"]["q"] == "item-11"
    status, data, _ = _call(web, "/api/assets?q=%20%20")
    assert data["total"] == 16 and data["query"]["q"] is None

    # kind / type 过滤（type 只对内容资产有意义，配方资产 type 为 null）
    status, data, _ = _call(web, "/api/assets?kind=recipe")
    assert [item["id"] for item in data["assets"]] == ["cyl-001"] and data["total"] == 1
    status, data, _ = _call(web, "/api/assets?kind=content&type=image")
    assert [item["id"] for item in data["assets"]] == ["shot-001"] and data["total"] == 1
    status, data, _ = _call(web, "/api/assets?type=text&q=item-1")
    assert [item["id"] for item in data["assets"]] == ["item-10", "item-11"]
    assert data["query"] == {"q": "item-1", "kind": None, "type": "text"}
    status, data, _ = _call(web, "/api/assets?kind=recipe&type=image")
    assert data["assets"] == [] and data["total"] == 0
    status, data, _ = _call(web, "/api/assets?kind=content&limit=2&offset=2")
    content_ids = [asset_id for asset_id in all_ids if asset_id != "cyl-001"]
    assert [item["id"] for item in data["assets"]] == content_ids[2:4]
    assert data["total"] == len(content_ids) == 15

    # 旧版本同样可分页搜索
    status, data, _ = _call(web, "/api/assets?rev=HEAD~1&q=paper")
    assert status == 200 and data["rev"] == "HEAD~1"
    assert [item["id"] for item in data["assets"]] == ["paper-001"] and data["total"] == 1

    # 参数校验：越界 / 非整数 / 未知 kind / 过长的 q → 400 invalid_request
    for bad in ("limit=0", "limit=501", "limit=abc", "offset=-1", "offset=x", "kind=bogus"):
        status, err, _ = _call(web, f"/api/assets?{bad}")
        assert status == 400 and err["error"] == "invalid_request", bad
    status, err, _ = _call(web, "/api/assets?q=" + "a" * 129)
    assert status == 400 and err["error"] == "invalid_request"
    status, data, _ = _call(web, "/api/assets?q=" + "a" * 128)
    assert status == 200 and data["assets"] == [] and data["total"] == 0

    # HEAD 同样带分页元数据但不写响应体；POST 仍 405
    status, body, headers = _raw(web, "HEAD", "/api/assets?limit=2")
    assert status == 200 and body == b"" and int(headers["Content-Length"]) > 0
    status, err, headers = _call(web, "/api/assets?limit=2", method="POST")
    assert status == 405 and headers["Allow"] == "GET, HEAD"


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


def test_queue_view(web, repo, workdir):
    """离线队列只读视图：空队列、待重放与失败条目（flush 业务拒绝）、损坏文件降级。"""
    status, data, _ = _call(web, "/api/queue")
    assert status == 200
    assert data == {"source": "local", "path": ".zcwt/coord-queue.json", "pending": 0, "failed": 0, "entries": []}

    path = repo.root / ".zcwt" / "coord-queue.json"
    queue = OfflineQueue(path)
    first = queue.enqueue("lock.acquire", "alice", {"asset": "cyl-001", "reason": "改半径"})
    second = queue.enqueue("review.open", "bob", {"asset": "paper-001", "from": "HEAD~1", "to": "HEAD", "title": "跨机审阅"})
    status, data, _ = _call(web, "/api/queue")
    assert status == 200 and (data["pending"], data["failed"]) == (2, 0)
    assert [e["id"] for e in data["entries"]] == [first.id, second.id]
    item = data["entries"][0]
    assert (item["action"], item["actor"], item["status"], item["target"]) == ("lock.acquire", "alice", "pending", "cyl-001")
    assert item["summary"] == "cyl-001（改半径）" and item["params"] == {"asset": "cyl-001", "reason": "改半径"}
    assert item["key"] == first.key and item["created"]
    assert data["entries"][1]["summary"] == "paper-001（跨机审阅）" and data["entries"][1]["target"] == "paper-001"

    # 失败条目：flush 时服务端业务拒绝（锁已被 bob 持有），保留在队列里并计入 failed
    coord = CasHttpServer(workdir / "queue-coord", port=0).start()
    try:
        CoordRemote(coord.url).acquire("cyl-001", "bob", "占着")
        result = queue.flush(CoordRemote(coord.url))
        assert (result.ok, result.failed) == (1, 1)  # review.open 重放成功被移除，lock.acquire 被拒
        queue.enqueue("lock.acquire", "alice", {"asset": "data-001"})  # q-0003，仍待重放
        status, data, _ = _call(web, "/api/queue")
        assert status == 200 and (data["pending"], data["failed"]) == (1, 1)
        assert [e["id"] for e in data["entries"]] == ["q-0001", "q-0003"]
        failed = data["entries"][0]
        assert failed["status"] == "failed" and failed["attempts"] == 1 and failed["failed_at"]
        assert "bob" in failed["last_error"]
        pending = data["entries"][1]
        assert pending["status"] == "pending" and pending["summary"] == "data-001"
    finally:
        coord.stop()

    # 队列文件损坏：仍 200，空列表 + error（不回 500）
    path.write_text("{broken", encoding="utf-8")
    status, data, _ = _call(web, "/api/queue")
    assert status == 200 and (data["pending"], data["failed"]) == (0, 0) and data["entries"] == []
    assert "离线队列文件无法读取" in data["error"]


def test_queue_flush_via_web(workdir, repo):
    """网页端重放离线队列（M8.15）：只重放当前操作者自己的、有权限的 pending 条目；幂等可重复。"""
    _write_members(repo)  # alice owner / bob maintainer / carol contributor / dave viewer
    coord = CasHttpServer(workdir / "flush-coord", port=0).start()
    server = None
    try:
        path = repo.root / ".zcwt" / "coord-queue.json"
        queue = OfflineQueue(path)
        queue.enqueue("lock.acquire", "alice", {"asset": "paper-001", "reason": "离线加锁"})  # q-0001
        queue.enqueue("lock.acquire", "bob", {"asset": "cyl-001"})  # q-0002
        # carol 是 contributor，没有 review.decide 权限（正常情况下入不了队，这里直接写队列模拟角色变更）
        queue.enqueue("review.decide", "carol", {"review_id": "r-0001", "verdict": "approved", "note": ""})  # q-0003
        alice = {"X-ZCWT-Actor": "alice"}
        bob = {"X-ZCWT-Actor": "bob"}

        server = RepoWebServer(repo.root, port=0, coord=coord.url, actor="alice").start()

        # 试运行：只列出 alice 将重放的条目，不改动队列
        status, data, _ = _send_json(server, "POST", "/api/queue/flush", {"dry_run": True}, headers=alice)
        assert status == 200 and data["dry_run"] is True and data["ok"] == 0 and data["items"][0]["outcome"] == "pending"
        assert [item["id"] for item in data["items"]] == ["q-0001"]
        assert (data["pending"], data["deferred"], data["stopped"]) == (3, 2, False)
        assert [entry.id for entry in queue.pending()] == ["q-0001", "q-0002", "q-0003"]

        # 以 alice 重放：q-0001 成功；bob 的条目（他人的）与 carol 的条目（无 review.decide 权限）保留
        status, data, _ = _send_json(server, "POST", "/api/queue/flush", {}, headers=alice)
        assert status == 200
        assert (data["actor"], data["dry_run"], data["ok"], data["skipped"], data["failed"]) == ("alice", False, 1, 0, 0)
        assert (data["pending"], data["deferred"], data["stopped"], data["reason"]) == (2, 2, False, "")
        assert data["items"] == [
            {
                "id": "q-0001",
                "action": "lock.acquire",
                "actor": "alice",
                "target": "paper-001",
                "summary": "paper-001（离线加锁）",
                "outcome": "ok",
                "detail": "锁 paper-001 持有人 alice",
            }
        ]
        assert [entry.id for entry in queue.pending()] == ["q-0002", "q-0003"]
        assert CoordRemote(coord.url).get_lock("paper-001").owner == "alice"

        # 以 bob 重放：q-0002 成功；carol 的条目仍保留（bob 不能替 carol 重放）
        status, data, _ = _send_json(server, "POST", "/api/queue/flush", {}, headers=bob)
        assert status == 200 and (data["ok"], data["pending"], data["deferred"]) == (1, 1, 1)
        assert [entry.id for entry in queue.pending()] == ["q-0003"]
        assert CoordRemote(coord.url).get_lock("cyl-001").owner == "bob"

        # 以 carol 重放：没有 review.decide 权限，条目不动（全部 deferred）
        status, data, _ = _send_json(server, "POST", "/api/queue/flush", {}, headers={"X-ZCWT-Actor": "carol"})
        assert status == 200 and (data["ok"], data["pending"], data["deferred"]) == (0, 1, 1) and data["items"] == []

        # dry_run 类型不对 → 400
        status, err, _ = _send_json(server, "POST", "/api/queue/flush", {"dry_run": "yes"}, headers=alice)
        assert status == 400 and err["error"] == "invalid_request"

        # 协调服务不可达：队列不变，200 + stopped + reason（不是把条目判为失败）
        coord.stop()
        queue.enqueue("lock.acquire", "alice", {"asset": "data-001"})  # q-0004
        status, data, _ = _send_json(server, "POST", "/api/queue/flush", {}, headers=alice)
        assert status == 200 and data["stopped"] is True and data["ok"] == 0 and data["failed"] == 0
        assert "无法连接协调服务" in data["reason"]
        assert [item["id"] for item in data["items"]] == ["q-0004"] and data["items"][0]["outcome"] == "pending"
        assert [entry.id for entry in queue.pending()] == ["q-0003", "q-0004"]
    finally:
        if server is not None:
            server.stop()
        coord.stop()


def test_queue_flush_errors_without_coord_or_write_token(web, repo):
    # 未配置协调服务：无法重放 → 400
    status, err, _ = _send_json(web, "POST", "/api/queue/flush", {})
    assert status == 400 and err["error"] == "invalid_request" and "未配置协调服务" in err["message"]

    # 只读令牌不能重放（写操作 401 write_unauthorized）
    srv = RepoWebServer(repo.root, port=0, token="read", write_token="write").start()
    try:
        status, err, _ = _send_json(srv, "POST", "/api/queue/flush", {}, headers={"Authorization": "Bearer read"})
        assert status == 401 and err["error"] == "write_unauthorized"
    finally:
        srv.stop()

    # 队列文件损坏 → 500 queue_error
    coord = CasHttpServer(repo.root.parent / "broken-queue-coord", port=0).start()
    srv = RepoWebServer(repo.root, port=0, coord=coord.url).start()
    try:
        (repo.root / ".zcwt" / "coord-queue.json").write_text("{broken", encoding="utf-8")
        status, err, _ = _send_json(srv, "POST", "/api/queue/flush", {})
        assert status == 500 and err["error"] == "queue_error" and "离线队列文件无法读取" in err["message"]
    finally:
        srv.stop()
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
        assert status == 200 and "ZCWT 仓库".encode("utf-8") in body
        for path in (
            "/api/assets",
            "/api/assets/cyl-001",
            "/api/assets/cyl-001/log",
            "/api/assets/cyl-001/diff",
            "/api/assets/cyl-001/verify",
            "/api/assets/cyl-001/preview",
            "/api/assets/paper-001/content",
            "/api/assets/paper-001/content?inline=1",
            "/api/locks",
            "/api/reviews",
            "/api/queue",
        ):
            status, _, _ = _raw(srv, "GET", path)
            assert status == 401, path
        status, _, _ = _raw(srv, "POST", "/api/queue/flush", headers={"Authorization": "Bearer wrong"})
        assert status == 401
    finally:
        srv.stop()


@pytest.mark.parametrize(
    "method, path, allow",
    [
        ("POST", "/api/assets", "GET, HEAD"),
        ("PUT", "/api/assets/cyl-001", "GET, HEAD"),
        ("DELETE", "/api/assets/cyl-001/log", "GET, HEAD"),
        ("PATCH", "/api/assets/cyl-001/verify", "GET, HEAD"),
        ("POST", "/api/assets/cyl-001/preview", "GET, HEAD"),
        ("POST", "/api/repo", "GET, HEAD"),
        ("POST", "/api/me", "GET, HEAD"),
        ("POST", "/api/auth", "GET, HEAD"),
        ("POST", "/api/types", "GET, HEAD"),
        ("DELETE", "/api/locks", "GET, HEAD"),
        ("POST", "/api/locks/cyl-001", "GET, HEAD, PUT, DELETE"),
        ("DELETE", "/api/reviews", "GET, HEAD, POST"),
        ("POST", "/api/queue", "GET, HEAD"),
        ("GET", "/api/queue/flush", "POST"),
        ("DELETE", "/api/queue/flush", "POST"),
        ("PUT", "/api/reviews/r-0001", "GET, HEAD"),
        ("GET", "/api/reviews/r-0001/comments", "POST"),
        ("GET", "/api/reviews/r-0001/decisions", "POST"),
        ("PUT", "/api/assets/cyl-001/content", "GET, HEAD, POST"),
        ("GET", "/api/assets/cyl-001/recipe", "POST"),
        ("DELETE", "/api/assets/cyl-001/merge", "POST"),
        ("POST", "/", "GET, HEAD"),
    ],
)
def test_method_not_allowed(web, method, path, allow):
    status, body, headers = _raw(web, method, path)
    assert status == 405
    assert headers.get("Allow") == allow
    assert json.loads(body)["error"] == "method_not_allowed"


def test_head_requests(web):
    paths = (
        "/api/auth",
        "/api/me",
        "/api/repo",
        "/api/types",
        "/api/assets",
        "/api/assets/cyl-001",
        "/api/assets/cyl-001/log",
        "/api/assets/cyl-001/diff",
        "/api/assets/cyl-001/verify",
        "/api/assets/cyl-001/preview",
        "/api/assets/paper-001/preview",
        "/api/locks",
        "/api/reviews",
        "/api/queue",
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
        assert status == 200 and data == {
            "rev": "HEAD",
            "assets": [],
            "total": 0,
            "limit": 100,
            "offset": 0,
            "has_more": False,
            "query": {"q": None, "kind": None, "type": None},
        }
        for path in (
            "/api/assets/ghost",
            "/api/assets/ghost/log",
            "/api/assets/ghost/diff",
            "/api/assets/ghost/verify",
            "/api/assets/ghost/content",
            "/api/assets/ghost/preview",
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
    for key in ("ZCWT_USER", "ZCWT_COORD_REMOTE", "ZCWT_CAS_REMOTE", "ZCWT_CAS_TOKEN", "ZCWT_WEB_WRITE_TOKEN", "ZCWT_WEB_USERS"):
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
            assert "ZCWT 仓库" in resp.read().decode("utf-8")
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


def test_cli_serve_write(repo):
    proc, url = _spawn_serve(
        "-C", str(repo.root), "serve", "--port", "0", "--token", "read", "--write-token", "write", "--actor", "alice"
    )
    try:
        status, _ = _get_json(url + "/api/repo")
        assert status == 401
        status, info = _get_json(url + "/api/repo", headers={"Authorization": "Bearer read"})
        assert status == 200 and info["separate_write_token"] is True and info["default_actor"] == "alice"

        # 读令牌不能写
        req = urllib.request.Request(
            url + "/api/locks/paper-001",
            data=b"{}",
            method="PUT",
            headers={"Authorization": "Bearer read", "Content-Type": "application/json"},
        )
        with pytest.raises(urllib.error.HTTPError) as ei:
            urllib.request.urlopen(req, timeout=2)
        assert ei.value.code == 401 and json.loads(ei.value.read())["error"] == "write_unauthorized"

        # 写令牌可写，缺省操作者取 --actor
        req = urllib.request.Request(
            url + "/api/locks/paper-001",
            data=json.dumps({"reason": "cli"}).encode("utf-8"),
            method="PUT",
            headers={"Authorization": "Bearer write", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            data = json.loads(resp.read())
            assert resp.status == 200
        assert data["lock"]["owner"] == "alice" and data["lock"]["reason"] == "cli"
    finally:
        _stop(proc)


# ---- 写操作：类型与锁 ----


def test_types(web):
    status, data, _ = _call(web, "/api/types")
    assert status == 200
    types = {t["id"]: t for t in data["types"]}
    assert types["text"]["merge"] == "auto" and types["text"]["facets"] == ["text"]
    assert types["binary"]["merge"] == "lock" and types["binary"]["mode"] == "snapshot"
    assert types["image"]["merge"] == "manual" and types["image"]["parent"] == "binary"
    assert types["paper"]["parent"] == "structured-doc"
    assert all({"id", "parent", "mode", "facets", "merge"} <= set(t) for t in data["types"])


def test_lock_and_unlock(web):
    status, data, _ = _send_json(web, "PUT", "/api/locks/paper-001", {"reason": "写第二章"})
    assert status == 200
    lock = data["lock"]
    assert (lock["asset"], lock["owner"], lock["reason"]) == ("paper-001", web.actor, "写第二章")
    assert lock["created"] and data["actor"] == web.actor

    status, data, _ = _call(web, "/api/locks/paper-001")
    assert status == 200 and data["source"] == "local" and data["lock"]["owner"] == web.actor
    status, data, _ = _call(web, "/api/locks")
    assert [item["asset"] for item in data["locks"]] == ["paper-001"]

    # 他人加锁 → 409
    status, err, _ = _send_json(web, "PUT", "/api/locks/paper-001", {}, headers={"X-ZCWT-Actor": "bob"})
    assert status == 409 and err["error"] == "lock_held" and web.actor in err["message"]

    # 请求体可空
    status, data, _ = _send_json(web, "PUT", "/api/locks/cyl-001", None)
    assert status == 200 and data["lock"]["owner"] == web.actor and data["lock"]["reason"] == ""

    status, err, _ = _send_json(web, "PUT", "/api/locks/paper-001", {"reason": 1})
    assert status == 400 and err["error"] == "invalid_request"

    status, data, _ = _call(web, "/api/locks/paper-001", method="DELETE")
    assert status == 200 and data["lock"]["owner"] == web.actor and data["actor"] == web.actor
    status, err, _ = _call(web, "/api/locks/paper-001", method="DELETE")
    assert status == 404 and err["error"] == "lock_not_found"
    status, err, _ = _call(web, "/api/locks/paper-001")
    assert status == 404 and err["error"] == "lock_not_found"
    status, err, _ = _call(web, "/api/locks/not-an-asset%21")
    assert status == 400 and err["error"] == "invalid_asset"
    status, err, _ = _call(web, "/api/locks/a/b")
    assert status == 404 and err["error"] == "not_found"


def test_write_rbac(repo):
    _write_members(repo)
    srv = RepoWebServer(repo.root, port=0, actor="alice").start()
    try:
        dave = {"X-ZCWT-Actor": "dave"}
        carol = {"X-ZCWT-Actor": "carol"}
        bob = {"X-ZCWT-Actor": "bob"}

        # viewer：不能加锁、提交、发起审阅
        status, err, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {}, headers=dave)
        assert status == 403 and err["error"] == "forbidden" and "dave" in err["message"]
        status, err, _ = _post_bytes(srv, "/api/assets/paper-001/content?type=text", b"x", headers=dave)
        assert status == 403 and err["error"] == "forbidden"
        status, err, _ = _send_json(srv, "POST", "/api/reviews", {"asset": "paper-001"}, headers=dave)
        assert status == 403 and err["error"] == "forbidden"

        # contributor：可加锁、提交、发起审阅与评论，不能给结论
        status, data, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {"reason": "修订"}, headers=carol)
        assert status == 200 and data["lock"]["owner"] == "carol"
        status, data, _ = _post_bytes(srv, "/api/assets/paper-001/content?type=text", b"# v2\n", headers=carol)
        assert status == 201 and data["commit"]["message"] == "提交资产 paper-001"
        status, data, _ = _send_json(
            srv, "POST", "/api/reviews", {"asset": "paper-001", "title": "修订"}, headers=carol
        )
        assert status == 201 and data["review"]["author"] == "carol"
        rid = data["review"]["id"]
        status, data, _ = _send_json(srv, "POST", f"/api/reviews/{rid}/comments", {"body": "请复核"}, headers=carol)
        assert status == 200 and len(data["review"]["comments"]) == 1
        status, err, _ = _send_json(srv, "POST", f"/api/reviews/{rid}/decisions", {"verdict": "approved"}, headers=carol)
        assert status == 403 and err["error"] == "forbidden"

        # maintainer 可以给结论
        status, data, _ = _send_json(
            srv, "POST", f"/api/reviews/{rid}/decisions", {"verdict": "approved", "note": "OK"}, headers=bob
        )
        assert status == 200 and data["review"]["status"] == "approved" and data["review"]["decided_by"] == "bob"

        # 发起人不能给自己结论（owner 也不行）
        status, data, _ = _send_json(srv, "POST", "/api/reviews", {"asset": "paper-001"}, headers={"X-ZCWT-Actor": "alice"})
        rid2 = data["review"]["id"]
        status, err, _ = _send_json(
            srv, "POST", f"/api/reviews/{rid2}/decisions", {"verdict": "rejected"}, headers={"X-ZCWT-Actor": "alice"}
        )
        assert status == 403 and err["error"] == "forbidden" and "发起人" in err["message"]

        # 解锁：持有人本人，或具备 unlock.any 的成员
        status, err, _ = _call(srv, "/api/locks/paper-001", method="DELETE", headers=dave)
        assert status == 403 and err["error"] == "forbidden"
        status, data, _ = _call(srv, "/api/locks/paper-001", method="DELETE", headers=bob)
        assert status == 200 and data["lock"]["owner"] == "carol"

        # 默认操作者（alice）提交：作者名为 alice
        status, data, _ = _post_bytes(srv, "/api/assets/paper-002/content?type=text", b"y")
        assert status == 201
        assert _git(repo.root, "log", "-1", "--format=%an", data["commit"]["sha"]) == "alice"
    finally:
        srv.stop()


# ---- 写操作：审阅 ----


def test_review_flow(web):
    status, err, _ = _send_json(web, "POST", "/api/reviews", {})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _send_json(web, "POST", "/api/reviews", {"asset": "bad id!"})
    assert status == 400 and err["error"] == "invalid_asset"
    status, err, _ = _send_json(web, "POST", "/api/reviews", {"asset": 5})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _send_json(web, "POST", "/api/reviews", {"asset": "paper-001", "title": 1})
    assert status == 400 and err["error"] == "invalid_request"

    status, data, _ = _send_json(web, "POST", "/api/reviews", {"asset": "paper-001", "title": "初稿"})
    assert status == 201
    review = data["review"]
    assert (review["id"], review["asset"], review["from"], review["to"], review["title"], review["status"]) == (
        "r-0001",
        "paper-001",
        "HEAD~1",
        "HEAD",
        "初稿",
        "open",
    )
    assert review["author"] == web.actor and review["comments"] == []

    status, data, _ = _call(web, "/api/reviews/r-0001")
    assert status == 200 and data["source"] == "local" and data["review"]["id"] == "r-0001"
    status, err, _ = _call(web, "/api/reviews/r-9999")
    assert status == 404 and err["error"] == "review_not_found"
    status, err, _ = _call(web, "/api/reviews/bad%20id")
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _call(web, "/api/reviews/r-0001/bogus")
    assert status == 404 and err["error"] == "not_found"

    status, data, _ = _send_json(web, "POST", "/api/reviews/r-0001/comments", {"body": "看过了"})
    assert status == 200
    assert [(c["author"], c["body"]) for c in data["review"]["comments"]] == [(web.actor, "看过了")]
    status, err, _ = _send_json(web, "POST", "/api/reviews/r-0001/comments", {"body": "  "})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _send_json(web, "POST", "/api/reviews/r-0001/comments", {"body": 1})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _send_json(web, "POST", "/api/reviews/r-9999/comments", {"body": "x"})
    assert status == 404 and err["error"] == "review_not_found"

    status, err, _ = _send_json(web, "POST", "/api/reviews/r-0001/decisions", {"verdict": "maybe"})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _send_json(web, "POST", "/api/reviews/r-0001/decisions", {"verdict": "approved", "note": 1})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _send_json(web, "POST", "/api/reviews/r-9999/decisions", {"verdict": "approved"})
    assert status == 404 and err["error"] == "review_not_found"
    status, data, _ = _send_json(web, "POST", "/api/reviews/r-0001/decisions", {"verdict": "approved", "note": "可以"})
    assert status == 200
    assert (data["review"]["status"], data["review"]["decided_by"], data["review"]["decision_note"]) == (
        "approved",
        web.actor,
        "可以",
    )

    # 已结束：不能评论、不能再给结论
    status, err, _ = _send_json(web, "POST", "/api/reviews/r-0001/comments", {"body": "再评"})
    assert status == 409 and err["error"] == "review_conflict"
    status, err, _ = _send_json(web, "POST", "/api/reviews/r-0001/decisions", {"verdict": "rejected"})
    assert status == 409 and err["error"] == "review_conflict"
    status, data, _ = _call(web, "/api/reviews?status=approved")
    assert [item["id"] for item in data["reviews"]] == ["r-0001"]


# ---- 写操作：提交内容与配方 ----


def test_commit_content(web, repo):
    new = "# 新论文\n\n内容。\n".encode("utf-8")
    message = urllib.parse.quote("新增论文")
    status, data, _ = _post_bytes(web, f"/api/assets/paper-002/content?type=text&message={message}", new)
    assert status == 201
    assert data["asset"] == "paper-002" and data["kind"] == "content" and data["type"] == "text"
    assert data["size"] == len(new) and data["oid"] == "sha256:" + hashlib.sha256(new).hexdigest()
    assert data["commit"]["message"] == "新增论文" and data["commit"]["sha"] == repo.head()
    assert "paper-002" in repo.assets()

    status, detail, _ = _call(web, "/api/assets/paper-002")
    assert status == 200 and detail["type"] == "text" and detail["pointer"]["size"] == len(new)
    assert detail["meta"]["facets"] == ["text"]
    status, verified, _ = _call(web, "/api/assets/paper-002/verify")
    assert status == 200 and verified["ok"] is True
    status, log, _ = _call(web, "/api/assets/paper-002/log")
    assert [c["message"] for c in log["commits"]] == ["新增论文"]
    status, body, _ = _raw(web, "GET", "/api/assets/paper-002/content")
    assert status == 200 and body == new

    # 更新已有资产：新版本入历史，diff 有变化
    status, data, _ = _post_bytes(web, "/api/assets/paper-001/content?type=text", b"# title\n\nbody\n")
    assert status == 201 and data["commit"]["message"] == "提交资产 paper-001"
    status, diff, _ = _call(web, "/api/assets/paper-001/diff")
    assert status == 200 and diff["diff"]["summary"]["total"] >= 1

    # 没有变化 → 409
    status, err, _ = _post_bytes(web, "/api/assets/paper-001/content?type=text", b"# title\n\nbody\n")
    assert status == 409 and err["error"] == "no_changes"

    # 参数与错误
    status, err, _ = _post_bytes(web, "/api/assets/paper-003/content", b"x")
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _post_bytes(web, "/api/assets/paper-003/content?type=nope", b"x")
    assert status == 422 and err["error"] == "invalid_type" and "未知类型" in err["message"]
    status, err, _ = _post_bytes(web, "/api/assets/bad%20id/content?type=text", b"x")
    assert status == 400 and err["error"] == "invalid_asset"

    # 被他人锁定 → 409，且不产生提交
    repo.locks_store.acquire("data-001", "someone-else", "占位")
    head_before = repo.head()
    status, err, _ = _post_bytes(web, "/api/assets/data-001/content?type=binary", b"\x00\x01")
    assert status == 409 and err["error"] == "locked" and "someone-else" in err["message"]
    assert repo.head() == head_before


def test_upload_limit(repo):
    with pytest.raises(ValueError):
        RepoWebServer(repo.root, port=0, max_upload_bytes=0)
    srv = RepoWebServer(repo.root, port=0, max_upload_bytes=1024).start()
    try:
        status, data, _ = _post_bytes(srv, "/api/assets/big-001/content?type=binary", b"x" * 1024)
        assert status == 201 and data["size"] == 1024
        status, err, _ = _post_bytes(srv, "/api/assets/big-002/content?type=binary", b"x" * 1025)
        assert status == 413 and err["error"] == "too_large"
        assert "big-002" not in repo.assets()
    finally:
        srv.stop()


def test_commit_recipe(web, repo, monkeypatch):
    recipe = cylinder_ir(radius=15, height=30, asset_id="cyl-002")
    status, data, _ = _send_json(web, "POST", "/api/assets/cyl-002/recipe", {"recipe": recipe, "message": "新增圆柱"})
    assert status == 201
    assert data["kind"] == "recipe" and data["type"] is None
    assert data["commit"]["message"] == "新增圆柱" and data["commit"]["sha"] == repo.head()
    assert data["rebuild_hash"].startswith("sha256:") and data["oid"] == data["rebuild_hash"]
    status, detail, _ = _call(web, "/api/assets/cyl-002")
    assert detail["kind"] == "recipe" and detail["recipe"]["nodes"][0]["params"]["radius"] == 15
    status, verified, _ = _call(web, "/api/assets/cyl-002/verify")
    assert verified["ok"] is True

    # 请求体校验
    status, err, _ = _send_json(web, "POST", "/api/assets/cyl-002/recipe", {"recipe": [1]})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _send_json(web, "POST", "/api/assets/cyl-002/recipe", {"recipe": recipe, "message": 1})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _exchange(
        web, "POST", "/api/assets/cyl-002/recipe", body=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert status == 400 and err["error"] == "invalid_json"
    status, err, _ = _send_json(web, "POST", "/api/assets/cyl-002/recipe", {"recipe": {"nodes": []}})
    assert status == 422 and err["error"] == "validation_error"

    # 重放未完成（带 refs 的节点演示内核不重绑定）→ 422，不产生提交
    unresolved = cylinder_ir(radius=10, height=20, asset_id="cyl-003")
    unresolved["nodes"][1]["refs"] = {"hint": "n1"}
    status, err, _ = _send_json(web, "POST", "/api/assets/cyl-003/recipe", {"recipe": unresolved})
    assert status == 422 and err["error"] == "replay_error" and "cyl-003" not in repo.assets()

    # 内核无法确定 → 422
    def boom(*args, **kwargs):
        raise KernelRegistryError("找不到可用内核")

    monkeypatch.setattr("zcwt.core.web.kernel_for", boom)
    status, err, _ = _send_json(
        web, "POST", "/api/assets/cyl-004/recipe", {"recipe": cylinder_ir(10, 20, asset_id="cyl-004")}
    )
    assert status == 422 and err["error"] == "kernel_error" and "cyl-004" not in repo.assets()


# ---- 写操作：合并 ----


def test_merge_via_api(web, repo):
    # 相同版本：无需合并
    status, data, _ = _send_json(web, "POST", "/api/assets/paper-001/merge", {"theirs": "HEAD"})
    assert status == 200
    assert (data["merged"], data["strategy"], data["commit"]) == (False, "identical", None)
    assert data["ours"] == "HEAD" and data["theirs"] == "HEAD"

    # 快进：ours 等于基线，直接采纳 theirs
    _git(repo.root, "checkout", "-q", "-b", "side")
    Repo(repo.root, actor="alice").commit_content("paper-001", b"# v2\n\nside\n", "text", "side: v2")
    _git(repo.root, "checkout", "-q", "-")
    status, data, _ = _send_json(web, "POST", "/api/assets/paper-001/merge", {"theirs": "side", "message": "合并 side"})
    assert status == 200
    assert (data["merged"], data["strategy"]) == (True, "fast-forward")
    assert data["commit"]["message"] == "合并 side" and data["commit"]["sha"] == repo.head()
    assert repo.read_snapshot("paper-001") == b"# v2\n\nside\n"

    # 冲突：两边改同一行 → 409 + conflicts，不产生提交
    _git(repo.root, "checkout", "-q", "-b", "conflict")
    Repo(repo.root, actor="alice").commit_content("paper-001", b"# v2\n\ntheirs\n", "text", "conflict: theirs")
    _git(repo.root, "checkout", "-q", "-")
    Repo(repo.root, actor="alice").commit_content("paper-001", b"# v2\n\nours\n", "text", "ours")
    head_main = repo.head()
    status, err, _ = _send_json(web, "POST", "/api/assets/paper-001/merge", {"theirs": "conflict"})
    assert status == 409 and err["error"] == "merge_conflict"
    assert isinstance(err["conflicts"], list) and err["conflicts"]
    assert repo.head() == head_main

    # 参数与错误
    status, err, _ = _send_json(web, "POST", "/api/assets/paper-001/merge", {})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _send_json(web, "POST", "/api/assets/paper-001/merge", {"theirs": "no-such-rev"})
    assert status == 400 and err["error"] == "unknown_rev"
    status, err, _ = _send_json(web, "POST", "/api/assets/paper-001/merge", {"theirs": "HEAD", "base": 1})
    assert status == 400 and err["error"] == "invalid_request"
    status, err, _ = _send_json(web, "POST", "/api/assets/ghost-001/merge", {"theirs": "HEAD"})
    assert status == 404 and err["error"] == "asset_not_found"

    # lock 策略（binary）：须由锁持有人合并
    _git(repo.root, "checkout", "-q", "-b", "bin")
    Repo(repo.root, actor="alice").commit_content("data-001", b"theirs-bytes", "binary", "bin: 新数据")
    _git(repo.root, "checkout", "-q", "-")
    Repo(repo.root, actor="alice").commit_content("data-001", DATA + b"!", "binary", "ours: 改数据")
    status, err, _ = _send_json(web, "POST", "/api/assets/data-001/merge", {"theirs": "bin"})
    assert status == 409 and err["error"] == "merge_error" and "锁持有人" in err["message"]
    status, data, _ = _send_json(web, "PUT", "/api/locks/data-001", {})
    assert status == 200 and data["lock"]["owner"] == web.actor
    status, data, _ = _send_json(web, "POST", "/api/assets/data-001/merge", {"theirs": "bin"})
    assert status == 200 and (data["merged"], data["strategy"]) == (True, "lock")
    assert repo.read_snapshot("data-001") == b"theirs-bytes"
    status, data, _ = _call(web, "/api/locks/data-001", method="DELETE")
    assert status == 200


# ---- 写操作：操作者、协调服务 ----


def test_actor_header(repo):
    srv = RepoWebServer(repo.root, port=0, actor="alice").start()
    try:
        status, info, _ = _call(srv, "/api/repo")
        assert info["default_actor"] == "alice"

        # 缺省操作者
        status, data, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {"reason": "a"})
        assert status == 200 and data["lock"]["owner"] == "alice" and data["actor"] == "alice"

        # 请求头覆盖操作者：提交作者名随之变化
        status, data, _ = _post_bytes(
            srv, "/api/assets/paper-002/content?type=text", b"x", headers={"X-ZCWT-Actor": "bob"}
        )
        assert status == 201
        assert _git(repo.root, "log", "-1", "--format=%an", data["commit"]["sha"]) == "bob"

        # 加锁归属请求头操作者（首尾空白忽略）
        status, data, _ = _send_json(srv, "PUT", "/api/locks/cyl-001", {}, headers={"X-ZCWT-Actor": " bob "})
        assert status == 200 and data["lock"]["owner"] == "bob"

        # 不合法操作者
        status, err, _ = _send_json(srv, "PUT", "/api/locks/cyl-002", {}, headers={"X-ZCWT-Actor": "x" * 129})
        assert status == 400 and err["error"] == "invalid_actor"
    finally:
        srv.stop()


def test_coord_writes(workdir, repo):
    coord = CasHttpServer(workdir / "remote", port=0).start()
    server = None
    try:
        server = RepoWebServer(repo.root, port=0, coord=coord.url, actor="bob").start()

        status, data, _ = _send_json(server, "PUT", "/api/locks/paper-001", {"reason": "跨机"})
        assert status == 200 and data["lock"]["owner"] == "bob"
        status, data, _ = _call(server, "/api/locks")
        assert data["source"] == "remote" and [(l["asset"], l["owner"]) for l in data["locks"]] == [
            ("paper-001", "bob")
        ]
        status, data, _ = _call(server, "/api/locks/paper-001")
        assert status == 200 and data["source"] == "remote" and data["lock"]["owner"] == "bob"

        status, data, _ = _send_json(server, "POST", "/api/reviews", {"asset": "paper-001", "title": "跨机审阅"})
        assert status == 201 and data["review"]["author"] == "bob"
        rid = data["review"]["id"]
        status, data, _ = _send_json(server, "POST", f"/api/reviews/{rid}/comments", {"body": "看看"})
        assert status == 200 and data["review"]["comments"][0]["author"] == "bob"
        status, data, _ = _send_json(server, "POST", f"/api/reviews/{rid}/decisions", {"verdict": "approved"})
        assert status == 200 and data["review"]["status"] == "approved"
        status, data, _ = _call(server, f"/api/reviews/{rid}")
        assert status == 200 and data["source"] == "remote" and data["review"]["status"] == "approved"

        # 协调服务停掉：写操作与单条查询 502；列表仍降级 200
        coord.stop()
        status, err, _ = _send_json(server, "PUT", "/api/locks/cyl-001", {})
        assert status == 502 and err["error"] == "coord_error" and "无法连接协调服务" in err["message"]
        status, err, _ = _call(server, "/api/locks/paper-001")
        assert status == 502 and err["error"] == "coord_error"
        status, err, _ = _call(server, f"/api/reviews/{rid}")
        assert status == 502 and err["error"] == "coord_error"
        status, data, _ = _call(server, "/api/locks")
        assert status == 200 and data["error"]
    finally:
        if server is not None:
            server.stop()
        coord.stop()


# ---- 写令牌鉴权 ----


def test_write_token_auth(repo):
    # 读令牌 + 独立写令牌
    srv = RepoWebServer(repo.root, port=0, token="read", write_token="write").start()
    try:
        status, err, _ = _call(srv, "/api/repo")
        assert status == 401 and err["error"] == "unauthorized"

        read_h = {"Authorization": "Bearer read"}
        write_h = {"Authorization": "Bearer write"}
        status, info, _ = _call(srv, "/api/repo", headers=read_h)
        assert status == 200
        assert (info["token_required"], info["write_token_required"], info["separate_write_token"]) == (
            True,
            True,
            True,
        )
        # 写令牌也能读
        status, _, _ = _call(srv, "/api/repo", headers=write_h)
        assert status == 200

        # 读令牌不能写
        status, err, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {}, headers=read_h)
        assert status == 401 and err["error"] == "write_unauthorized"
        status, err, hdrs = _send_json(srv, "POST", "/api/assets/paper-001/content?type=text", None, headers=read_h)
        assert status == 401 and err["error"] == "write_unauthorized"
        assert hdrs.get("WWW-Authenticate") == "Bearer"

        # 写令牌可写
        status, data, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {"reason": "r"}, headers=write_h)
        assert status == 200 and data["lock"]["owner"] == srv.actor
        status, data, _ = _post_bytes(srv, "/api/assets/paper-001/content?type=text", b"x", headers=write_h)
        assert status == 201

        # 没带令牌
        status, err, _ = _send_json(srv, "PUT", "/api/locks/cyl-001", {})
        assert status == 401 and err["error"] == "unauthorized"
    finally:
        srv.stop()

    # 只设读令牌：写操作沿用读令牌
    srv = RepoWebServer(repo.root, port=0, token="s3cret").start()
    try:
        status, err, _ = _send_json(srv, "PUT", "/api/locks/cyl-001", {})
        assert status == 401 and err["error"] == "unauthorized"
        status, data, _ = _send_json(
            srv, "PUT", "/api/locks/cyl-001", {}, headers={"Authorization": "Bearer s3cret"}
        )
        assert status == 200
        status, info, _ = _call(srv, "/api/repo", headers={"Authorization": "Bearer s3cret"})
        assert info["write_token_required"] is True and info["separate_write_token"] is False
    finally:
        srv.stop()

    # 只设写令牌：读写都要它
    srv = RepoWebServer(repo.root, port=0, write_token="wonly").start()
    try:
        status, _, _ = _raw(srv, "GET", "/api/repo")
        assert status == 401
        status, info, _ = _call(srv, "/api/repo", headers={"Authorization": "Bearer wonly"})
        assert status == 200 and info["token_required"] is False and info["write_token_required"] is True
        status, _, _ = _send_json(srv, "PUT", "/api/locks/cyl-001", {})
        assert status == 401
        status, data, _ = _send_json(srv, "PUT", "/api/locks/cyl-001", {}, headers={"Authorization": "Bearer wonly"})
        assert status == 200
    finally:
        srv.stop()


# ---- 每用户登录（令牌绑定操作者） ----


def _login_users(repo):
    """建立成员策略与每用户令牌：alice owner、bob maintainer、carol contributor、dave viewer。"""
    _write_members(repo)
    store = UserStore.default(repo.root)
    return store, {name: store.add(name) for name in ("alice", "bob", "carol", "dave")}


def _auth(token: str, actor: str | None = None) -> dict[str, str]:
    headers = {"Authorization": "Bearer " + token}
    if actor is not None:
        headers["X-ZCWT-Actor"] = actor
    return headers


def test_user_login_auth(repo):
    store, tokens = _login_users(repo)
    srv = RepoWebServer(repo.root, port=0, users=store).start()
    try:
        # /api/auth 免鉴权，只说明鉴权模式
        status, auth, _ = _call(srv, "/api/auth")
        assert status == 200
        assert auth == {
            "auth_required": True,
            "token_required": False,
            "write_token_required": True,
            "separate_write_token": False,
            "user_tokens": True,
            "default_actor": srv.actor,
        }

        # 没带 / 带错令牌 → 401
        status, err, headers = _call(srv, "/api/repo")
        assert status == 401 and err["error"] == "unauthorized"
        assert headers.get("WWW-Authenticate") == "Bearer"
        status, err, _ = _call(srv, "/api/me", headers=_auth("nope"))
        assert status == 401 and err["error"] == "unauthorized"
        status, err, _ = _call(srv, "/api/repo", headers=_auth(tokens["alice"] + "x"))
        assert status == 401 and err["error"] == "unauthorized"
        status, err, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {})
        assert status == 401 and err["error"] == "unauthorized"

        # /api/me：身份即令牌绑定的用户，角色与权限来自 members.json
        status, me, _ = _call(srv, "/api/me", headers=_auth(tokens["alice"]))
        assert status == 200
        assert (me["actor"], me["kind"], me["role"], me["single_user"]) == ("alice", "user", "owner", False)
        assert me["can_write"] is True
        assert set(me["permissions"]) == {
            "read",
            "commit",
            "lock",
            "unlock.any",
            "review.open",
            "review.comment",
            "review.decide",
            "admin",
        }
        status, me, _ = _call(srv, "/api/me", headers=_auth(tokens["dave"]))
        assert (me["actor"], me["role"], me["can_write"], me["permissions"]) == ("dave", "viewer", False, ["read"])
        status, me, _ = _call(srv, "/api/me", headers=_auth(tokens["carol"]))
        assert me["role"] == "contributor" and me["can_write"] is True and "review.decide" not in me["permissions"]

        status, info, _ = _call(srv, "/api/repo", headers=_auth(tokens["alice"]))
        assert status == 200 and info["user_tokens"] is True and info["auth_required"] is True
        assert info["token_required"] is False and info["write_token_required"] is True

        # 读：viewer 也能读
        status, data, _ = _call(srv, "/api/assets", headers=_auth(tokens["dave"]))
        assert status == 200 and len(data["assets"]) == 3

        # 写：操作者由令牌决定（不是默认操作者），锁持有人 = 令牌主人
        status, data, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {"reason": "改稿"}, headers=_auth(tokens["bob"]))
        assert status == 200 and data["actor"] == "bob" and data["lock"]["owner"] == "bob"

        # 越权：viewer 不能加锁、不能提交
        status, err, _ = _send_json(srv, "PUT", "/api/locks/cyl-001", {}, headers=_auth(tokens["dave"]))
        assert status == 403 and err["error"] == "forbidden"
        status, err, _ = _post_bytes(srv, "/api/assets/paper-001/content?type=text", b"x", headers=_auth(tokens["dave"]))
        assert status == 403 and err["error"] == "forbidden"

        # 令牌与操作者绑定：冒充别人 → 403 actor_mismatch；与令牌一致则放行
        status, err, _ = _send_json(
            srv, "PUT", "/api/locks/cyl-001", {}, headers=_auth(tokens["alice"], "bob")
        )
        assert status == 403 and err["error"] == "actor_mismatch"
        assert "alice" in err["message"] and "bob" in err["message"]
        status, data, _ = _send_json(
            srv, "PUT", "/api/locks/cyl-001", {}, headers=_auth(tokens["alice"], "alice")
        )
        assert status == 200 and data["actor"] == "alice" and data["lock"]["owner"] == "alice"
        # 解锁：maintainer 可解他人的锁
        status, data, _ = _send_json(srv, "DELETE", "/api/locks/cyl-001", headers=_auth(tokens["bob"]))
        assert status == 200 and data["actor"] == "bob" and data["lock"]["owner"] == "alice"

        # 提交作者是令牌绑定的用户
        status, data, _ = _post_bytes(
            srv, "/api/assets/paper-002/content?type=text&message=carol-draft", b"# x\n", headers=_auth(tokens["carol"])
        )
        assert status == 201 and data["asset"] == "paper-002"
        assert _git(repo.root, "log", "-1", "--format=%an") == "carol"
        assert _git(repo.root, "log", "-1", "--format=%ae") == "carol@zcwt.local"

        # 审阅：发起人 / 评论人 / 结论人都取令牌主人
        status, data, _ = _send_json(srv, "POST", "/api/reviews", {"asset": "paper-002", "title": "初稿"}, headers=_auth(tokens["alice"]))
        assert status == 201 and data["review"]["author"] == "alice"
        rid = data["review"]["id"]
        status, data, _ = _send_json(srv, "POST", f"/api/reviews/{rid}/comments", {"body": "看过了"}, headers=_auth(tokens["carol"]))
        assert status == 200 and data["review"]["comments"][0]["author"] == "carol"
        status, data, _ = _send_json(srv, "POST", f"/api/reviews/{rid}/decisions", {"verdict": "approved"}, headers=_auth(tokens["bob"]))
        assert status == 200 and data["review"]["status"] == "approved" and data["review"]["decided_by"] == "bob"
        # 冒充发起人会给别人署名：bob 令牌带 X-ZCWT-Actor alice → 拒绝
        status, err, _ = _send_json(
            srv, "POST", f"/api/reviews/{rid}/comments", {"body": "x"}, headers=_auth(tokens["bob"], "alice")
        )
        assert status == 403 and err["error"] == "actor_mismatch"
    finally:
        srv.stop()


def test_user_login_shared_tokens_and_reload(repo):
    store, tokens = _login_users(repo)
    srv = RepoWebServer(repo.root, port=0, token="read", write_token="write", users=store, actor="bob").start()
    try:
        read_h = _auth("read")
        write_h = _auth("write")

        # 共享读令牌：可读，但设了独立写令牌时不能写
        status, info, _ = _call(srv, "/api/repo", headers=read_h)
        assert status == 200 and info["user_tokens"] is True and info["separate_write_token"] is True
        status, me, _ = _call(srv, "/api/me", headers=read_h)
        assert status == 200 and (me["actor"], me["kind"], me["role"]) == ("bob", "shared", "maintainer")
        assert me["can_write"] is False and "commit" in me["permissions"]
        status, err, _ = _send_json(srv, "PUT", "/api/locks/cyl-001", {}, headers=read_h)
        assert status == 401 and err["error"] == "write_unauthorized"

        # 共享写令牌：可读可写，操作者取 X-ZCWT-Actor / 默认操作者（旧行为）
        status, me, _ = _call(srv, "/api/me", headers=write_h)
        assert status == 200 and (me["actor"], me["kind"], me["can_write"]) == ("bob", "shared", True)
        status, data, _ = _send_json(srv, "PUT", "/api/locks/cyl-001", {}, headers=_auth("write", "carol"))
        assert status == 200 and data["lock"]["owner"] == "carol"
        status, data, _ = _send_json(srv, "DELETE", "/api/locks/cyl-001", headers=write_h)
        assert status == 200 and data["actor"] == "bob" and data["lock"]["owner"] == "carol"

        # 用户令牌与共享令牌并存：alice 令牌直接写，所有权归 alice
        status, data, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {}, headers=_auth(tokens["alice"]))
        assert status == 200 and data["lock"]["owner"] == "alice"
        status, _, _ = _send_json(srv, "DELETE", "/api/locks/paper-001", headers=write_h)

        # 热重载：另一个实例增删用户 / 轮换令牌，服务无需重启即生效
        other = UserStore(store.path)
        erin_token = other.add("erin")  # 不在 members.json → 未登记，按 viewer 只读
        time.sleep(0.01)
        status, me, _ = _call(srv, "/api/me", headers=_auth(erin_token))
        assert status == 200 and (me["actor"], me["role"], me["can_write"]) == ("erin", None, False)
        other.rotate("erin", "r" * 20)
        time.sleep(0.01)
        status, _, _ = _call(srv, "/api/me", headers=_auth(erin_token))
        assert status == 401
        status, me, _ = _call(srv, "/api/me", headers=_auth("r" * 20))
        assert status == 200 and me["actor"] == "erin"
        other.remove("erin")
        time.sleep(0.01)
        status, _, _ = _call(srv, "/api/me", headers=_auth("r" * 20))
        assert status == 401
        # 已有用户的令牌不受影响
        status, me, _ = _call(srv, "/api/me", headers=_auth(tokens["alice"]))
        assert status == 200 and me["actor"] == "alice"
    finally:
        srv.stop()


def test_user_login_server_setup(repo, workdir):
    # 未配 users 且默认位置没有文件：不鉴权，/api/me 为 open 模式
    srv = RepoWebServer(repo.root, port=0).start()
    try:
        status, auth, _ = _call(srv, "/api/auth")
        assert status == 200 and auth["auth_required"] is False and auth["user_tokens"] is False
        status, me, _ = _call(srv, "/api/me")
        assert status == 200 and (me["kind"], me["actor"], me["role"]) == ("open", srv.actor, None)
        assert me["single_user"] is True and me["can_write"] is True
        assert me["permissions"] == [
            "read",
            "commit",
            "lock",
            "unlock.any",
            "review.open",
            "review.comment",
            "review.decide",
            "admin",
        ]
        # 未鉴权时操作者仍取 X-ZCWT-Actor；不合法 → 400
        status, me, _ = _call(srv, "/api/me", headers={"X-ZCWT-Actor": "dave"})
        assert status == 200 and me["actor"] == "dave" and me["single_user"] is True
        status, err, _ = _call(srv, "/api/me", headers={"X-ZCWT-Actor": "a" * 129})
        assert status == 400 and err["error"] == "invalid_actor"
    finally:
        srv.stop()

    # 有 members.json 时 open 模式按角色给权限：viewer 只读
    _write_members(repo)
    srv = RepoWebServer(repo.root, port=0).start()
    try:
        status, me, _ = _call(srv, "/api/me", headers={"X-ZCWT-Actor": "dave"})
        assert status == 200 and (me["actor"], me["role"], me["permissions"], me["can_write"]) == (
            "dave",
            "viewer",
            ["read"],
            False,
        )
        status, me, _ = _call(srv, "/api/me")
        assert status == 200 and me["role"] is None and me["permissions"] == ["read"] and me["can_write"] is False
    finally:
        srv.stop()

    # 默认位置（.zcwt/users.json）出现后自动启用每用户登录
    store = UserStore.default(repo.root)
    token = store.add("alice")
    srv = RepoWebServer(repo.root, port=0).start()
    try:
        status, auth, _ = _call(srv, "/api/auth")
        assert status == 200 and auth["user_tokens"] is True and auth["auth_required"] is True
        status, err, _ = _call(srv, "/api/repo")
        assert status == 401 and err["error"] == "unauthorized"
        status, info, _ = _call(srv, "/api/repo", headers=_auth(token))
        assert status == 200 and info["user_tokens"] is True
    finally:
        srv.stop()

    # 显式传入空的 UserStore：启用且全部 401，添加用户后立即可用
    empty = UserStore(workdir / "empty-users.json")
    srv = RepoWebServer(repo.root, port=0, users=empty).start()
    try:
        status, err, _ = _call(srv, "/api/repo")
        assert status == 401
        fresh = empty.add("bob")
        status, me, _ = _call(srv, "/api/me", headers=_auth(fresh))
        assert status == 200 and me["actor"] == "bob"
    finally:
        srv.stop()

    # 显式路径不存在 / 内容不合法 → 启动失败
    with pytest.raises(ValueError):
        RepoWebServer(repo.root, port=0, users=workdir / "missing-users.json")
    bad = workdir / "bad-users.json"
    bad.write_text("{oops", encoding="utf-8")
    with pytest.raises(UserStoreError):
        RepoWebServer(repo.root, port=0, users=bad)


def test_cli_serve_users(repo, workdir):
    # 默认位置 .zcwt/users.json 存在时无需 --users
    store = UserStore.default(repo.root)
    alice = store.add("alice")
    proc, url = _spawn_serve("-C", str(repo.root), "serve", "--port", "0")
    try:
        status, err = _get_json(url + "/api/repo")
        assert status == 401 and err["error"] == "unauthorized"
        status, auth = _get_json(url + "/api/auth")
        assert status == 200 and auth["user_tokens"] is True
        status, info = _get_json(url + "/api/repo", headers={"Authorization": "Bearer " + alice})
        assert status == 200 and info["user_tokens"] is True
        status, me = _get_json(url + "/api/me", headers={"Authorization": "Bearer " + alice})
        assert status == 200 and me["actor"] == "alice" and me["kind"] == "user"
    finally:
        _stop(proc)

    # --users 指定别的令牌文件
    custom = UserStore(workdir / "custom-users.json")
    bob = custom.add("bob")
    proc, url = _spawn_serve("-C", str(repo.root), "serve", "--port", "0", "--users", str(custom.path))
    try:
        status, err = _get_json(url + "/api/repo", headers={"Authorization": "Bearer " + alice})
        assert status == 401 and err["error"] == "unauthorized"
        status, me = _get_json(url + "/api/me", headers={"Authorization": "Bearer " + bob})
        assert status == 200 and me["actor"] == "bob"
    finally:
        _stop(proc)


# ---- 预览：内联内容 MIME 与文本预览 ----


def test_sniff_mime():
    from zcwt.core.web import _sniff_mime

    assert _sniff_mime(b"\x89PNG\r\n\x1a\n" + b"\x00" * 8) == "image/png"
    assert _sniff_mime(b"\xff\xd8\xff\xe0" + b"\x00" * 8) == "image/jpeg"
    assert _sniff_mime(b"GIF87a" + b"\x00" * 8) == "image/gif"
    assert _sniff_mime(b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 8) == "image/webp"
    assert _sniff_mime(b"RIFF\x10\x00\x00\x00WAVE" + b"\x00" * 8) == "audio/wav"
    assert _sniff_mime(b"BM" + b"\x10\x00\x00\x00\x00\x00\x00\x00" + b"\x00" * 16) == "image/bmp"
    assert _sniff_mime(b"OggS" + b"\x00" * 8) == "audio/ogg"
    assert _sniff_mime(b"fLaC" + b"\x00" * 8) == "audio/flac"
    assert _sniff_mime(b"ID3\x04" + b"\x00" * 8) == "audio/mpeg"
    assert _sniff_mime(b"\xff\xfb\x90\x00") == "audio/mpeg"
    assert _sniff_mime(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 8) == "video/mp4"
    assert _sniff_mime(b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 8) == "audio/mp4"
    assert _sniff_mime(b"\x1a\x45\xdf\xa3" + b"\x00" * 8) == "video/webm"
    assert (
        _sniff_mime(b'<?xml version="1.0"?>\n<svg xmlns="http://www.w3.org/2000/svg"></svg>') == "image/svg+xml"
    )
    assert _sniff_mime(b"  <!-- c -->\n<svg viewBox='0 0 1 1'></svg>") == "image/svg+xml"
    assert _sniff_mime(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n") == "application/pdf"
    assert _sniff_mime(b"%PDF-1.4") == "application/pdf"
    # 识别不了：空内容、纯文本、只是恰好以 BM 开头、HTML、只有 %PDF 没有连字符
    assert _sniff_mime(b"") is None
    assert _sniff_mime(PAPER) is None
    assert _sniff_mime(b"BMW is a car brand, not a bitmap") is None
    assert _sniff_mime(b"<html><body>no svg</body></html>") is None
    assert _sniff_mime(b"%PDF without hyphen") is None
    assert _sniff_mime(b"see %PDF-1.4 inside text") is None


def test_content_inline_mime(repo, web):
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"></svg>'
    pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
    repo.commit_content("img-001", png, "image", "feat: png")
    repo.commit_content("img-002", svg, "image", "feat: svg")
    repo.commit_content("pdf-001", pdf, "binary", "feat: pdf")

    # 默认仍是附件下载，不带 CSP
    status, body, headers = _raw(web, "GET", "/api/assets/img-001/content")
    assert status == 200 and body == png
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Disposition"] == 'attachment; filename="img-001"'
    assert "Content-Security-Policy" not in headers

    # inline=1：按魔数识别 MIME，内联返回并加 CSP sandbox
    oid = repo.read_pointer("img-001")["oid"].removeprefix("sha256:")
    for flag in ("1", "true", "yes"):
        status, body, headers = _raw(web, "GET", f"/api/assets/img-001/content?inline={flag}")
        assert status == 200 and body == png
        assert headers["Content-Type"] == "image/png"
        assert headers["Content-Disposition"] == 'inline; filename="img-001"'
        assert headers["Content-Security-Policy"] == "sandbox; default-src 'none'"
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert headers["X-ZCWT-Oid"] == oid
    status, body, headers = _raw(web, "GET", "/api/assets/img-002/content?inline=1")
    assert status == 200 and headers["Content-Type"] == "image/svg+xml"
    # PDF 同样内联（sandbox 策略；默认下载时仍按附件）
    status, body, headers = _raw(web, "GET", "/api/assets/pdf-001/content?inline=1")
    assert status == 200 and body == pdf
    assert headers["Content-Type"] == "application/pdf"
    assert headers["Content-Disposition"] == 'inline; filename="pdf-001"'
    assert headers["Content-Security-Policy"] == "sandbox; default-src 'none'"
    status, body, headers = _raw(web, "GET", "/api/assets/pdf-001/content")
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Disposition"] == 'attachment; filename="pdf-001"'
    assert "Content-Security-Policy" not in headers

    # 文本、二进制、配方资产即使 inline=1 也按附件返回（不把任意内容当文档内联渲染）
    for asset in ("paper-001", "data-001", "cyl-001"):
        status, body, headers = _raw(web, "GET", f"/api/assets/{asset}/content?inline=1")
        assert status == 200, asset
        assert headers["Content-Type"] == "application/octet-stream", asset
        assert headers["Content-Disposition"].startswith("attachment;"), asset
        assert "Content-Security-Policy" not in headers, asset

    # inline=0 等同不内联；HEAD 同样带 MIME 但不写响应体
    status, _, headers = _raw(web, "GET", "/api/assets/img-001/content?inline=0")
    assert headers["Content-Type"] == "application/octet-stream"
    status, body, headers = _raw(web, "HEAD", "/api/assets/img-001/content?inline=1")
    assert status == 200 and body == b"" and headers["Content-Type"] == "image/png"
    assert int(headers["Content-Length"]) == len(png)


def test_preview_text(repo, web):
    status, data, _ = _call(web, "/api/assets/paper-001/preview")
    assert status == 200
    assert data == {
        "asset": "paper-001",
        "rev": "HEAD",
        "kind": "content",
        "type": "text",
        "size": len(PAPER),
        "preview": "text",
        "limit": 65536,
        "text": PAPER.decode("utf-8"),
        "truncated": False,
    }

    # max 按字节截断；size 仍是总大小
    status, data, _ = _call(web, "/api/assets/paper-001/preview?max=5")
    assert status == 200
    assert data["text"] == PAPER[:5].decode("utf-8") == "# 标" and data["truncated"] is True
    assert data["size"] == len(PAPER) and data["limit"] == 5

    # max 校验
    for bad in ("0", "-1", "1048577", "abc"):
        status, err, _ = _call(web, f"/api/assets/paper-001/preview?max={bad}")
        assert status == 400 and err["error"] == "invalid_request", bad

    # 多块大文本：默认只返回前 64 KiB；max 上限 1 MiB 内可取全
    big = "".join(f"line {i}\n" for i in range(20000)).encode("utf-8")
    repo.commit_content("big-001", big, "text", "feat: 大文本")
    status, data, _ = _call(web, "/api/assets/big-001/preview")
    assert status == 200 and data["size"] == len(big) and data["truncated"] is True
    assert data["text"] == big[:65536].decode("utf-8")
    status, data, _ = _call(web, "/api/assets/big-001/preview?max=1048576")
    assert status == 200 and data["text"] == big.decode("utf-8") and data["truncated"] is False

    # 非 UTF-8 字节用替换字符显示，不报错
    repo.commit_content("bad-001", b"ok\xff\xfe\n", "text", "feat: 非 UTF-8")
    status, data, _ = _call(web, "/api/assets/bad-001/preview")
    assert status == 200 and data["text"] == "ok\ufffd\ufffd\n"

    # 版本 / 未知资产
    status, err, _ = _call(web, "/api/assets/paper-001/preview?rev=HEAD~9")
    assert status == 400 and err["error"] == "unknown_rev"
    status, err, _ = _call(web, "/api/assets/ghost/preview")
    assert status == 404 and err["error"] == "asset_not_found"


def test_preview_modes(repo, web):
    repo.commit_content("img-001", b"\x89PNG\r\n\x1a\n" + b"\x00" * 16, "image", "feat: png")
    repo.commit_content("song-001", b"ID3" + b"\x00" * 16, "audio", "feat: mp3")
    repo.commit_content("clip-001", b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16, "video", "feat: mp4")
    repo.commit_content("blob-001", b"\x00\x01\x02\x03", "asset", "feat: raw")
    repo.commit_content("tbl-001", b"id,name\n1,a\n", "dataset", "feat: 表格")
    repo.commit_content("doc-001", b"# paper\n", "paper", "feat: 论文")

    for asset, mode in (("img-001", "image"), ("song-001", "audio"), ("clip-001", "video"), ("blob-001", "none")):
        status, data, _ = _call(web, f"/api/assets/{asset}/preview")
        assert status == 200 and data["preview"] == mode and data["text"] is None, asset
        assert data["truncated"] is False, asset

    # 数据集（dataset facet）与论文（继承 text facet）按文本预览
    status, data, _ = _call(web, "/api/assets/tbl-001/preview")
    assert data["type"] == "dataset" and data["preview"] == "text" and data["text"] == "id,name\n1,a\n"
    status, data, _ = _call(web, "/api/assets/doc-001/preview")
    assert data["type"] == "paper" and data["preview"] == "text" and data["text"] == "# paper\n"

    # 配方资产：无文本，size 取指针
    status, data, _ = _call(web, "/api/assets/cyl-001/preview")
    assert status == 200 and data["kind"] == "recipe" and data["type"] is None
    assert data["preview"] == "none" and data["text"] is None
    assert data["size"] == int(repo.read_pointer("cyl-001")["size"])

    # 长方体配方（sketch.rectangle + feature.extrude）同样可提交、可重放，/preview 仍为 recipe / none
    repo.commit_asset("box-001", box_ir(40, 24, 16), CylinderKernel(), "feat: 长方体")
    status, data, _ = _call(web, "/api/assets/box-001/preview")
    assert status == 200 and data["kind"] == "recipe" and data["preview"] == "none"
    status, detail, _ = _call(web, "/api/assets/box-001")
    assert status == 200 and detail["recipe"] == repo.read_recipe("box-001")
    assert [n["op"] for n in detail["recipe"]["nodes"]] == ["sketch.rectangle", "feature.extrude"]

    # 旋转体配方（单草图 + feature.revolve）：球 / 圆环 / 圆管同样可提交、可重放，/preview 仍为 recipe / none
    for asset, recipe in (
        ("sphere-001", sphere_ir(10)),
        ("torus-001", torus_ir(20, 5)),
        ("tube-001", tube_ir(10, 6, 20)),
    ):
        repo.commit_asset(asset, recipe, CylinderKernel(), f"feat: {asset}")
        status, data, _ = _call(web, f"/api/assets/{asset}/preview")
        assert status == 200 and data["kind"] == "recipe" and data["preview"] == "none", asset
        status, detail, _ = _call(web, f"/api/assets/{asset}")
        assert status == 200 and detail["recipe"] == recipe, asset
        assert [n["op"] for n in detail["recipe"]["nodes"]] == [recipe["nodes"][0]["op"], "feature.revolve"], asset
        status, verify, _ = _call(web, f"/api/assets/{asset}/verify")
        assert status == 200 and verify["ok"] is True, asset

    # 多特征配方（两段拉伸 + bool.union / bool.cut）：同样可提交、可重放，/preview 仍为 recipe / none
    for asset, recipe in (
        ("shaft-001", shaft_ir(10, 20, 5, 10)),
        ("block-001", stepped_box_ir(30, 20, 10, 16, 12, 8)),
        ("plate-001", plate_ir(30, 30, 5, 6)),
    ):
        repo.commit_asset(asset, recipe, CylinderKernel(), f"feat: {asset}")
        status, data, _ = _call(web, f"/api/assets/{asset}/preview")
        assert status == 200 and data["kind"] == "recipe" and data["preview"] == "none", asset
        status, detail, _ = _call(web, f"/api/assets/{asset}")
        assert status == 200 and detail["recipe"] == recipe, asset
        assert [n["op"] for n in detail["recipe"]["nodes"]][-1] in ("bool.union", "bool.cut"), asset
        status, verify, _ = _call(web, f"/api/assets/{asset}/verify")
        assert status == 200 and verify["ok"] is True, asset

    # 倒角（feature.chamfer）与求交（bool.intersect）配方：同样可提交、可重放，/preview 仍为 recipe / none
    for asset, recipe in (
        ("chamfer-001", chamfered_cylinder_ir(10, 20, 2)),
        ("cbox-001", chamfered_box_ir(40, 24, 16, 3)),
        ("inter-001", intersect_ir(cylinder_ir(10, 20), box_ir(30, 16, 12))),
    ):
        repo.commit_asset(asset, recipe, CylinderKernel(), f"feat: {asset}")
        status, data, _ = _call(web, f"/api/assets/{asset}/preview")
        assert status == 200 and data["kind"] == "recipe" and data["preview"] == "none", asset
        status, detail, _ = _call(web, f"/api/assets/{asset}")
        assert status == 200 and detail["recipe"] == recipe, asset
        assert [n["op"] for n in detail["recipe"]["nodes"]][-1] in ("feature.chamfer", "bool.intersect"), asset
        status, verify, _ = _call(web, f"/api/assets/{asset}/verify")
        assert status == 200 and verify["ok"] is True, asset
    # 重放结果：内切圆柱 r = min(10, 30 / 2, 16 / 2) = 8，h = min(20, 12) = 12
    snapshot = json.loads(repo.read_snapshot("inter-001"))
    assert (snapshot["shape"], snapshot["radius"], snapshot["height"]) == ("cylinder", 8.0, 12.0)
    assert json.loads(repo.read_snapshot("chamfer-001"))["chamfer"] == 2.0
    assert json.loads(repo.read_snapshot("cbox-001"))["chamfer"] == 3.0

    # 圆角（feature.fillet）配方：同样可提交、可重放，/preview 仍为 recipe / none
    for asset, recipe in (
        ("fillet-001", filleted_cylinder_ir(10, 20, 2)),
        ("fbox-001", filleted_box_ir(40, 24, 16, 3)),
    ):
        repo.commit_asset(asset, recipe, CylinderKernel(), f"feat: {asset}")
        status, data, _ = _call(web, f"/api/assets/{asset}/preview")
        assert status == 200 and data["kind"] == "recipe" and data["preview"] == "none", asset
        status, detail, _ = _call(web, f"/api/assets/{asset}")
        assert status == 200 and detail["recipe"] == recipe, asset
        assert [n["op"] for n in detail["recipe"]["nodes"]][-1] == "feature.fillet", asset
        status, verify, _ = _call(web, f"/api/assets/{asset}/verify")
        assert status == 200 and verify["ok"] is True, asset
    assert json.loads(repo.read_snapshot("fillet-001"))["fillet"] == 2.0
    assert json.loads(repo.read_snapshot("fbox-001"))["fillet"] == 3.0

    # PDF：类型注册表里没有 pdf 类型，按魔数 %PDF- 兜底识别（与声明类型为 binary / asset 等无关）
    pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
    repo.commit_content("pdf-001", pdf, "binary", "feat: pdf")
    repo.commit_content("pdf-002", pdf, "asset", "feat: pdf（asset 类型）")
    for asset in ("pdf-001", "pdf-002"):
        status, data, _ = _call(web, f"/api/assets/{asset}/preview")
        assert status == 200 and data["preview"] == "pdf", asset
        assert data["text"] is None and data["truncated"] is False and data["size"] == len(pdf), asset
        assert data["type"] in ("binary", "asset")
    # 声明为 text 的资产仍按文本预览（类型优先）；声明为 image 的 PDF 仍按 image 模式（类型优先）
    repo.commit_content("pdf-003", pdf, "image", "feat: 类型写错的 pdf")
    status, data, _ = _call(web, "/api/assets/pdf-003/preview")
    assert status == 200 and data["preview"] == "image" and data["type"] == "image"
    # 类型为 none 但内容不是 PDF：仍是 none；类型为 none 且快照缺失 / 损坏：404 / 500
    repo.commit_content("raw-001", b"\x00\x01not a pdf", "binary", "feat: 原始字节")
    status, data, _ = _call(web, "/api/assets/raw-001/preview")
    assert status == 200 and data["preview"] == "none"
    repo.commit_content("gone-002", b"%PDF-1.4\n", "binary", "feat: 将被删除")
    repo.cas._blob_path(repo.read_pointer("gone-002")["oid"].removeprefix("sha256:")).unlink()
    status, err, _ = _call(web, "/api/assets/gone-002/preview")
    assert status == 404 and err["error"] == "blob_not_found"
    repo.commit_content("bad-002", b"%PDF-1.4\n" + b"x" * 64, "binary", "feat: 将被篡改")
    chunk = repo.cas.manifest(repo.read_pointer("bad-002")["oid"].removeprefix("sha256:"))["chunks"][0]
    repo.cas._chunk_path(chunk).write_bytes(b"tampered")
    status, err, _ = _call(web, "/api/assets/bad-002/preview")
    assert status == 500 and err["error"] == "corrupt_blob"

    # 快照缺失 → 404 blob_not_found；内容损坏 → 500 corrupt_blob
    repo.commit_content("gone-001", b"hello\n", "text", "feat: 将被删除")
    repo.cas._blob_path(repo.read_pointer("gone-001")["oid"].removeprefix("sha256:")).unlink()
    status, err, _ = _call(web, "/api/assets/gone-001/preview")
    assert status == 404 and err["error"] == "blob_not_found"
    chunk = repo.cas.manifest(repo.read_pointer("paper-001")["oid"].removeprefix("sha256:"))["chunks"][0]
    repo.cas._chunk_path(chunk).write_bytes(b"tampered")
    status, err, _ = _call(web, "/api/assets/paper-001/preview")
    assert status == 500 and err["error"] == "corrupt_blob"


# ---- 每用户令牌转发给协调服务 ----


def test_user_tokens_forwarded_to_coord(workdir, repo):
    """协调服务启用每用户令牌时，仓库服务用调用者的个人令牌访问协调服务。"""
    store, tokens = _login_users(repo)
    coord = CasHttpServer(workdir / "remote-users", port=0, users=store, members=repo.root / "members.json").start()
    srv = RepoWebServer(repo.root, port=0, users=store, coord=coord.url).start()
    try:
        # 仓库服务自己的令牌是个人令牌；协调服务只认个人令牌（没配共享令牌）
        assert CoordRemote(coord.url).auth_info()["user_tokens"] is True
        assert CoordRemote(coord.url).auth_info()["token_required"] is False

        # 加锁：锁在协调服务上，持有人 = 令牌主人（协调服务独立校验了个人令牌）
        status, data, _ = _send_json(
            srv, "PUT", "/api/locks/paper-001", {"reason": "改稿"}, headers=_auth(tokens["alice"])
        )
        assert status == 200 and data["actor"] == "alice" and data["lock"]["owner"] == "alice"
        locks = CoordRemote(coord.url, token=tokens["bob"]).locks()
        assert [(item.asset, item.owner, item.reason) for item in locks] == [("paper-001", "alice", "改稿")]

        # 读：网页看到的也是协调服务的状态
        status, data, _ = _call(srv, "/api/locks", headers=_auth(tokens["dave"]))
        assert status == 200 and data["source"] == "remote" and "error" not in data
        assert [(item["asset"], item["owner"]) for item in data["locks"]] == [("paper-001", "alice")]

        # 审阅：发起人 / 评论人 / 结论人都由令牌决定（bob maintainer 可解 alice 的锁）
        status, data, _ = _send_json(
            srv, "POST", "/api/reviews", {"asset": "paper-001", "title": "跨机审阅"}, headers=_auth(tokens["alice"])
        )
        assert status == 201 and data["review"]["author"] == "alice"
        rid = data["review"]["id"]
        status, data, _ = _send_json(
            srv, "POST", f"/api/reviews/{rid}/comments", {"body": "看过了"}, headers=_auth(tokens["carol"])
        )
        assert status == 200 and data["review"]["comments"][0]["author"] == "carol"
        status, data, _ = _send_json(
            srv, "POST", f"/api/reviews/{rid}/decisions", {"verdict": "approved"}, headers=_auth(tokens["bob"])
        )
        assert status == 200 and data["review"]["status"] == "approved" and data["review"]["decided_by"] == "bob"
        status, data, _ = _send_json(srv, "DELETE", "/api/locks/paper-001", headers=_auth(tokens["bob"]))
        assert status == 200 and data["lock"]["owner"] == "alice" and data["actor"] == "bob"
        assert CoordRemote(coord.url, token=tokens["alice"]).locks() == []
    finally:
        srv.stop()
        coord.stop()


def test_user_token_unknown_on_coord(workdir, repo):
    """仓库服务认识的个人令牌在协调服务上没有登记：写操作 502 coord_error，读接口降级为空列表 + error。"""
    store, tokens = _login_users(repo)
    coord_store = UserStore(workdir / "coord-users.json")
    coord_store.add("alice", "alice-other-token-0001")  # 与仓库服务的令牌不同
    coord = CasHttpServer(workdir / "remote-unknown", port=0, users=coord_store, members=repo.root / "members.json").start()
    srv = RepoWebServer(repo.root, port=0, users=store, coord=coord.url).start()
    try:
        status, err, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {}, headers=_auth(tokens["alice"]))
        assert status == 502 and err["error"] == "coord_error" and "401" in err["message"]
        assert "个人令牌" in err["message"]
        status, data, _ = _call(srv, "/api/locks", headers=_auth(tokens["alice"]))
        assert status == 200 and data["locks"] == [] and "401" in data["error"]
        # 协调服务上没有任何锁被写入
        assert CoordRemote(coord.url, token="alice-other-token-0001").locks() == []
    finally:
        srv.stop()
        coord.stop()


def test_coord_without_user_tokens_uses_shared_token(workdir, repo):
    """协调服务只配共享令牌（不支持每用户令牌）时，仓库服务沿用共享协调令牌 + X-ZCWT-Actor。"""
    store, tokens = _login_users(repo)
    coord = CasHttpServer(workdir / "remote-shared", port=0, token="coord-tok").start()
    srv = RepoWebServer(repo.root, port=0, users=store, coord=coord.url).start()
    try:
        assert CoordRemote(coord.url).auth_info()["user_tokens"] is False
        # 仓库服务没有配置共享协调令牌时，协调服务拒绝（502），说明没有把个人令牌当共享令牌用
        status, err, _ = _send_json(srv, "PUT", "/api/locks/paper-001", {}, headers=_auth(tokens["alice"]))
        assert status == 502 and err["error"] == "coord_error"
    finally:
        srv.stop()
        coord.stop()
