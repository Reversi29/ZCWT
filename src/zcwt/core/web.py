# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""仓库浏览服务（M8 雏形）：把本地仓库以只读 HTTP JSON API 与单页网页提供。

服务端（stdlib ThreadingHTTPServer，无第三方依赖）：

    GET /                                   内嵌单页网页（不含仓库数据；开启 token 时页面仍可打开）
    GET /api/repo                           仓库概况：名称、分支、HEAD、资产数、协调服务、是否需要 token
    GET /api/assets[?rev=HEAD]              资产列表：id / kind / type / oid / size
    GET /api/assets/<id>[?rev=HEAD]         资产详情：kind、指针、meta、配方（recipe 资产）
    GET /api/assets/<id>/log[?limit=20]     该资产的提交历史
    GET /api/assets/<id>/diff[?from=&to=]   语义 diff；from 缺省为上一个改动该资产的提交
    GET /api/assets/<id>/verify[?rev=HEAD]  校验：内容资产流式校验快照，配方资产重放配方
    GET /api/assets/<id>/content[?rev=HEAD] 流式下载快照内容（先整份校验，再逐块写出）
    GET /api/locks                          锁表（配置协调服务后读服务端；不可达时降级并带 error）
    GET /api/reviews[?status=…]             审阅表（同上）

只读：所有接口只接受 GET / HEAD，写操作仍走 CLI / SDK。
错误统一为 {"error": 代码, "message": 说明}；状态码 400（参数或版本不合法）、401（token）、
404（资产 / 路径不存在）、405（方法不支持）、409（没有可对比的基线）、422（校验无法进行，如缺内核）、
500（仓库或 CAS 读失败）。

可选 Bearer token 鉴权（`--token` / 环境变量 ZCWT_CAS_TOKEN）：开启后 `/api/*` 都要带
`Authorization: Bearer <token>`；网页本身是静态壳子，收到 401 时在页面上提示输入令牌。
配置协调服务（`coord=` / `--coord` / ZCWT_COORD_REMOTE）时锁与审阅读服务端共享状态，
协调服务的 token 仍取 ZCWT_CAS_TOKEN。
"""

from __future__ import annotations

import functools
import hmac
import json
import tempfile
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from zcwt.core.cas import CorruptBlobError
from zcwt.core.coord import TOKEN_ENV, CoordError
from zcwt.core.kernels import KernelRegistryError, kernel_for
from zcwt.core.repo import ASSET_ID_RE, Repo, RepoError
from zcwt.ir.validate import ValidationError
from zcwt.sdk.driver import DriverError

API_VERSION = "0.1"
DEFAULT_PORT = 8788
_REVIEW_STATUSES = ("open", "approved", "rejected")
_MAX_LOG_LIMIT = 200
_STREAM_CHUNK = 65536


# ---- 内嵌单页网页 ----

_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ZCWT 仓库浏览</title>
<style>
:root{--bg:#f5f6f8;--panel:#fff;--text:#1b1f24;--muted:#6a737d;--border:#dfe3e8;--accent:#2f6feb;--ok:#1a7f37;--bad:#c62828;--code:#f0f2f5}
@media (prefers-color-scheme:dark){:root{--bg:#0f1216;--panel:#171b21;--text:#e4e7eb;--muted:#949da8;--border:#2a313a;--accent:#6ea8fe;--ok:#4ac26b;--bad:#ff7b72;--code:#11151a}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
header{display:flex;gap:10px;align-items:center;flex-wrap:wrap;padding:12px 20px;background:var(--panel);border-bottom:1px solid var(--border)}
header h1{margin:0;font-size:15px}
.badge{font:12px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;padding:1px 8px;border:1px solid var(--border);border-radius:10px;color:var(--muted)}
.spacer{flex:1}
button{font:inherit;color:var(--text);background:var(--panel);border:1px solid var(--border);border-radius:6px;padding:4px 10px;cursor:pointer}
button:hover{border-color:var(--accent)}
input{padding:4px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);color:var(--text)}
main{display:grid;grid-template-columns:300px minmax(0,1fr);gap:16px;max-width:1320px;margin:0 auto;padding:16px 20px}
@media (max-width:860px){main{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:12px 14px;margin-bottom:16px}
.panel h2{font-size:13px;margin:0 0 8px;color:var(--muted);font-weight:600;letter-spacing:.02em}
.panel h3{font-size:13px;margin:14px 0 6px}
.muted{color:var(--muted)}
.err{color:var(--bad);white-space:pre-wrap}
.ok{color:var(--ok)}
.list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:4px}
button.asset{display:flex;flex-direction:column;align-items:flex-start;width:100%;text-align:left;padding:6px 8px}
button.asset.active{border-color:var(--accent);background:rgba(47,111,235,.12)}
button.asset .name{font-weight:600;word-break:break-all}
button.asset .meta{font-size:12px;color:var(--muted)}
.row{display:flex;gap:8px;align-items:baseline;padding:3px 0;border-bottom:1px dashed var(--border)}
.row:last-child{border-bottom:none}
.row .name{font-weight:600;word-break:break-all}
.row .meta{color:var(--muted);font-size:12px}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0}
.kvs{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;font-size:12px}
.kv{display:contents}
.kv .k{color:var(--muted)}
.kv .v{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;word-break:break-all}
pre{margin:6px 0;padding:10px;background:var(--code);border:1px solid var(--border);border-radius:6px;overflow:auto;max-height:420px;font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
#token-bar{display:flex;gap:6px;align-items:center}
#token-bar[hidden]{display:none}
</style>
</head>
<body>
<header>
  <h1>ZCWT 仓库浏览</h1>
  <span class="badge" id="repo-name">…</span>
  <span class="badge" id="branch"></span>
  <span class="badge" id="head"></span>
  <span class="badge" id="coord"></span>
  <span class="spacer"></span>
  <span id="token-bar" hidden><input id="token-input" type="password" placeholder="访问令牌" autocomplete="off"><button id="token-save">保存</button></span>
  <button id="refresh">刷新</button>
</header>
<main>
  <div>
    <section class="panel"><h2>资产</h2><ul class="list" id="assets"></ul></section>
    <section class="panel"><h2>锁</h2><div id="locks" class="muted">加载中…</div></section>
    <section class="panel"><h2>审阅</h2><div id="reviews" class="muted">加载中…</div></section>
  </div>
  <div>
    <section class="panel" id="detail"><p class="muted">从左侧选择一个资产。</p></section>
  </div>
</main>
<script>
"use strict";
const tokenKey = "zcwt-web-token";
let token = localStorage.getItem(tokenKey) || "";
let currentAsset = null;

const $ = (id) => document.getElementById(id);

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined) node.setAttribute(k, v);
  }
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function showTokenBar() { $("token-bar").hidden = false; }

async function api(path) {
  const headers = token ? { Authorization: "Bearer " + token } : {};
  const resp = await fetch(path, { headers, cache: "no-store" });
  if (resp.status === 401) { showTokenBar(); throw new Error("需要访问令牌（401）"); }
  let data = null;
  try { data = await resp.json(); } catch (err) { data = null; }
  if (!resp.ok) throw new Error((data && (data.message || data.error)) || ("HTTP " + resp.status));
  return data;
}

async function loadInfo() {
  try {
    const info = await api("/api/repo");
    $("repo-name").textContent = info.repo || "";
    $("branch").textContent = info.branch || "(分离头指针)";
    $("head").textContent = info.head ? info.head.slice(0, 12) : "(无提交)";
    $("coord").textContent = info.coord ? "协调服务 " + info.coord : "本地协调状态";
    if (info.token_required && !token) showTokenBar();
  } catch (err) {
    $("repo-name").textContent = err.message;
  }
}

async function loadAssets() {
  const ul = $("assets");
  ul.replaceChildren();
  try {
    const data = await api("/api/assets");
    if (!data.assets.length) { ul.append(el("li", { class: "muted" }, "（暂无资产）")); return; }
    for (const item of data.assets) {
      const label = item.kind === "recipe" ? "recipe" : (item.type || "content") + " · " + item.size + " B";
      ul.append(el("li", {},
        el("button", { class: "asset" + (item.id === currentAsset ? " active" : ""), "data-id": item.id, onclick: () => selectAsset(item.id) },
          el("span", { class: "name" }, item.id),
          el("span", { class: "meta" }, label))));
    }
  } catch (err) {
    ul.append(el("li", { class: "err" }, err.message));
  }
}

async function loadLocks() {
  const box = $("locks");
  box.replaceChildren();
  try {
    const data = await api("/api/locks");
    if (data.error) box.append(el("p", { class: "err" }, data.error));
    if (!data.locks.length) { box.append(el("p", { class: "muted" }, "（没有锁）")); return; }
    for (const lock of data.locks) {
      box.append(el("div", { class: "row" },
        el("span", { class: "name" }, lock.asset),
        el("span", { class: "meta" }, lock.owner + (lock.reason ? " · " + lock.reason : ""))));
    }
  } catch (err) {
    box.append(el("p", { class: "err" }, err.message));
  }
}

async function loadReviews() {
  const box = $("reviews");
  box.replaceChildren();
  try {
    const data = await api("/api/reviews");
    if (data.error) box.append(el("p", { class: "err" }, data.error));
    if (!data.reviews.length) { box.append(el("p", { class: "muted" }, "（暂无审阅）")); return; }
    for (const r of data.reviews) {
      box.append(el("div", { class: "row" },
        el("span", { class: "name" }, r.id + " " + r.asset),
        el("span", { class: "meta" }, r.status + " · " + r.author + " · " + r.from + ".." + r.to + (r.title ? " · " + r.title : ""))));
    }
  } catch (err) {
    box.append(el("p", { class: "err" }, err.message));
  }
}

function kv(label, value) {
  return el("div", { class: "kv" }, el("span", { class: "k" }, label), el("span", { class: "v" }, value));
}

function showError(out, err) { out.replaceChildren(el("p", { class: "err" }, err.message || String(err))); }

async function selectAsset(id) {
  currentAsset = id;
  document.querySelectorAll("button.asset").forEach((b) => b.classList.toggle("active", b.dataset.id === id));
  const box = $("detail");
  box.replaceChildren(el("p", { class: "muted" }, "加载中…"));
  try {
    const detail = await api("/api/assets/" + encodeURIComponent(id));
    renderDetail(detail);
  } catch (err) {
    box.replaceChildren(el("p", { class: "err" }, err.message));
  }
}

function renderDetail(detail) {
  const box = $("detail");
  const out = el("div", {});
  const kindLabel = detail.kind === "recipe" ? "recipe" : (detail.type || "content");
  const actions = el("div", { class: "actions" },
    el("button", { onclick: () => runLog(detail, out) }, "日志"),
    el("button", { onclick: () => runDiff(detail, out) }, "与上一版对比"),
    el("button", { onclick: () => runVerify(detail, out) }, "校验"),
    el("button", { onclick: () => download(detail.id).catch((err) => showError(out, err)) }, "下载内容"));
  box.replaceChildren(
    el("h2", {}, detail.id + "  ", el("span", { class: "badge" }, kindLabel)),
    el("div", { class: "kvs" },
      kv("oid", detail.pointer.oid || ""),
      kv("size", String(detail.pointer.size)),
      kv("version", detail.pointer.version || "")),
    actions,
    out,
    el("h3", {}, detail.kind === "recipe" ? "配方" : "元数据"),
    el("pre", {}, JSON.stringify(detail.kind === "recipe" ? detail.recipe : detail.meta, null, 2)));
}

async function runLog(detail, out) {
  out.replaceChildren(el("p", { class: "muted" }, "加载日志…"));
  try {
    const data = await api("/api/assets/" + encodeURIComponent(detail.id) + "/log");
    out.replaceChildren(el("h3", {}, "提交历史"));
    if (!data.commits.length) out.append(el("p", { class: "muted" }, "（暂无提交）"));
    for (const c of data.commits) {
      out.append(el("div", { class: "row" }, el("code", {}, c.sha.slice(0, 10)), el("span", {}, c.message)));
    }
  } catch (err) { showError(out, err); }
}

async function runDiff(detail, out) {
  out.replaceChildren(el("p", { class: "muted" }, "计算语义 diff…"));
  try {
    const data = await api("/api/assets/" + encodeURIComponent(detail.id) + "/diff");
    const d = data.diff;
    out.replaceChildren(
      el("h3", {}, "diff：" + d.revs.from + " → " + d.revs.to + "（策略 " + (d.strategy || "ir") + "，共 " + d.summary.total + " 项）"),
      el("pre", {}, JSON.stringify(d, null, 2)));
  } catch (err) { showError(out, err); }
}

async function runVerify(detail, out) {
  out.replaceChildren(el("p", { class: "muted" }, "校验中…"));
  try {
    const v = await api("/api/assets/" + encodeURIComponent(detail.id) + "/verify");
    let verdict = "通过";
    if (!v.ok) verdict = v.unresolved.length ? "配方漂移：unresolved 节点 " + v.unresolved.join(", ") : "未通过";
    out.replaceChildren(
      el("h3", {}, "校验"),
      el("p", { class: v.ok ? "ok" : "err" }, verdict),
      el("pre", {}, JSON.stringify(v, null, 2)));
  } catch (err) { showError(out, err); }
}

async function download(asset) {
  const headers = token ? { Authorization: "Bearer " + token } : {};
  const resp = await fetch("/api/assets/" + encodeURIComponent(asset) + "/content", { headers });
  if (resp.status === 401) { showTokenBar(); throw new Error("需要访问令牌（401）"); }
  if (!resp.ok) {
    let message = "下载失败：HTTP " + resp.status;
    try { const data = await resp.json(); message = data.message || data.error || message; } catch (err) { /* 非 JSON */ }
    throw new Error(message);
  }
  const blob = await resp.blob();
  const url = URL.createObjectURL(blob);
  const a = el("a", { href: url, download: asset });
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function refreshAll() {
  loadInfo();
  loadAssets();
  loadLocks();
  loadReviews();
}

$("refresh").addEventListener("click", refreshAll);
$("token-save").addEventListener("click", () => {
  token = $("token-input").value.trim();
  if (token) localStorage.setItem(tokenKey, token); else localStorage.removeItem(tokenKey);
  $("token-bar").hidden = true;
  refreshAll();
});
refreshAll();
</script>
</body>
</html>
"""


# ---- 服务端 ----

@dataclass
class _WebState:
    repo: Repo
    token: str | None
    verbose: bool


def _brief(repo: Repo, asset_id: str, rev: str) -> dict[str, Any]:
    kind = repo.kind(asset_id, rev)
    pointer = repo.read_pointer(asset_id, rev)
    type_id = None
    if kind == "content":
        meta = repo.read_meta(asset_id, rev) or {}
        type_id = meta.get("type")
    return {
        "id": asset_id,
        "kind": kind,
        "type": type_id,
        "oid": pointer.get("oid"),
        "size": int(pointer.get("size") or 0),
    }


def _pointer(repo: Repo, asset_id: str, rev: str) -> dict[str, Any]:
    raw = repo.read_pointer(asset_id, rev)
    return {
        "version": raw.get("version"),
        "oid": raw.get("oid"),
        "size": int(raw.get("size") or 0),
    }


class _WebHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "zcwt-web/" + API_VERSION

    def __init__(self, *args: Any, state: _WebState, **kwargs: Any) -> None:
        self.state = state
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - 覆盖基类签名
        if self.state.verbose:
            super().log_message(format, *args)

    # ---- 响应 ----

    def _send(
        self,
        status: int,
        body: bytes = b"",
        content_type: str = "application/json; charset=utf-8",
        *,
        head_only: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body and not head_only:
            self.wfile.write(body)
        if status >= 400:
            # 错误响应可能没读完请求体，不复用连接
            self.close_connection = True

    def _json(
        self,
        status: int,
        payload: Any,
        *,
        head_only: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        merged = {"Cache-Control": "no-store"}
        merged.update(headers or {})
        self._send(status, body, head_only=head_only, headers=merged)

    def _error(
        self,
        status: int,
        code: str,
        message: str,
        *,
        head_only: bool = False,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._json(status, {"error": code, "message": message}, head_only=head_only, headers=headers)

    def _method_not_allowed(self, allow: str, *, head_only: bool = False) -> None:
        self._error(
            405,
            "method_not_allowed",
            f"不支持的方法 {self.command}（浏览服务只读）",
            head_only=head_only,
            headers={"Allow": allow},
        )

    def _authorized(self) -> bool:
        token = self.state.token
        if not token:
            return True
        scheme, _, value = self.headers.get("Authorization", "").partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(value.strip(), token)

    # ---- 查询参数与错误映射 ----

    def _query(self) -> dict[str, list[str]]:
        return parse_qs(urlsplit(self.path).query)

    def _rev(self) -> str:
        values = self._query().get("rev")
        rev = values[0].strip() if values else ""
        return rev or "HEAD"

    def _require_rev(self, repo: Repo, rev: str, head_only: bool = False) -> bool:
        """校验 rev；仓库还没有任何提交且 rev 为 HEAD 时按资源不存在处理并返回 False。"""
        if repo.has_rev(rev):
            return True
        if rev == "HEAD" and not repo.has_commits():
            self._error(404, "asset_not_found", "仓库还没有任何提交", head_only=head_only)
            return False
        self._error(400, "unknown_rev", f"未知版本：{rev}", head_only=head_only)
        return False

    def _repo_error(self, exc: RepoError, head_only: bool = False) -> None:
        message = str(exc)
        if message.startswith("未知版本"):
            self._error(400, "unknown_rev", message, head_only=head_only)
        elif "不存在" in message:
            self._error(404, "asset_not_found", message, head_only=head_only)
        else:
            self._error(500, "repo_error", message, head_only=head_only)

    # ---- 路由 ----

    def _handle(self, method: str) -> None:
        head_only = method == "HEAD"
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._send(
                200,
                _PAGE.encode("utf-8"),
                "text/html; charset=utf-8",
                head_only=head_only,
                headers={"Cache-Control": "no-store"},
            )
            return
        if not path.startswith("/api/"):
            self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)
            return
        if not self._authorized():
            self._error(
                401,
                "unauthorized",
                f"需要有效的 Bearer token（{TOKEN_ENV} 或 --token）",
                head_only=head_only,
                headers={"WWW-Authenticate": "Bearer"},
            )
            return
        if path == "/api/repo":
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._info(head_only)
        elif path == "/api/assets" or path.startswith("/api/assets/"):
            self._assets(method, path, head_only)
        elif path == "/api/locks":
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._locks(head_only)
        elif path == "/api/reviews":
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._reviews(head_only)
        else:
            self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)

    # ---- 接口 ----

    def _info(self, head_only: bool) -> None:
        repo = self.state.repo
        try:
            count = len(repo.assets())
        except RepoError:
            count = 0
        self._json(
            200,
            {
                "service": "zcwt-web",
                "version": API_VERSION,
                "repo": repo.root.name,
                "branch": repo.branch(),
                "head": repo.head(),
                "assets": count,
                "coord": repo.coord_remote.url if repo.coord_remote is not None else None,
                "token_required": bool(self.state.token),
            },
            head_only=head_only,
        )

    def _assets(self, method: str, path: str, head_only: bool) -> None:
        if method not in ("GET", "HEAD"):
            self._method_not_allowed("GET, HEAD", head_only=head_only)
            return
        rest = path[len("/api/assets") :]
        if rest in ("", "/"):
            self._list(head_only)
            return
        parts = [unquote(part) for part in rest.split("/") if part]
        if not parts:
            self._list(head_only)
            return
        asset = parts[0]
        if not ASSET_ID_RE.match(asset):
            self._error(400, "invalid_asset", f"资产 id 不合法：{asset!r}", head_only=head_only)
            return
        if len(parts) == 1:
            self._detail(asset, head_only)
            return
        action = parts[1]
        if len(parts) > 2 or action not in ("log", "diff", "verify", "content"):
            self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)
            return
        if action == "log":
            self._log(asset, head_only)
        elif action == "diff":
            self._diff(asset, head_only)
        elif action == "verify":
            self._verify(asset, head_only)
        else:
            self._content(asset, head_only)

    def _list(self, head_only: bool) -> None:
        repo = self.state.repo
        rev = self._rev()
        try:
            ids = repo.assets(rev)
            items = [_brief(repo, asset_id, rev) for asset_id in ids]
        except RepoError as exc:
            self._repo_error(exc, head_only)
            return
        self._json(200, {"rev": rev, "assets": items}, head_only=head_only)

    def _detail(self, asset: str, head_only: bool) -> None:
        repo = self.state.repo
        rev = self._rev()
        if not self._require_rev(repo, rev, head_only):
            return
        try:
            kind = repo.kind(asset, rev)
            payload: dict[str, Any] = {
                "id": asset,
                "rev": rev,
                "kind": kind,
                "pointer": _pointer(repo, asset, rev),
            }
            if kind == "recipe":
                payload["meta"] = None
                payload["type"] = None
                payload["recipe"] = repo.read_recipe(asset, rev)
            else:
                meta = repo.read_meta(asset, rev)
                payload["meta"] = meta
                payload["type"] = (meta or {}).get("type")
                payload["recipe"] = None
        except RepoError as exc:
            self._repo_error(exc, head_only)
            return
        self._json(200, payload, head_only=head_only)

    def _log(self, asset: str, head_only: bool) -> None:
        repo = self.state.repo
        rev = self._rev()
        if not self._require_rev(repo, rev, head_only):
            return
        limit = 20
        values = self._query().get("limit")
        if values:
            try:
                limit = int(values[0])
            except ValueError:
                limit = 0
            if limit < 1 or limit > _MAX_LOG_LIMIT:
                self._error(
                    400, "invalid_request", f"limit 需为 1..{_MAX_LOG_LIMIT} 的整数", head_only=head_only
                )
                return
        try:
            repo.kind(asset, rev)
        except RepoError as exc:
            self._repo_error(exc, head_only)
            return
        commits = repo.log(asset, limit=limit)
        self._json(
            200,
            {
                "asset": asset,
                "rev": rev,
                "commits": [{"sha": info.sha, "message": info.message} for info in commits],
            },
            head_only=head_only,
        )

    def _diff(self, asset: str, head_only: bool) -> None:
        repo = self.state.repo
        query = self._query()
        rev_to = (query.get("to") or [""])[0].strip() or "HEAD"
        if not self._require_rev(repo, rev_to, head_only):
            return
        try:
            repo.kind(asset, rev_to)
        except RepoError as exc:
            self._repo_error(exc, head_only)
            return
        rev_from = (query.get("from") or [""])[0].strip()
        if not rev_from:
            commits = repo.log(asset, limit=2)
            if len(commits) < 2:
                self._error(
                    409,
                    "no_baseline",
                    f"资产 {asset} 只有一个提交，没有可对比的上一版（可显式传 ?from=REV）",
                    head_only=head_only,
                )
                return
            rev_from = commits[1].sha
        try:
            result = repo.diff(asset, rev_from, rev_to)
        except RepoError as exc:
            self._repo_error(exc, head_only)
            return
        self._json(
            200,
            {"asset": asset, "from": rev_from, "to": rev_to, "diff": result},
            head_only=head_only,
        )

    def _verify(self, asset: str, head_only: bool) -> None:
        repo = self.state.repo
        rev = self._rev()
        if not self._require_rev(repo, rev, head_only):
            return
        try:
            kind = repo.kind(asset, rev)
            kernel = kernel_for(repo.read_recipe(asset, rev)) if kind == "recipe" else None
            result = repo.verify(asset, rev, kernel)
        except KernelRegistryError as exc:
            self._error(422, "verify_error", str(exc), head_only=head_only)
            return
        except (ValidationError, DriverError) as exc:
            self._error(422, "verify_error", str(exc), head_only=head_only)
            return
        except RepoError as exc:
            self._repo_error(exc, head_only)
            return
        self._json(
            200,
            {
                "asset": asset,
                "rev": rev,
                "kind": result.kind,
                "ok": result.ok,
                "rebuild_hash": result.rebuild_hash,
                "stored_hash": result.stored_hash,
                "degraded": list(result.degraded),
                "unresolved": list(result.unresolved),
            },
            head_only=head_only,
        )

    def _content(self, asset: str, head_only: bool) -> None:
        repo = self.state.repo
        rev = self._rev()
        if not self._require_rev(repo, rev, head_only):
            return
        try:
            repo.kind(asset, rev)
            pointer = repo.read_pointer(asset, rev)
        except RepoError as exc:
            self._repo_error(exc, head_only)
            return
        oid = (pointer.get("oid") or "").removeprefix("sha256:")
        try:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="zcwt-web-")
        except OSError as exc:
            self._error(500, "io_error", str(exc), head_only=head_only)
            return
        with tmp_ctx as tmp:
            path = Path(tmp) / "content"
            try:
                # 先整份流式校验并落到临时文件，再逐块写出：内存只占一块，损坏内容不会发出半个字节
                size = repo.cas.get_to_file(oid, path)
            except FileNotFoundError as exc:
                self._error(404, "blob_not_found", str(exc), head_only=head_only)
                return
            except CorruptBlobError as exc:
                self._error(500, "corrupt_blob", str(exc), head_only=head_only)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", f'attachment; filename="{asset}"')
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-ZCWT-Oid", oid)
            self.end_headers()
            if head_only:
                return
            with path.open("rb") as fh:
                while True:
                    piece = fh.read(_STREAM_CHUNK)
                    if not piece:
                        break
                    try:
                        self.wfile.write(piece)
                    except (BrokenPipeError, ConnectionResetError):
                        self.close_connection = True
                        break

    def _locks(self, head_only: bool) -> None:
        repo = self.state.repo
        if repo.coord_remote is not None:
            try:
                locks = [lock.to_dict() for lock in repo.coord_remote.locks()]
            except CoordError as exc:
                self._json(200, {"source": "remote", "locks": [], "error": str(exc)}, head_only=head_only)
                return
            self._json(200, {"source": "remote", "locks": locks}, head_only=head_only)
            return
        locks = [lock.to_dict() for lock in repo.locks_store.all()]
        self._json(200, {"source": "local", "locks": locks}, head_only=head_only)

    def _reviews(self, head_only: bool) -> None:
        status = (self._query().get("status") or [""])[0].strip() or None
        if status is not None and status not in _REVIEW_STATUSES:
            self._error(
                400,
                "invalid_request",
                f"status 只能是 {' / '.join(_REVIEW_STATUSES)}",
                head_only=head_only,
            )
            return
        repo = self.state.repo
        if repo.coord_remote is not None:
            try:
                reviews = repo.coord_remote.list_reviews(status)
            except CoordError as exc:
                self._json(200, {"source": "remote", "reviews": [], "error": str(exc)}, head_only=head_only)
                return
            self._json(
                200,
                {"source": "remote", "reviews": [review.to_dict() for review in reviews]},
                head_only=head_only,
            )
            return
        reviews = repo.reviews().list(status)
        self._json(
            200,
            {"source": "local", "reviews": [review.to_dict() for review in reviews]},
            head_only=head_only,
        )

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        self._handle("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("HEAD")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle("PUT")

    def do_PATCH(self) -> None:  # noqa: N802
        self._handle("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")


class RepoWebServer:
    """把本地仓库以只读 HTTP JSON API 与单页网页提供。"""

    def __init__(
        self,
        root: str | Path,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        *,
        token: str | None = None,
        coord: str | None = None,
        verbose: bool = False,
    ) -> None:
        self.repo = Repo(root, coord=coord)
        self._state = _WebState(repo=self.repo, token=token or None, verbose=verbose)
        self._host = host
        self._port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def _build(self) -> ThreadingHTTPServer:
        handler = functools.partial(_WebHandler, state=self._state)
        httpd = ThreadingHTTPServer((self._host, self._port), handler)
        httpd.daemon_threads = True
        return httpd

    @property
    def host(self) -> str:
        if self._httpd is not None:
            return str(self._httpd.server_address[0])
        return self._host

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._port

    @property
    def url(self) -> str:
        host = self.host
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        return f"http://{host}:{self.port}"

    def start(self) -> "RepoWebServer":
        """后台线程启动（测试 / 嵌入用）；绑定端口后立即可用。"""
        if self._httpd is not None:
            return self
        self._httpd = self._build()
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
            name="zcwt-web",
        )
        self._thread.start()
        return self

    def serve_forever(self) -> None:
        """在当前线程阻塞服务（CLI `zcwt serve` 用）。"""
        if self._httpd is None:
            self._httpd = self._build()
        self._httpd.serve_forever(poll_interval=0.2)

    def wait(self) -> None:
        """等待后台线程结束（配合 start() 使用）。"""
        if self._thread is not None:
            self._thread.join()

    def stop(self) -> None:
        """停止后台线程并关闭监听（配合 start() 使用）。"""
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def close(self) -> None:
        """只关闭监听套接字（serve_forever 退出后调用）。"""
        if self._httpd is not None:
            self._httpd.server_close()
            self._httpd = None
