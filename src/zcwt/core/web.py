# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""仓库服务（M8 雏形）：把本地仓库以 HTTP JSON API 与单页网页提供，可读可写。

服务端（stdlib ThreadingHTTPServer，无第三方依赖）。

读接口（GET / HEAD）：

    GET /                                    内嵌单页网页（不含仓库数据；开启鉴权时页面仍可打开）
    GET /api/auth                            鉴权模式（免鉴权）：是否需要令牌、是否启用每用户令牌、默认操作者
    GET /api/me                              当前身份：操作者、角色、权限、能否写
    GET /api/repo                            仓库概况：名称、分支、HEAD、资产数、协调服务、鉴权要求、默认操作者
    GET /api/types                           类型注册表：id / parent / 生效 mode / facets / merge
    GET /api/assets[?rev=&q=&kind=&type=&limit=&offset=]  资产列表：id / kind / type / oid / size；
                                             q 按 id 子串（不区分大小写）搜索，kind / type 过滤，limit（缺省 100，最多 500）/ offset 分页
    GET /api/assets/<id>[?rev=HEAD]          资产详情：kind、指针、meta、配方（recipe 资产）
    GET /api/assets/<id>/log[?limit=20]      该资产的提交历史
    GET /api/assets/<id>/diff[?from=&to=]    语义 diff；from 缺省为上一个改动该资产的提交
    GET /api/assets/<id>/verify[?rev=HEAD]   校验：内容资产流式校验快照，配方资产重放配方
    GET /api/assets/<id>/content[?rev=HEAD]  流式下载快照内容（先整份校验，再逐块写出）；
                                             ?inline=1 时按魔数识别 MIME（图片 / 音频 / 视频 / PDF）以内联方式返回
    GET /api/assets/<id>/preview[?rev=&max=] 预览：文本类内容返回前 max 字节文本（缺省 64 KiB，最多 1 MiB），
                                             其余返回 preview 提示（image / audio / video / pdf / none）
    GET /api/locks                           锁表（配置协调服务后读服务端；不可达时降级并带 error）
    GET /api/locks/<asset>                   单个资产的锁（未锁 404）
    GET /api/reviews[?status=…]              审阅表（同上）
    GET /api/reviews/<id>                    单条审阅（含评论与结论）
    GET /api/queue                           离线队列（只读）：仓库所在机器上 .zcwt/coord-queue.json 的条目
                                             （待重放 / 失败计数 + 每条摘要；仓库服务自身不启用离线队列，
                                             重放与清空用 zcwt coord flush / zcwt coord queue clear）

写接口（POST / PUT / DELETE）：

    PUT    /api/locks/<asset>                加锁，JSON {"reason"}（可空）
    DELETE /api/locks/<asset>                解锁
    POST   /api/reviews                      发起审阅，JSON {"asset","from","to","title"}
    POST   /api/reviews/<id>/comments        评论，JSON {"body"}
    POST   /api/reviews/<id>/decisions       结论，JSON {"verdict":"approved"|"rejected","note"}
    POST   /api/assets/<id>/content?type=&message=   提交内容：请求体为原始字节，type 必填
    POST   /api/assets/<id>/recipe           提交配方，JSON {"recipe","message"}
    POST   /api/assets/<id>/merge            合并到 HEAD，JSON {"theirs","message","base","review"}
    POST   /api/queue/flush                  重放离线队列里当前操作者自己的待重放条目，JSON {"dry_run": false}（可空）；
                                             只处理 entry.actor == 当前操作者且按 members.json 有对应权限的条目，
                                             其余 pending 条目保持原样（计入 deferred）；幂等，可重复调用；
                                             协调服务不可达时队列不变，响应 stopped=true + reason

鉴权（Bearer token，Authorization: Bearer <令牌>）有三种模式：
- 每用户登录：用户令牌文件（--users / ZCWT_WEB_USERS，缺省 <repo>/.zcwt/users.json 存在时自动启用）。
  每个用户一枚令牌，令牌绑定操作者：请求的操作者就是令牌的主人，写请求带上别的
  X-ZCWT-Actor 会被拒绝（403 actor_mismatch）；权限仍按该操作者的 members.json 角色判定。
- 共享令牌（旧方式）：--token / ZCWT_CAS_TOKEN 保护读，--write-token / ZCWT_WEB_WRITE_TOKEN 保护写
  （读也接受写令牌；未设写令牌时写沿用读令牌）；操作者取 X-ZCWT-Actor（缺省 --actor / ZCWT_USER / local）。
- 都没配置：不鉴权，操作者同样取 X-ZCWT-Actor / 默认操作者。
每用户令牌与共享令牌可以同时配置；网页本身是静态壳子，收到 401 时弹出登录 / 令牌设置栏。
配置协调服务（coord= / --coord / ZCWT_COORD_REMOTE）时锁与审阅读写服务端共享状态，
协调服务的 token 仍取 ZCWT_CAS_TOKEN。

错误统一为 {"error": 代码, "message": 说明}（合并冲突另带 conflicts）；状态码：
400（参数或版本不合法）、401（token）、403（权限不足 / 令牌与操作者不符）、404（资产 / 锁 / 审阅 / 路径不存在）、
405（方法不支持）、409（锁被占、审阅冲突、合并冲突 / 失败、没有变更可提交）、
411（缺少 Content-Length）、413（请求体过大）、422（校验 / 类型 / 内核 / 重放失败）、
500（仓库或 CAS 读写失败；离线队列文件损坏为 queue_error）、502（协调服务不可达）。
"""

from __future__ import annotations

import functools
import hmac
import json
import os
import re
import tempfile
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from zcwt.core.cas import CorruptBlobError
from zcwt.core.coord import ACTOR_HEADER, TOKEN_ENV, CoordError, OfflineQueue
from zcwt.core.kernels import KernelRegistryError, kernel_for
from zcwt.core.locks import LockError
from zcwt.core.merge import MergeConflict, MergeError, merge_asset
from zcwt.core.permissions import ACTIONS, PermissionDenied
from zcwt.core.registry import RegistryError
from zcwt.core.repo import ASSET_ID_RE, Repo, RepoError
from zcwt.core.reviews import VERDICTS, ReviewError
from zcwt.core.users import USERS_FILE, USERS_ENV, UserStore, UserStoreError, load_users
from zcwt.ir.validate import ValidationError
from zcwt.sdk.driver import DriverError

API_VERSION = "0.7"
DEFAULT_PORT = 8788
WRITE_TOKEN_ENV = "ZCWT_WEB_WRITE_TOKEN"
MAX_UPLOAD_BYTES = 64 << 20  # 内容上传请求体默认上限（64 MiB）
_PREVIEW_DEFAULT_BYTES = 65536  # /preview 文本默认最多返回 64 KiB
_PREVIEW_MAX_BYTES = 1 << 20  # /preview 文本上限 1 MiB
_ASSETS_DEFAULT_LIMIT = 100  # 资产列表每页条数缺省值
_ASSETS_MAX_LIMIT = 500  # 资产列表每页条数上限
_ASSETS_MAX_QUERY = 128  # 搜索词 q 的最大字符数
# 允许以内联方式返回（浏览器直接渲染）的 MIME；其余一律按附件下载
_INLINE_MIMES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/svg+xml",
        "audio/mpeg",
        "audio/ogg",
        "audio/wav",
        "audio/flac",
        "audio/mp4",
        "video/mp4",
        "video/webm",
        "application/pdf",
    }
)
_SVG_HEAD_RE = re.compile(rb"^\s*(?:<\?xml[^>]*>\s*)?(?:<!--.*?-->\s*)*<svg[\s>]", re.DOTALL)
_WRITE_ACTIONS = ("commit", "lock", "unlock.any", "review.open", "review.comment", "review.decide")
# 离线队列动作 → members.json 里的权限动作（网页端重放时按当前操作者的权限过滤）
_QUEUE_ACTION_PERMS = {
    "lock.acquire": "lock",
    "lock.release": "lock",
    "review.open": "review.open",
    "review.comment": "review.comment",
    "review.decide": "review.decide",
}
_REVIEW_STATUSES = ("open", "approved", "rejected")
_REVIEW_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_MAX_LOG_LIMIT = 200
_MAX_ACTOR_LEN = 128
_MAX_JSON_BYTES = 1 << 20
_DRAIN_LIMIT = 1 << 20
_STREAM_CHUNK = 65536


# ---- 内嵌单页网页 ----

_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ZCWT 仓库</title>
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
button.link{border:none;background:none;padding:0;color:var(--accent);font-weight:600;word-break:break-all;text-align:left}
input,select,textarea{font:inherit;padding:4px 8px;border:1px solid var(--border);border-radius:6px;background:var(--bg);color:var(--text)}
textarea{width:100%;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
label[hidden]{display:none}
#settings{display:flex;flex-direction:column;gap:8px;padding:10px 20px;background:var(--panel);border-bottom:1px solid var(--border)}
#settings[hidden]{display:none}
#settings .authrow{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
#settings .authrow[hidden]{display:none}
#settings label{display:flex;gap:6px;align-items:center;font-size:12px;color:var(--muted)}
#settings input{width:240px}
main{display:grid;grid-template-columns:320px minmax(0,1fr);gap:16px;max-width:1320px;margin:0 auto;padding:16px 20px}
@media (max-width:860px){main{grid-template-columns:1fr}}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:12px 14px;margin-bottom:16px}
.panel h2{font-size:13px;margin:0 0 8px;color:var(--muted);font-weight:600;letter-spacing:.02em}
.panel h3{font-size:13px;margin:14px 0 6px}
.muted{color:var(--muted)}
.err{color:var(--bad);white-space:pre-wrap}
.ok{color:var(--ok)}
.list{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:4px}
.searchrow{display:flex;gap:6px;margin-bottom:8px}
.searchrow input{flex:1;min-width:0}
.pager{display:flex;gap:8px;align-items:center;justify-content:space-between;margin-top:8px;font-size:12px;color:var(--muted)}
.pager button:disabled{opacity:.45;cursor:default}
.pager button:disabled:hover{border-color:var(--border)}
button.asset{display:flex;flex-direction:column;align-items:flex-start;width:100%;text-align:left;padding:6px 8px}
button.asset.active{border-color:var(--accent);background:rgba(47,111,235,.12)}
button.asset .name{font-weight:600;word-break:break-all}
button.asset .meta{font-size:12px;color:var(--muted)}
.row{display:flex;gap:8px;align-items:baseline;padding:3px 0;border-bottom:1px dashed var(--border);flex-wrap:wrap}
.row:last-child{border-bottom:none}
.row input{flex:1;min-width:110px}
.row .name{font-weight:600;word-break:break-all}
.row .meta{color:var(--muted);font-size:12px}
.actions{display:flex;gap:8px;flex-wrap:wrap;margin:10px 0}
.kvs{display:grid;grid-template-columns:auto 1fr;gap:2px 10px;font-size:12px}
.kv{display:contents}
.kv .k{color:var(--muted)}
.kv .v{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;word-break:break-all}
pre{margin:6px 0;padding:10px;background:var(--code);border:1px solid var(--border);border-radius:6px;overflow:auto;max-height:420px;font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
.form{display:flex;flex-direction:column;gap:6px}
.form label{display:flex;flex-direction:column;gap:2px;font-size:12px;color:var(--muted)}
.form label[hidden]{display:none}
.writes{border-top:1px dashed var(--border);margin-top:10px;padding-top:2px}
.preview{border:1px solid var(--border);border-radius:6px;padding:10px;background:var(--bg);margin:10px 0}
.preview img{display:block;max-width:100%;max-height:360px;margin:0 auto;border-radius:4px;background:repeating-conic-gradient(var(--border) 0% 25%,transparent 0% 50%) 50% / 16px 16px}
.preview audio,.preview video{display:block;width:100%;max-width:560px;margin:0 auto}
.preview iframe{display:block;width:100%;height:480px;border:1px solid var(--border);border-radius:4px;background:var(--panel)}
.preview pre{max-height:300px;margin:0}
.preview .caption{font-size:12px;color:var(--muted);margin-top:6px}
.preview .caption a{color:var(--accent)}
.model-svg{display:block;max-width:100%;height:auto;margin:0 auto}
.model-svg .body{fill:rgba(47,111,235,.10);stroke:var(--accent);stroke-width:1.5}
.model-svg .top{fill:rgba(47,111,235,.22);stroke:var(--accent);stroke-width:1.5}
.model-svg .face-top{fill:rgba(47,111,235,.26);stroke:var(--accent);stroke-width:1.5}
.model-svg .face-left{fill:rgba(47,111,235,.13);stroke:var(--accent);stroke-width:1.5}
.model-svg .face-right{fill:rgba(47,111,235,.05);stroke:var(--accent);stroke-width:1.5}
.model-svg .face-chamfer{fill:rgba(47,111,235,.19);stroke:var(--accent);stroke-width:1.5}
.model-svg .face-fillet{fill:rgba(47,111,235,.19);stroke:var(--accent);stroke-width:1.5}
.model-svg .hidden{fill:none;stroke:var(--muted);stroke-width:1;stroke-dasharray:4 4}
.model-svg .axis{fill:none;stroke:var(--muted);stroke-width:1;stroke-dasharray:4 4}
.model-svg .equator{fill:none;stroke:var(--accent);stroke-width:1.2}
.model-svg .hole{fill:var(--bg);stroke:var(--accent);stroke-width:1.5}
.model-svg .dim{fill:none;stroke:var(--muted);stroke-width:1}
.model-svg text{fill:var(--text);font:12px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
</style>
</head>
<body>
<header>
  <h1>ZCWT 仓库</h1>
  <span class="badge" id="repo-name">…</span>
  <span class="badge" id="branch"></span>
  <span class="badge" id="head"></span>
  <span class="badge" id="coord"></span>
  <span class="badge" id="actor-badge"></span>
  <span class="spacer"></span>
  <button id="settings-toggle">令牌 / 操作者</button>
  <button id="refresh">刷新</button>
</header>
<div id="settings" hidden>
  <div id="settings-login" class="authrow" hidden>
    <label>访问令牌 <input id="login-token" type="password" placeholder="zcwt user add 生成的个人令牌" autocomplete="off"></label>
    <button id="login-btn">登录</button>
    <button id="logout-btn" hidden>退出登录</button>
    <span id="login-note" class="muted"></span>
  </div>
  <div id="settings-shared" class="authrow">
    <label>读取令牌 <input id="set-token" type="password" placeholder="--token / ZCWT_CAS_TOKEN" autocomplete="off"></label>
    <label>写入令牌 <input id="set-write-token" type="password" placeholder="--write-token / ZCWT_WEB_WRITE_TOKEN" autocomplete="off"></label>
    <label>操作者 <input id="set-actor" placeholder="--actor / ZCWT_USER（缺省 local）" autocomplete="off"></label>
    <button id="set-save">保存</button>
    <span class="muted">令牌只保存在本机浏览器；写操作优先用写入令牌，没有则用读取令牌。</span>
  </div>
  <button id="set-close">收起</button>
</div>
<main>
  <div>
    <section class="panel">
      <h2>资产</h2>
      <div class="searchrow">
        <input id="asset-q" type="search" placeholder="按 id 搜索（不区分大小写）" autocomplete="off">
        <select id="asset-kind">
          <option value="">全部</option>
          <option value="recipe">配方</option>
          <option value="content">内容</option>
        </select>
      </div>
      <ul class="list" id="assets"></ul>
      <div class="pager">
        <button id="asset-prev" disabled>上一页</button>
        <span id="asset-page"></span>
        <button id="asset-next" disabled>下一页</button>
      </div>
    </section>
    <section class="panel">
      <h2>提交资产</h2>
      <div class="form">
        <label>资产 id <input id="sub-asset" placeholder="如 paper-001" autocomplete="off"></label>
        <label>方式
          <select id="sub-kind"><option value="content">内容（文件）</option><option value="recipe">配方（JSON）</option></select>
        </label>
        <label id="sub-type-row">类型 <select id="sub-type"></select></label>
        <label>消息 <input id="sub-message" placeholder="提交说明（可选）" autocomplete="off"></label>
        <label id="sub-file-row">内容文件 <input id="sub-file" type="file"></label>
        <label id="sub-recipe-row" hidden>配方 JSON <textarea id="sub-recipe" rows="6" spellcheck="false" placeholder='{"nodes": [...]}'></textarea></label>
        <button id="sub-submit">提交</button>
        <div id="sub-out"></div>
      </div>
    </section>
    <section class="panel"><h2>锁</h2><div id="locks" class="muted">加载中…</div></section>
    <section class="panel"><h2>审阅</h2><div id="reviews" class="muted">加载中…</div></section>
    <section class="panel"><h2>离线队列</h2><div id="queue" class="muted">加载中…</div><div id="queue-out"></div></section>
  </div>
  <div>
    <section class="panel" id="detail"><p class="muted">从左侧选择一个资产。</p></section>
    <section class="panel" id="review-detail" hidden></section>
  </div>
</main>
<script>
"use strict";
const KEYS = { token: "zcwt-web-token", write: "zcwt-web-write-token", actor: "zcwt-web-actor" };
let token = localStorage.getItem(KEYS.token) || "";
let writeToken = localStorage.getItem(KEYS.write) || "";
let actor = localStorage.getItem(KEYS.actor) || "";
let currentAsset = null;
let currentReview = null;
let userMode = false;   // 服务端启用了每用户登录令牌（/api/auth 的 user_tokens）
let me = null;          // /api/me 的当前身份
let previewUrl = null;  // 当前预览的 object URL（切换资产时释放）
const ASSET_PAGE = 50;  // 左侧资产列表每页条数
const assetView = { q: "", kind: "", offset: 0, total: 0 };  // 资产列表的搜索 / 过滤 / 分页状态
let assetQueryTimer = null;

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

function store(key, value) {
  if (value) localStorage.setItem(key, value); else localStorage.removeItem(key);
}

function showSettings() {
  $("set-token").value = token;
  $("set-write-token").value = writeToken;
  $("set-actor").value = actor;
  $("settings").hidden = false;
  $("settings-login").hidden = !userMode;
  $("settings-shared").hidden = userMode;
  $("settings-toggle").textContent = userMode ? "登录" : "令牌 / 操作者";
  if (userMode) $("logout-btn").hidden = !me;
}

function authHeaders(write) {
  const headers = {};
  if (userMode) {
    // 每用户登录：只带个人令牌，操作者由服务端按令牌绑定，不再发 X-ZCWT-Actor
    if (token) headers.Authorization = "Bearer " + token;
    return headers;
  }
  const t = write ? (writeToken || token) : (token || writeToken);
  if (t) headers.Authorization = "Bearer " + t;
  if (actor) headers["X-ZCWT-Actor"] = actor;
  return headers;
}

async function api(path, opts) {
  opts = opts || {};
  const method = opts.method || "GET";
  const write = method !== "GET" && method !== "HEAD";
  const headers = authHeaders(write);
  const init = { method, headers, cache: "no-store" };
  if (opts.json !== undefined) {
    headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.json);
  } else if (opts.body !== undefined) {
    init.body = opts.body;
  }
  let resp;
  try { resp = await fetch(path, init); } catch (err) { throw new Error("网络错误：" + err.message); }
  if (resp.status === 401) {
    showSettings();
    if (userMode) throw new Error("未登录或登录已失效（401），请用个人访问令牌登录");
    throw new Error(write ? "需要写入令牌（401），请在设置里填写" : "需要访问令牌（401），请在设置里填写");
  }
  let data = null;
  try { data = await resp.json(); } catch (err) { data = null; }
  if (!resp.ok) {
    const e = new Error((data && (data.message || data.error)) || ("HTTP " + resp.status));
    e.status = resp.status;
    e.data = data;
    throw e;
  }
  return data;
}

function showError(out, err) { out.replaceChildren(el("p", { class: "err" }, err.message || String(err))); }

function describeMe(m) {
  if (!m) return "未登录";
  const role = m.role || (m.single_user ? "单用户" : "未登记");
  return "登录为 " + m.actor + " · " + role + (m.kind === "shared" ? " · 共享令牌" : "") + (m.can_write ? "" : " · 只读");
}

async function loadAuth() {
  try {
    const data = await api("/api/auth");
    userMode = !!data.user_tokens;
    $("settings-toggle").textContent = userMode ? "登录" : "令牌 / 操作者";
    if (userMode && !token) {
      $("login-note").textContent = "用 zcwt user add 生成的个人访问令牌登录；操作者与令牌绑定。";
      showSettings();
    }
  } catch (err) { /* 没有 /api/auth 时按共享令牌模式处理 */ }
}

async function loadMe() {
  me = null;
  if (!userMode) return;
  try {
    const data = await api("/api/me");
    me = data;
    $("login-note").textContent = describeMe(data) + "；令牌只保存在本机浏览器";
    $("logout-btn").hidden = false;
    $("login-token").value = "";
  } catch (err) {
    $("login-note").textContent = err.message;
    $("logout-btn").hidden = true;
  }
}

async function loadInfo() {
  try {
    const info = await api("/api/repo");
    $("repo-name").textContent = info.repo || "";
    $("branch").textContent = info.branch || "(分离头指针)";
    $("head").textContent = info.head ? info.head.slice(0, 12) : "(无提交)";
    $("coord").textContent = info.coord ? "协调服务 " + info.coord : "本地协调状态";
    if (userMode) {
      $("actor-badge").textContent = describeMe(me);
    } else {
      $("actor-badge").textContent = "操作者 " + (actor || info.default_actor || "local");
      const needRead = info.token_required && !token && !writeToken;
      const needWrite = info.separate_write_token && !writeToken;
      if (needRead || needWrite) showSettings();
    }
  } catch (err) {
    if (err.status === 401) {
      if (userMode) $("actor-badge").textContent = "未登录";
    } else {
      $("repo-name").textContent = err.message;
    }
  }
}

async function loadTypes() {
  const sel = $("sub-type");
  try {
    const data = await api("/api/types");
    const prev = sel.value;
    sel.replaceChildren();
    for (const t of data.types) {
      sel.append(el("option", { value: t.id }, t.id + "（" + t.mode + " · merge " + t.merge + "）"));
    }
    if (prev) sel.value = prev;
  } catch (err) { /* 401 时设置栏已弹出，保存令牌后重新加载 */ }
}

function assetListQuery() {
  // 服务端分页 + 搜索：q 按 id 子串（不区分大小写），kind 过滤配方 / 内容
  const params = new URLSearchParams();
  params.set("limit", String(ASSET_PAGE));
  params.set("offset", String(assetView.offset));
  if (assetView.q) params.set("q", assetView.q);
  if (assetView.kind) params.set("kind", assetView.kind);
  return "/api/assets?" + params.toString();
}

async function loadAssets() {
  const ul = $("assets");
  ul.replaceChildren();
  try {
    const data = await api(assetListQuery());
    assetView.total = data.total;
    $("asset-page").textContent = data.total
      ? "第 " + (data.offset + 1) + "–" + (data.offset + data.assets.length) + " 条 / 共 " + data.total + " 条"
      : "共 0 条";
    $("asset-prev").disabled = data.offset <= 0;
    $("asset-next").disabled = !data.has_more;
    if (!data.assets.length) {
      const filtered = data.query && (data.query.q || data.query.kind || data.query.type);
      ul.append(el("li", { class: "muted" }, filtered ? "（没有匹配的资产）" : "（暂无资产）"));
      return;
    }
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

function bindAssetList() {
  const q = $("asset-q");
  q.addEventListener("input", () => {
    // 输入停顿 200ms 再查，避免每敲一个字就发一次请求；条件变化后回到第一页
    clearTimeout(assetQueryTimer);
    assetQueryTimer = setTimeout(() => {
      assetView.q = q.value.trim();
      assetView.offset = 0;
      loadAssets();
    }, 200);
  });
  $("asset-kind").addEventListener("change", (ev) => {
    assetView.kind = ev.target.value;
    assetView.offset = 0;
    loadAssets();
  });
  $("asset-prev").addEventListener("click", () => {
    assetView.offset = Math.max(0, assetView.offset - ASSET_PAGE);
    loadAssets();
  });
  $("asset-next").addEventListener("click", () => {
    assetView.offset += ASSET_PAGE;
    loadAssets();
  });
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
        el("button", { class: "link", onclick: () => selectReview(r.id) }, r.id + " " + r.asset),
        el("span", { class: "meta" }, r.status + " · " + r.author + " · " + r.from + ".." + r.to + (r.title ? " · " + r.title : ""))));
    }
  } catch (err) {
    box.append(el("p", { class: "err" }, err.message));
  }
}

async function loadQueue() {
  const box = $("queue");
  box.replaceChildren();
  try {
    const data = await api("/api/queue");
    if (data.error) box.append(el("p", { class: "err" }, data.error));
    const entries = data.entries || [];
    if (!entries.length) {
      if (!data.error) box.append(el("p", { class: "muted" }, "（离线队列为空）"));
      return;
    }
    // 条目由本机 CLI 写入；网页只能重放「自己的」待重放条目，清空仍需在本机执行 CLI
    box.append(el("p", { class: "muted" }, "待重放 " + data.pending + " 条 · 失败 " + data.failed +
      " 条 · 重放只处理当前操作者自己的条目（幂等，可重复执行）；也可在本机执行 zcwt coord flush，zcwt coord queue clear --failed 清除失败条目"));
    if (data.pending) {
      box.append(el("div", { class: "actions" },
        el("button", { onclick: () => flushQueue(true) }, "试运行"),
        el("button", { onclick: () => flushQueue(false) }, "重放我的条目")));
    }
    for (const e of entries) {
      const status = e.status === "pending" ? "待重放" : (e.status === "failed" ? "失败" : e.status);
      box.append(el("div", { class: "row" },
        el("span", { class: "name" }, e.id + " · " + e.action),
        el("span", { class: "meta" }, status + " · " + e.actor + " · " + e.summary +
          (e.attempts ? " · 尝试 " + e.attempts + " 次" : "")),
        e.last_error ? el("span", { class: "err" }, e.last_error) : null));
    }
  } catch (err) {
    box.append(el("p", { class: "err" }, err.message));
  }
}

const FLUSH_LABELS = { ok: "成功", skipped: "已生效", failed: "失败", pending: "未处理" };

function renderFlushResult(out, data) {
  out.replaceChildren();
  const parts = [
    "成功 " + data.ok + "（已生效跳过 " + data.skipped + "）",
    "失败 " + data.failed,
    "仍待处理 " + data.pending,
  ];
  if (data.deferred) parts.push("未重放（他人的条目或无权限）" + data.deferred);
  const head = (data.dry_run ? "试运行（未执行）：将重放 " + data.items.length + " 条 · " : "") + parts.join("，");
  out.append(el("p", { class: (data.failed || data.stopped) ? "err" : "ok" }, head));
  if (data.stopped) out.append(el("p", { class: "err" }, "已停止：" + data.reason));
  for (const item of data.items) {
    out.append(el("div", { class: "row" },
      el("span", { class: "name" }, item.id + " · " + item.action),
      el("span", { class: "meta" }, (FLUSH_LABELS[item.outcome] || item.outcome) + " · " + item.actor +
        " · " + item.summary + (item.detail ? " · " + item.detail : ""))));
  }
}

async function flushQueue(dryRun) {
  const out = $("queue-out");
  out.replaceChildren(el("p", { class: "muted" }, dryRun ? "试运行中…" : "重放中…"));
  try {
    const data = await api("/api/queue/flush", { method: "POST", json: { dry_run: !!dryRun } });
    renderFlushResult(out, data);
    loadQueue();
    loadLocks();
    loadReviews();
  } catch (err) {
    showError(out, err);
  }
}

function kv(label, value) {
  return el("div", { class: "kv" }, el("span", { class: "k" }, label), el("span", { class: "v" }, value));
}

function assetPath(id, action) {
  return "/api/assets/" + encodeURIComponent(id) + (action ? "/" + action : "");
}

async function selectAsset(id) {
  currentAsset = id;
  releasePreview();
  document.querySelectorAll("button.asset").forEach((b) => b.classList.toggle("active", b.dataset.id === id));
  const box = $("detail");
  box.replaceChildren(el("p", { class: "muted" }, "加载中…"));
  try {
    const detail = await api(assetPath(id));
    renderDetail(detail);
  } catch (err) {
    box.replaceChildren(el("p", { class: "err" }, err.message));
  }
}

function renderDetail(detail) {
  const box = $("detail");
  const out = el("div", {});
  const wout = el("div", { id: "write-out" });
  const kindLabel = detail.kind === "recipe" ? "recipe" : (detail.type || "content");
  const actions = el("div", { class: "actions" },
    el("button", { onclick: () => runLog(detail, out) }, "日志"),
    el("button", { onclick: () => runDiff(detail, out) }, "与上一版对比"),
    el("button", { onclick: () => runVerify(detail, out) }, "校验"),
    el("button", { onclick: () => download(detail.id).catch((err) => showError(out, err)) }, "下载内容"));
  const writes = el("div", { class: "writes" },
    el("h3", {}, "加锁 / 解锁"),
    el("div", { class: "row" },
      el("input", { id: "lock-reason", placeholder: "加锁原因（可选）", autocomplete: "off" }),
      el("button", { onclick: () => lockAsset(detail, wout) }, "加锁"),
      el("button", { onclick: () => unlockAsset(detail, wout) }, "解锁")),
    el("h3", {}, "发起审阅"),
    el("div", { class: "row" },
      el("input", { id: "rev-from", value: "HEAD~1", placeholder: "from", autocomplete: "off" }),
      el("input", { id: "rev-to", value: "HEAD", placeholder: "to", autocomplete: "off" }),
      el("input", { id: "rev-title", placeholder: "标题（可选）", autocomplete: "off" }),
      el("button", { onclick: () => openReview(detail, wout) }, "发起审阅")),
    el("h3", {}, "合并到当前 HEAD"),
    el("div", { class: "row" },
      el("input", { id: "merge-theirs", placeholder: "theirs：要合并的版本（分支 / sha）", autocomplete: "off" }),
      el("input", { id: "merge-review", placeholder: "审阅 id（manual 策略需要，可选）", autocomplete: "off" }),
      el("input", { id: "merge-message", placeholder: "合并说明（可选）", autocomplete: "off" }),
      el("button", { onclick: () => mergeAsset(detail, wout) }, "合并")),
    el("div", { class: "actions" },
      el("button", { onclick: () => fillSubmit(detail) }, "在左侧提交新版本")),
    wout);
  const pbox = el("div", { class: "preview", id: "preview" }, el("p", { class: "muted" }, "加载预览…"));
  box.replaceChildren(
    el("h2", {}, detail.id + "  ", el("span", { class: "badge" }, kindLabel)),
    el("div", { class: "kvs" },
      kv("oid", detail.pointer.oid || ""),
      kv("size", String(detail.pointer.size)),
      kv("version", detail.pointer.version || "")),
    pbox,
    actions,
    out,
    writes,
    el("h3", {}, detail.kind === "recipe" ? "配方" : "元数据"),
    el("pre", {}, JSON.stringify(detail.kind === "recipe" ? detail.recipe : detail.meta, null, 2)));
  loadPreview(detail, pbox);
}

// ---- 预览：文本、图片 / 音频 / 视频 / PDF（内联内容）、配方模型（圆柱 / 长方体 / 回转体 SVG） ----

function releasePreview() {
  if (previewUrl) {
    URL.revokeObjectURL(previewUrl);
    previewUrl = null;
  }
}

async function fetchPreviewBlob(asset) {
  const resp = await fetch(assetPath(asset, "content") + "?inline=1", { headers: authHeaders(false), cache: "no-store" });
  if (resp.status === 401) { showSettings(); throw new Error("需要访问令牌（401）"); }
  if (!resp.ok) {
    let message = "加载预览失败：HTTP " + resp.status;
    try { const data = await resp.json(); message = data.message || data.error || message; } catch (err) { /* 非 JSON */ }
    throw new Error(message);
  }
  return resp.blob();
}

async function loadPreview(detail, box) {
  try {
    if (detail.kind === "recipe") {
      const model = modelFromRecipe(detail.recipe);
      const node = model && {
        box: renderBox,
        cylinder: renderCylinder,
        sphere: renderSphere,
        torus: renderTorus,
        tube: renderTube,
        stepped_cylinder: renderSteppedCylinder,
        stepped_box: renderSteppedBox,
        box_with_hole: renderBoxWithHole,
        chamfered_cylinder: renderChamferedCylinder,
        chamfered_box: renderChamferedBox,
        filleted_cylinder: renderFilletedCylinder,
        filleted_box: renderFilletedBox,
      }[model.shape];
      if (node) {
        box.replaceChildren(node(model));
        return;
      }
      box.replaceChildren(el("p", { class: "muted" }, "该配方暂无内嵌预览（目前只支持单草图 + feature.extrude 的圆柱 / 长方体，单草图 + feature.revolve 的球 / 圆环 / 圆管 / 圆柱，以及演示内核可解析的倒角（feature.chamfer）/ 圆角（feature.fillet）与布尔（bool.union 叠放 / bool.cut 通孔 / bool.intersect 求交）多特征配方）。"));
      return;
    }
    const p = await api(assetPath(detail.id, "preview"));
    if (currentAsset !== detail.id) return;
    if (p.preview === "text") {
      const text = p.text || "";
      const kids = [el("pre", {}, text.length ? text : "（空内容）")];
      if (p.truncated) {
        kids.push(el("div", { class: "caption" }, "只显示前 " + p.limit + " 字节（共 " + p.size + " 字节）；完整内容请下载。"));
      } else {
        kids.push(el("div", { class: "caption" }, "文本预览 · " + p.size + " 字节 · 类型 " + (p.type || "?")));
      }
      box.replaceChildren(...kids);
      return;
    }
    if (p.preview === "image" || p.preview === "audio" || p.preview === "video") {
      const blob = await fetchPreviewBlob(detail.id);
      if (currentAsset !== detail.id) return;
      releasePreview();
      previewUrl = URL.createObjectURL(blob);
      // 注意标签名：图片是 img，不是 image（createElement("image") 得到的是未知元素）
      const tag = p.preview === "image" ? "img" : p.preview;
      const media = el(tag, {
        src: previewUrl,
        alt: detail.id,
        controls: tag === "img" ? undefined : "",
        preload: tag === "img" ? undefined : "metadata",
      });
      media.addEventListener("error", () => {
        if (currentAsset !== detail.id) return;
        box.replaceChildren(el("p", { class: "muted" }, "浏览器无法解码该内容（识别为 " + (blob.type || "未知格式") + "）；可下载后查看。"));
      });
      box.replaceChildren(media, el("div", { class: "caption" }, (blob.type || "application/octet-stream") + " · " + p.size + " 字节 · 类型 " + (p.type || "?")));
      return;
    }
    if (p.preview === "pdf") {
      // PDF 交给浏览器内置阅读器：Blob URL 放进 iframe（Blob 不带 CSP 头，sandbox 策略不影响阅读器）
      const blob = await fetchPreviewBlob(detail.id);
      if (currentAsset !== detail.id) return;
      releasePreview();
      previewUrl = URL.createObjectURL(blob);
      const frame = el("iframe", { class: "pdf", src: previewUrl, title: detail.id + "（PDF 预览）" });
      const open = el("a", { href: previewUrl, target: "_blank", rel: "noopener" }, "在新标签页打开");
      box.replaceChildren(frame, el("div", { class: "caption" },
        "application/pdf · " + p.size + " 字节 · 类型 " + (p.type || "?") + "；浏览器不能内嵌显示时可", open, "或下载后查看。"));
      return;
    }
    box.replaceChildren(el("p", { class: "muted" }, "暂无内嵌预览（" + (p.type || detail.kind) + "，" + p.size + " 字节）；可下载后查看。"));
  } catch (err) {
    box.replaceChildren(el("p", { class: "err" }, err.message || String(err)));
  }
}

function paramValue(recipe, value) {
  // 参数字面量，或 "@name" 引用 recipe.parameters 里的具名参数（与内核解析规则一致）
  if (typeof value === "string" && value.startsWith("@")) {
    const name = value.slice(1);
    const def = (recipe.parameters || []).find((p) => p && p.name === name);
    return def ? Number(def.value) : NaN;
  }
  return Number(value);
}

function sketchCenterX(recipe, sketch) {
  // 草图圆心的 x 坐标：旋转体草图位于含轴平面，x 是到旋转轴（x = 0 的 Z 轴）的径向坐标；
  // center 缺省 [0, 0]，元素可写 @name 引用具名参数（与内核 _center_x 一致）
  const raw = sketch.params && sketch.params.center;
  if (raw === undefined || raw === null) return 0;
  if (!Array.isArray(raw) || raw.length !== 2) return NaN;
  const x = paramValue(recipe, raw[0]), y = paramValue(recipe, raw[1]);
  return Number.isFinite(x) && Number.isFinite(y) ? x : NaN;
}

function revolveSpec(spec) {
  // 回转体（规则与演示内核 _revolve 一致）：圆 → 球体 / 圆环；矩形 → 圆柱 / 圆管；与轴相交等非法情况返回 null
  const cx = spec.cx;
  if (spec.shape === "circle") {
    const radius = spec.radius, d = Math.abs(cx);
    if (d <= 1e-9) return { shape: "sphere", radius };            // 圆心在轴上 → 球体
    if (d <= radius) return null;                                  // 与轴相交：内核报错，不画
    return { shape: "torus", major_radius: d, minor_radius: radius };  // 圆心离轴 → 圆环
  }
  const width = spec.width, height = spec.height;
  let inner = cx - width / 2, outer = cx + width / 2;
  if (outer <= 0) { inner = -outer; outer = -inner; }              // 矩形在轴左侧：镜像到右侧
  if (inner < -1e-9) return null;                                  // 跨轴：内核报错，不画
  if (inner <= 1e-9) return { shape: "cylinder", radius: outer, height };  // 内缘贴轴 → 实心圆柱
  return { shape: "tube", outer_radius: outer, inner_radius: inner, height };
}

function chamferSpec(base, size) {
  // 倒角（规则与演示内核 _chamfer 一致）：圆柱倒角上圆边 → 倒角圆柱；长方体倒角四条竖边 → 倒角长方体；
  // 尺寸过大或其他类型的实体（内核报错）返回 null
  if (base.shape === "cylinder") {
    if (size >= base.radius - 1e-9 || size >= base.height - 1e-9) return null;
    return { shape: "chamfered_cylinder", radius: base.radius, height: base.height, chamfer: size };
  }
  if (base.shape === "box") {
    if (size >= Math.min(base.width, base.height) / 2 - 1e-9) return null;
    return { shape: "chamfered_box", width: base.width, height: base.height, depth: base.depth, chamfer: size };
  }
  return null;
}

function filletSpec(base, radius) {
  // 圆角（规则与演示内核 _fillet 一致）：圆柱圆角上圆边 → 圆角圆柱；长方体圆角四条竖边 → 圆角长方体；
  // 半径过大或其他类型的实体（内核报错）返回 null
  if (base.shape === "cylinder") {
    if (radius >= base.radius - 1e-9 || radius >= base.height - 1e-9) return null;
    return { shape: "filleted_cylinder", radius: base.radius, height: base.height, fillet: radius };
  }
  if (base.shape === "box") {
    if (radius >= Math.min(base.width, base.height) / 2 - 1e-9) return null;
    return { shape: "filleted_box", width: base.width, height: base.height, depth: base.depth, fillet: radius };
  }
  return null;
}

function booleanSpec(op, a, b) {
  // 布尔（规则与演示内核 _union / _cut / _intersect 一致）；内核会拒绝的组合返回 null。
  // 演示内核里拉伸 / 旋转得到的实体都同轴：并 = b 叠在 a 上面；差 = 同轴圆柱打通孔（工具高 ≥ 基体高、孔在基体内部）；
  // 交 = 结果取较小者（圆柱 ∩ 圆柱 / 长方体 ∩ 长方体 / 圆柱 ∩ 长方体 → 内切圆柱）
  if (op === "bool.intersect") {
    if (a.shape === "cylinder" && b.shape === "cylinder") {
      return { shape: "cylinder", radius: Math.min(a.radius, b.radius), height: Math.min(a.height, b.height) };
    }
    if (a.shape === "box" && b.shape === "box") {
      return { shape: "box", width: Math.min(a.width, b.width), height: Math.min(a.height, b.height), depth: Math.min(a.depth, b.depth) };
    }
    const cylinder = a.shape === "cylinder" ? a : b.shape === "cylinder" ? b : null;
    const box = a.shape === "box" ? a : b.shape === "box" ? b : null;
    if (cylinder && box) {
      return { shape: "cylinder", radius: Math.min(cylinder.radius, box.width / 2, box.height / 2), height: Math.min(cylinder.height, box.depth) };
    }
    return null;
  }
  if (op === "bool.union") {
    if (a.shape === "cylinder" && b.shape === "cylinder") {
      return { shape: "stepped_cylinder", steps: [{ radius: a.radius, height: a.height }, { radius: b.radius, height: b.height }] };
    }
    if (a.shape === "box" && b.shape === "box") {
      return { shape: "stepped_box", steps: [
        { width: a.width, height: a.height, depth: a.depth },
        { width: b.width, height: b.height, depth: b.depth },
      ] };
    }
    return null;
  }
  if (op === "bool.cut") {
    if (a.shape === "box" && b.shape === "cylinder") {
      if (b.height < a.depth - 1e-9 || b.radius >= Math.min(a.width, a.height) / 2 - 1e-9) return null;
      return { shape: "box_with_hole", width: a.width, height: a.height, depth: a.depth, hole_radius: b.radius };
    }
    if (a.shape === "cylinder" && b.shape === "cylinder") {
      if (b.height < a.height - 1e-9 || b.radius >= a.radius - 1e-9) return null;
      return { shape: "tube", outer_radius: a.radius, inner_radius: b.radius, height: a.height };
    }
    return null;
  }
  return null;
}

function recipeSpec(recipe) {
  // 按节点顺序求值（与演示内核 CylinderKernel.execute 的规则一致），返回输出节点的几何 spec：
  // 支持 sketch.circle / sketch.rectangle、feature.extrude / feature.revolve、feature.chamfer / feature.fillet、bool.union / bool.cut / bool.intersect；
  // 遇到不支持的算子或不合法参数（内核会报错的配方）返回 null——内核会拒绝的配方不画。
  if (!recipe || !Array.isArray(recipe.nodes)) return null;
  const shapes = {};
  const positive = (v) => typeof v === "number" && Number.isFinite(v) && v > 0;
  const solid = (s) => s && s.shape !== "circle" && s.shape !== "rectangle";
  for (const node of recipe.nodes) {
    if (!node || typeof node.id !== "string") return null;
    const p = node.params || {};
    const inputs = Array.isArray(node.inputs) ? node.inputs : [];
    let spec = null;
    if (node.op === "sketch.circle") {
      const radius = paramValue(recipe, p.radius), cx = sketchCenterX(recipe, node);
      if (positive(radius) && Number.isFinite(cx)) spec = { shape: "circle", radius, cx };
    } else if (node.op === "sketch.rectangle") {
      const width = paramValue(recipe, p.width), height = paramValue(recipe, p.height), cx = sketchCenterX(recipe, node);
      if (positive(width) && positive(height) && Number.isFinite(cx)) spec = { shape: "rectangle", width, height, cx };
    } else if (node.op === "feature.extrude") {
      const base = inputs.length === 1 ? shapes[inputs[0]] : null;
      const depth = paramValue(recipe, p.depth);
      if (base && base.shape === "circle" && positive(depth)) spec = { shape: "cylinder", radius: base.radius, height: depth };
      else if (base && base.shape === "rectangle" && positive(depth)) spec = { shape: "box", width: base.width, height: base.height, depth };
    } else if (node.op === "feature.revolve") {
      const base = inputs.length === 1 ? shapes[inputs[0]] : null;
      const axis = p.axis === undefined ? "Z" : p.axis;               // 缺省 Z；只支持绕 Z 轴
      const angle = p.angle === undefined ? 360 : paramValue(recipe, p.angle);  // 缺省 360；只支持整周
      if (base && (base.shape === "circle" || base.shape === "rectangle") &&
          typeof axis === "string" && axis.toUpperCase() === "Z" && angle === 360) spec = revolveSpec(base);
    } else if (node.op === "feature.chamfer") {
      const base = inputs.length === 1 ? shapes[inputs[0]] : null;
      const size = paramValue(recipe, p.size);
      if (solid(base) && positive(size)) spec = chamferSpec(base, size);
    } else if (node.op === "feature.fillet") {
      const base = inputs.length === 1 ? shapes[inputs[0]] : null;
      const radius = paramValue(recipe, p.radius);
      if (solid(base) && positive(radius)) spec = filletSpec(base, radius);
    } else if (node.op === "bool.union" || node.op === "bool.cut" || node.op === "bool.intersect") {
      const a = inputs.length === 2 ? shapes[inputs[0]] : null, b = inputs.length === 2 ? shapes[inputs[1]] : null;
      if (solid(a) && solid(b)) spec = booleanSpec(node.op, a, b);
    } else {
      continue;  // 演示内核不支持的算子：跳过该节点（与内核 execute 的 continue 一致）
    }
    if (!spec) return null;
    shapes[node.id] = spec;
  }
  const output = typeof recipe.output === "string" ? shapes[recipe.output] : null;
  return output || null;
}

function modelFromRecipe(recipe) {
  // 配方 → 渲染模型：单草图 + 拉伸 / 旋转的两节点配方，以及带 feature.chamfer / feature.fillet / bool.union / bool.cut / bool.intersect 的多特征配方
  const spec = recipeSpec(recipe);
  if (!spec) return null;
  const units = (recipe.asset && recipe.asset.units) || "";
  if (spec.shape === "box") return { shape: "box", w: spec.width, h: spec.height, d: spec.depth, units };
  if (spec.shape === "cylinder") return { shape: "cylinder", r: spec.radius, h: spec.height, units };
  if (spec.shape === "chamfered_cylinder") return { shape: "chamfered_cylinder", r: spec.radius, h: spec.height, c: spec.chamfer, units };
  if (spec.shape === "chamfered_box") return { shape: "chamfered_box", w: spec.width, h: spec.height, d: spec.depth, c: spec.chamfer, units };
  if (spec.shape === "filleted_cylinder") return { shape: "filleted_cylinder", r: spec.radius, h: spec.height, f: spec.fillet, units };
  if (spec.shape === "filleted_box") return { shape: "filleted_box", w: spec.width, h: spec.height, d: spec.depth, f: spec.fillet, units };
  if (spec.shape === "sphere") return { shape: "sphere", r: spec.radius, units };
  if (spec.shape === "torus") return { shape: "torus", R: spec.major_radius, r: spec.minor_radius, units };
  if (spec.shape === "tube") return { shape: "tube", outer: spec.outer_radius, inner: spec.inner_radius, h: spec.height, units };
  if (spec.shape === "stepped_cylinder") return { shape: "stepped_cylinder", steps: spec.steps.map((s) => ({ r: s.radius, h: s.height })), units };
  if (spec.shape === "stepped_box") return { shape: "stepped_box", steps: spec.steps.map((s) => ({ w: s.width, h: s.height, d: s.depth })), units };
  if (spec.shape === "box_with_hole") return { shape: "box_with_hole", w: spec.width, h: spec.height, d: spec.depth, r: spec.hole_radius, units };
  return null;
}

function svgEl(tag, attrs, ...children) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, String(v));
  for (const child of children) node.append(child);
  return node;
}

function renderCylinder(model) {
  // 等轴测投影：底圆 (r cos t, r sin t, 0)，顶圆在 z = h；只画可见轮廓 + 高度 / 半径标注。
  // 先按模型尺寸算世界坐标，再整体缩放到像素坐标（SVG 内文字保持 12px）。
  const { r, h, units } = model;
  const rx0 = r * Math.cos(Math.PI / 6) * Math.SQRT2;  // 椭圆长半轴 ≈ 1.2247 r
  const ry0 = r * Math.sin(Math.PI / 6) * Math.SQRT2;  // 短半轴 ≈ 0.7071 r
  const padL = 90, padR = 18, padT = 26, padB = 14;    // 像素
  const w0 = 2 * rx0, h0 = h + 2 * ry0;
  const k = Math.min(340 / (w0 + padL + padR), 300 / (h0 + padT + padB));  // 世界单位 → 像素
  const rx = rx0 * k, ry = ry0 * k, H = h * k;
  const width = Math.round(w0 * k + padL + padR);
  const height = Math.round(h0 * k + padT + padB);
  const cx = padL + rx;          // 轴线 x
  const cyTop = padT + ry;       // 顶面圆心 y
  const cyBase = cyTop + H;      // 底面圆心 y
  const f = (v) => String(Math.round(v * 10) / 10);
  const unit = units ? " " + units : "";
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "圆柱预览 r=" + f(r) + " h=" + f(h),
  });
  svg.append(svgEl("title", {}, "圆柱 r=" + f(r) + unit + " h=" + f(h) + unit));
  // 被遮挡的底面后半弧
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + f(cx - rx) + " " + f(cyBase) + " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx + rx) + " " + f(cyBase),
  }));
  // 柱身：左轮廓 + 底面可见前半弧 + 右轮廓
  svg.append(svgEl("path", {
    class: "body",
    d: "M " + f(cx - rx) + " " + f(cyTop) + " L " + f(cx - rx) + " " + f(cyBase) +
       " A " + f(rx) + " " + f(ry) + " 0 0 0 " + f(cx + rx) + " " + f(cyBase) + " L " + f(cx + rx) + " " + f(cyTop) + " Z",
  }));
  svg.append(svgEl("ellipse", { class: "top", cx: f(cx), cy: f(cyTop), rx: f(rx), ry: f(ry) }));
  // 高度标注：左侧尺寸线
  const dx = cx - rx - 20;
  svg.append(svgEl("path", {
    class: "dim",
    d: "M " + f(dx) + " " + f(cyTop) + " L " + f(dx) + " " + f(cyBase) +
       " M " + f(dx - 5) + " " + f(cyTop) + " L " + f(dx + 5) + " " + f(cyTop) +
       " M " + f(dx - 5) + " " + f(cyBase) + " L " + f(dx + 5) + " " + f(cyBase),
  }));
  svg.append(svgEl("text", { x: f(dx - 6), y: f(cyTop + H / 2), "text-anchor": "end", "dominant-baseline": "middle" }, "h = " + f(h) + unit));
  // 半径标注：顶面圆心到椭圆右端
  svg.append(svgEl("path", { class: "dim", d: "M " + f(cx) + " " + f(cyTop) + " L " + f(cx + rx) + " " + f(cyTop) }));
  svg.append(svgEl("text", { x: f(cx + rx / 2), y: f(cyTop - ry - 7), "text-anchor": "middle" }, "r = " + f(r) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（圆柱）：r = " + f(r) + "，h = " + f(h) + (units ? "（" + units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图"));
}

function renderBox(model) {
  // 等轴测投影：底面矩形 x∈[0,w]、y∈[0,h]，沿 z 拉伸 d；相机在 (+x, +y, +z) 方向，
  // 可见顶面、左面（y = h）与右面（x = w），被遮挡的三条底边（从原点出发）用虚线。
  // 屏幕坐标（未缩放）：X = (x - y)·cos30，Y = (x + y)·sin30 - z；先算世界坐标再整体缩放到像素，文字保持 12px。
  const { w, h, d, units } = model;
  const c = Math.cos(Math.PI / 6), s = Math.sin(Math.PI / 6);
  const P = (x, y, z) => [(x - y) * c, (x + y) * s - z];
  const v000 = P(0, 0, 0), v100 = P(w, 0, 0), v010 = P(0, h, 0), v110 = P(w, h, 0);
  const v001 = P(0, 0, d), v101 = P(w, 0, d), v011 = P(0, h, d), v111 = P(w, h, d);
  const padL = 56, padR = 64, padT = 26, padB = 40;  // 像素：给尺寸标注留位置
  const w0 = (w + h) * c, h0 = d + (w + h) * s;
  const k = Math.min(340 / (w0 + padL + padR), 300 / (h0 + padT + padB));  // 世界单位 → 像素
  const width = Math.round(w0 * k + padL + padR);
  const height = Math.round(h0 * k + padT + padB);
  const X0 = padL + h * c * k;  // 世界 (0,0,*) 的屏幕 x（最左点是 (0,h,*)）
  const Y0 = padT + d * k;      // 世界 (0,0,d) 的屏幕 y（最高点是顶面后角）
  const S = (p) => [X0 + p[0] * k, Y0 + p[1] * k];
  const f = (v) => String(Math.round(v * 10) / 10);
  const pt = (p) => f(S(p)[0]) + " " + f(S(p)[1]);
  const poly = (...pts) => "M " + pts.map(pt).join(" L ") + " Z";
  const mid = (a, b) => [(S(a)[0] + S(b)[0]) / 2, (S(a)[1] + S(b)[1]) / 2];
  const unit = units ? " " + units : "";
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "长方体预览 w=" + f(w) + " h=" + f(h) + " d=" + f(d),
  });
  svg.append(svgEl("title", {}, "长方体 w=" + f(w) + unit + " h=" + f(h) + unit + " d=" + f(d) + unit));
  // 被遮挡的三条底边
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + pt(v000) + " L " + pt(v100) + " M " + pt(v000) + " L " + pt(v010) + " M " + pt(v000) + " L " + pt(v001),
  }));
  // 三个可见面：左面（y = h）、右面（x = w）、顶面（z = d）
  svg.append(svgEl("path", { class: "face-left", d: poly(v010, v110, v111, v011) }));
  svg.append(svgEl("path", { class: "face-right", d: poly(v100, v110, v111, v101) }));
  svg.append(svgEl("path", { class: "face-top", d: poly(v001, v101, v111, v011) }));
  // 尺寸标注：w 沿左面底边（向外侧左下方），h 沿右面底边（向右下方），d 在正面竖边右侧
  const mw = mid(v010, v110), mh = mid(v100, v110), md = mid(v110, v111);
  svg.append(svgEl("text", { x: f(mw[0] - 8), y: f(mw[1] + 18), "text-anchor": "end" }, "w = " + f(w) + unit));
  svg.append(svgEl("text", { x: f(mh[0] + 8), y: f(mh[1] + 18), "text-anchor": "start" }, "h = " + f(h) + unit));
  svg.append(svgEl("text", { x: f(md[0] + 10), y: f(md[1] - 8), "text-anchor": "start", "dominant-baseline": "middle" }, "d = " + f(d) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（长方体）：w = " + f(w) + "，h = " + f(h) + "，d = " + f(d) + (units ? "（" + units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图"));
}

function renderSphere(model) {
  // 球体（圆心在轴上的圆绕 Z 轴整周旋转）：正投影圆 + 赤道椭圆（前半实线、后半虚线）+ 竖直旋转轴 + 半径标注
  const { r, units } = model;
  const R = 100, ry = R * 0.28;                     // 半径映射为 100px
  const padT = 26, padB = 20, padX = 90;
  const width = 2 * R + 2 * padX, height = 2 * R + padT + padB;
  const cx = padX + R, cy = padT + R;
  const f = (v) => String(Math.round(v * 10) / 10);
  const unit = units ? " " + units : "";
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "球体预览 r=" + f(r),
  });
  svg.append(svgEl("title", {}, "球体 r=" + f(r) + unit));
  svg.append(svgEl("path", { class: "axis", d: "M " + f(cx) + " " + f(cy - R - 14) + " L " + f(cx) + " " + f(cy + R + 14) }));
  svg.append(svgEl("circle", { class: "body", cx: f(cx), cy: f(cy), r: f(R) }));
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + f(cx - R) + " " + f(cy) + " A " + f(R) + " " + f(ry) + " 0 0 1 " + f(cx + R) + " " + f(cy),
  }));
  svg.append(svgEl("path", {
    class: "equator",
    d: "M " + f(cx - R) + " " + f(cy) + " A " + f(R) + " " + f(ry) + " 0 0 0 " + f(cx + R) + " " + f(cy),
  }));
  svg.append(svgEl("path", { class: "dim", d: "M " + f(cx) + " " + f(cy) + " L " + f(cx + R) + " " + f(cy) }));
  svg.append(svgEl("text", { x: f(cx + R / 2), y: f(cy - 8), "text-anchor": "middle" }, "r = " + f(r) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（球体）：r = " + f(r) + (units ? "（" + units + "）" : "") + "；由 IR 参数直接绘制的示意图"));
}

function renderTorus(model) {
  // 圆环（圆心离轴的圆绕 Z 轴整周旋转）：沿 Z 轴向下看的俯视图——外轮廓圆（R + r）、内孔圆（R − r）、
  // 虚线中心圆（R），标注大半径 R 与小半径 r
  const { R: major, r: minor, units } = model;
  const scale = 100 / (major + minor);              // 外轮廓映射为 100px
  const Ro = 100, Ri = (major - minor) * scale, Rm = major * scale;
  const padT = 26, padB = 20, padX = 110;
  const width = 2 * Ro + 2 * padX, height = 2 * Ro + padT + padB;
  const cx = padX + Ro, cy = padT + Ro;
  const f = (v) => String(Math.round(v * 10) / 10);
  const unit = units ? " " + units : "";
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "圆环预览 R=" + f(major) + " r=" + f(minor),
  });
  svg.append(svgEl("title", {}, "圆环 R=" + f(major) + unit + " r=" + f(minor) + unit));
  svg.append(svgEl("circle", { class: "body", cx: f(cx), cy: f(cy), r: f(Ro) }));
  svg.append(svgEl("circle", { class: "hole", cx: f(cx), cy: f(cy), r: f(Ri) }));
  svg.append(svgEl("circle", { class: "hidden", cx: f(cx), cy: f(cy), r: f(Rm) }));
  // 大半径 R：中心到中心圆右端；小半径 r：中心圆顶点到外轮廓顶点
  svg.append(svgEl("path", { class: "dim", d: "M " + f(cx) + " " + f(cy) + " L " + f(cx + Rm) + " " + f(cy) }));
  svg.append(svgEl("text", { x: f(cx + Rm / 2), y: f(cy - 8), "text-anchor": "middle" }, "R = " + f(major) + unit));
  svg.append(svgEl("path", { class: "dim", d: "M " + f(cx) + " " + f(cy - Rm) + " L " + f(cx) + " " + f(cy - Ro) }));
  svg.append(svgEl("text", { x: f(cx + 8), y: f(cy - (Rm + Ro) / 2), "text-anchor": "start", "dominant-baseline": "middle" }, "r = " + f(minor) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（圆环）：R = " + f(major) + "，r = " + f(minor) + (units ? "（" + units + "）" : "") + "；沿 Z 轴俯视的示意图"));
}

function renderTube(model) {
  // 圆管（内缘离轴的矩形绕 Z 轴整周旋转）：与圆柱相同的等轴测投影（外轮廓 r = outer），
  // 顶面画成圆环（evenodd：外椭圆 + 内椭圆），孔内可见内壁，标注高度 h、外半径 R 与内半径 r
  const { outer, inner, h, units } = model;
  const rx0 = outer * Math.cos(Math.PI / 6) * Math.SQRT2;
  const ry0 = outer * Math.sin(Math.PI / 6) * Math.SQRT2;
  const padL = 90, padR = 96, padT = 30, padB = 14;
  const w0 = 2 * rx0, h0 = h + 2 * ry0;
  const k = Math.min(340 / (w0 + padL + padR), 300 / (h0 + padT + padB));
  const rx = rx0 * k, ry = ry0 * k, H = h * k;
  const width = Math.round(w0 * k + padL + padR);
  const height = Math.round(h0 * k + padT + padB);
  const cx = padL + rx;
  const cyTop = padT + ry;
  const cyBase = cyTop + H;
  const rix = inner / outer * rx, riy = inner / outer * ry;
  const hd = Math.min(riy * 1.3, H * 0.4);          // 孔内可见内壁的深度
  const f = (v) => String(Math.round(v * 10) / 10);
  const unit = units ? " " + units : "";
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "圆管预览 R=" + f(outer) + " r=" + f(inner) + " h=" + f(h),
  });
  svg.append(svgEl("title", {}, "圆管 R=" + f(outer) + unit + " r=" + f(inner) + unit + " h=" + f(h) + unit));
  // 被遮挡的底面后半弧
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + f(cx - rx) + " " + f(cyBase) + " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx + rx) + " " + f(cyBase),
  }));
  // 外柱身
  svg.append(svgEl("path", {
    class: "body",
    d: "M " + f(cx - rx) + " " + f(cyTop) + " L " + f(cx - rx) + " " + f(cyBase) +
       " A " + f(rx) + " " + f(ry) + " 0 0 0 " + f(cx + rx) + " " + f(cyBase) + " L " + f(cx + rx) + " " + f(cyTop) + " Z",
  }));
  // 孔内可见内壁：内孔顶椭圆的后半弧到下沉 hd 的同一段弧之间的区域
  svg.append(svgEl("path", {
    class: "top",
    d: "M " + f(cx - rix) + " " + f(cyTop) + " A " + f(rix) + " " + f(riy) + " 0 0 1 " + f(cx + rix) + " " + f(cyTop) +
       " L " + f(cx + rix) + " " + f(cyTop + hd) +
       " A " + f(rix) + " " + f(riy) + " 0 0 0 " + f(cx - rix) + " " + f(cyTop + hd) + " Z",
  }));
  // 顶面圆环：外椭圆 + 内椭圆，evenodd 挖出内孔
  svg.append(svgEl("path", {
    class: "top",
    "fill-rule": "evenodd",
    d: "M " + f(cx - rx) + " " + f(cyTop) + " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx + rx) + " " + f(cyTop) +
       " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx - rx) + " " + f(cyTop) + " Z" +
       " M " + f(cx - rix) + " " + f(cyTop) + " A " + f(rix) + " " + f(riy) + " 0 0 0 " + f(cx + rix) + " " + f(cyTop) +
       " A " + f(rix) + " " + f(riy) + " 0 0 0 " + f(cx - rix) + " " + f(cyTop) + " Z",
  }));
  // 高度标注：左侧尺寸线
  const dx = cx - rx - 20;
  svg.append(svgEl("path", {
    class: "dim",
    d: "M " + f(dx) + " " + f(cyTop) + " L " + f(dx) + " " + f(cyBase) +
       " M " + f(dx - 5) + " " + f(cyTop) + " L " + f(dx + 5) + " " + f(cyTop) +
       " M " + f(dx - 5) + " " + f(cyBase) + " L " + f(dx + 5) + " " + f(cyBase),
  }));
  svg.append(svgEl("text", { x: f(dx - 6), y: f(cyTop + H / 2), "text-anchor": "end", "dominant-baseline": "middle" }, "h = " + f(h) + unit));
  // 外半径 R（顶面圆心到外椭圆右端）与内半径 r（圆心到内椭圆右端）
  svg.append(svgEl("path", { class: "dim", d: "M " + f(cx) + " " + f(cyTop) + " L " + f(cx + rx) + " " + f(cyTop) }));
  svg.append(svgEl("text", { x: f(cx + rx / 2), y: f(cyTop - ry - 7), "text-anchor": "middle" }, "R = " + f(outer) + unit));
  svg.append(svgEl("text", { x: f(cx + rx + 10), y: f(cyTop + 4), "text-anchor": "start", "dominant-baseline": "middle" }, "r = " + f(inner) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（圆管）：R = " + f(outer) + "，r = " + f(inner) + "，h = " + f(h) + (units ? "（" + units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图"));
}

function renderSteppedCylinder(model) {
  // 阶梯轴（同轴圆柱自下而上叠放，bool.union）：与圆柱相同的等轴测投影。
  // 每段画柱身 + 顶面：最上段顶面是整椭圆；下一段更细时顶面是圆环（evenodd）；下一段更粗时顶面被上一段挡住不画。
  // 左侧标注总高 H，右侧逐段标注 r / h
  const steps = model.steps;
  const c = Math.cos(Math.PI / 6), s = Math.sin(Math.PI / 6);
  const total = steps.reduce((acc, st) => acc + st.h, 0);
  const rmax = Math.max(...steps.map((st) => st.r));
  const rx0 = rmax * c * Math.SQRT2, ry0 = rmax * s * Math.SQRT2;
  const padL = 90, padR = 150, padT = 30, padB = 14;
  const w0 = 2 * rx0, h0 = total + 2 * ry0;
  const k = Math.min(340 / (w0 + padL + padR), 300 / (h0 + padT + padB));
  const rxOf = (r) => r * c * Math.SQRT2 * k, ryOf = (r) => r * s * Math.SQRT2 * k;
  const width = Math.round(w0 * k + padL + padR);
  const height = Math.round(h0 * k + padT + padB);
  const cx = padL + rxOf(rmax);
  const cyTop = padT + ryOf(rmax);                // 最高处（顶面）椭圆圆心
  const cyAt = (z) => cyTop + (total - z) * k;     // 高度 z 处的椭圆圆心
  const f = (v) => String(Math.round(v * 10) / 10);
  const unit = unitsOf(model);
  const ellipse = (rx, ry, cy) =>
    "M " + f(cx - rx) + " " + f(cy) + " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx + rx) + " " + f(cy) +
    " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx - rx) + " " + f(cy) + " Z";
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "阶梯轴预览 " + steps.map((st, i) => "r" + (i + 1) + "=" + f(st.r) + " h" + (i + 1) + "=" + f(st.h)).join(" "),
  });
  svg.append(svgEl("title", {}, "阶梯轴 " + steps.map((st, i) => "r" + (i + 1) + "=" + f(st.r) + unit + " h" + (i + 1) + "=" + f(st.h) + unit).join(" ")));
  const r0 = steps[0].r, cyBase = cyAt(0);
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + f(cx - rxOf(r0)) + " " + f(cyBase) + " A " + f(rxOf(r0)) + " " + f(ryOf(r0)) + " 0 0 1 " + f(cx + rxOf(r0)) + " " + f(cyBase),
  }));
  let z = 0;
  steps.forEach((st, i) => {
    const rx = rxOf(st.r), ry = ryOf(st.r), yTop = cyAt(z + st.h), yBase = cyAt(z);
    svg.append(svgEl("path", {
      class: "body",
      d: "M " + f(cx - rx) + " " + f(yTop) + " L " + f(cx - rx) + " " + f(yBase) +
         " A " + f(rx) + " " + f(ry) + " 0 0 0 " + f(cx + rx) + " " + f(yBase) + " L " + f(cx + rx) + " " + f(yTop) + " Z",
    }));
    const next = steps[i + 1];
    if (!next) {
      svg.append(svgEl("ellipse", { class: "top", cx: f(cx), cy: f(yTop), rx: f(rx), ry: f(ry) }));
    } else if (next.r < st.r) {
      svg.append(svgEl("path", {
        class: "top",
        "fill-rule": "evenodd",
        d: ellipse(rx, ry, yTop) + " " + ellipse(rxOf(next.r), ryOf(next.r), yTop),
      }));
    }
    z += st.h;
  });
  // 总高标注：左侧尺寸线
  const dx = cx - rxOf(rmax) - 20;
  svg.append(svgEl("path", {
    class: "dim",
    d: "M " + f(dx) + " " + f(cyTop) + " L " + f(dx) + " " + f(cyBase) +
       " M " + f(dx - 5) + " " + f(cyTop) + " L " + f(dx + 5) + " " + f(cyTop) +
       " M " + f(dx - 5) + " " + f(cyBase) + " L " + f(dx + 5) + " " + f(cyBase),
  }));
  svg.append(svgEl("text", { x: f(dx - 6), y: f(cyTop + total * k / 2), "text-anchor": "end", "dominant-baseline": "middle" }, "H = " + f(total) + unit));
  // 逐段标注：右侧，放在每段柱身的高度中点
  z = 0;
  steps.forEach((st, i) => {
    const yTop = cyAt(z + st.h), yBase = cyAt(z);
    svg.append(svgEl("text", { x: f(cx + rxOf(rmax) + 10), y: f((yTop + yBase) / 2), "text-anchor": "start", "dominant-baseline": "middle" },
      "r" + (i + 1) + " = " + f(st.r) + "，h" + (i + 1) + " = " + f(st.h)));
    z += st.h;
  });
  const parts = steps.map((st, i) => "第 " + (i + 1) + " 段 r = " + f(st.r) + "，h = " + f(st.h)).join("；");
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（阶梯轴）：" + parts + "，总高 H = " + f(total) + (model.units ? "（" + model.units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图"));
}

function renderSteppedBox(model) {
  // 阶梯块（同轴长方体自下而上叠放，bool.union）：与长方体相同的等轴测投影（相机在 +x +y +z 方向），
  // 但各段以原点为中心。自下而上逐段画左面（y = +h/2）、右面（x = +w/2）与顶面（z = 上表面）；
  // 最底一段画被遮挡的三条底边（虚线），底段标注 w / h，各段尺寸见说明文字
  const steps = model.steps;
  const c = Math.cos(Math.PI / 6), s = Math.sin(Math.PI / 6);
  const P = (x, y, z) => [(x - y) * c, (x + y) * s - z];
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  let z0 = 0;
  const boxes = steps.map((st) => {
    const b = { w: st.w, h: st.h, d: st.d, z: z0, z1: z0 + st.d };
    z0 += st.d;
    for (const x of [-st.w / 2, st.w / 2]) for (const y of [-st.h / 2, st.h / 2]) for (const z of [b.z, b.z1]) {
      const p = P(x, y, z);
      minX = Math.min(minX, p[0]); maxX = Math.max(maxX, p[0]);
      minY = Math.min(minY, p[1]); maxY = Math.max(maxY, p[1]);
    }
    return b;
  });
  const padL = 56, padR = 64, padT = 26, padB = 40;
  const k = Math.min(340 / (maxX - minX + padL + padR), 300 / (maxY - minY + padT + padB));
  const width = Math.round((maxX - minX) * k + padL + padR);
  const height = Math.round((maxY - minY) * k + padT + padB);
  const S = (p) => [padL + (p[0] - minX) * k, padT + (p[1] - minY) * k];
  const f = (v) => String(Math.round(v * 10) / 10);
  const pt = (p) => f(S(p)[0]) + " " + f(S(p)[1]);
  const poly = (...pts) => "M " + pts.map(pt).join(" L ") + " Z";
  const mid = (a, b) => [(S(a)[0] + S(b)[0]) / 2, (S(a)[1] + S(b)[1]) / 2];
  const unit = unitsOf(model);
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "阶梯块预览 " + boxes.map((b, i) => "w" + (i + 1) + "=" + f(b.w) + " h" + (i + 1) + "=" + f(b.h) + " d" + (i + 1) + "=" + f(b.d)).join(" "),
  });
  svg.append(svgEl("title", {}, "阶梯块 " + boxes.map((b, i) => "w" + (i + 1) + "=" + f(b.w) + unit + " h" + (i + 1) + "=" + f(b.h) + unit + " d" + (i + 1) + "=" + f(b.d) + unit).join(" ")));
  // 被遮挡的三条底边（最底一段）
  const b0 = boxes[0], X0 = b0.w / 2, Y0 = b0.h / 2;
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + pt(P(-X0, -Y0, b0.z)) + " L " + pt(P(X0, -Y0, b0.z)) +
       " M " + pt(P(-X0, -Y0, b0.z)) + " L " + pt(P(-X0, Y0, b0.z)) +
       " M " + pt(P(-X0, -Y0, b0.z)) + " L " + pt(P(-X0, -Y0, b0.z1)),
  }));
  for (const b of boxes) {
    const X = b.w / 2, Y = b.h / 2;
    svg.append(svgEl("path", { class: "face-left", d: poly(P(-X, Y, b.z), P(X, Y, b.z), P(X, Y, b.z1), P(-X, Y, b.z1)) }));
    svg.append(svgEl("path", { class: "face-right", d: poly(P(X, -Y, b.z), P(X, Y, b.z), P(X, Y, b.z1), P(X, -Y, b.z1)) }));
    svg.append(svgEl("path", { class: "face-top", d: poly(P(-X, -Y, b.z1), P(X, -Y, b.z1), P(X, Y, b.z1), P(-X, Y, b.z1)) }));
  }
  // 尺寸标注：底段 w 沿左面底边（向左下），h 沿右面底边（向右下）
  const mw = mid(P(-X0, Y0, b0.z), P(X0, Y0, b0.z)), mh = mid(P(X0, -Y0, b0.z), P(X0, Y0, b0.z));
  svg.append(svgEl("text", { x: f(mw[0] - 8), y: f(mw[1] + 18), "text-anchor": "end" }, "w = " + f(b0.w) + unit));
  svg.append(svgEl("text", { x: f(mh[0] + 8), y: f(mh[1] + 18), "text-anchor": "start" }, "h = " + f(b0.h) + unit));
  const parts = boxes.map((b, i) => "第 " + (i + 1) + " 段 w = " + f(b.w) + "，h = " + f(b.h) + "，d = " + f(b.d)).join("；");
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（阶梯块）：" + parts + (model.units ? "（" + model.units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图"));
}

function renderBoxWithHole(model) {
  // 带通孔的长方体（长方体 − 同轴圆柱，bool.cut）：与长方体相同的等轴测投影；
  // 顶面用 evenodd 挖出椭圆孔口，孔内画可见的后半圈孔壁；标注 w / h / d 与孔半径 r
  const { w, h, d, r, units } = model;
  const c = Math.cos(Math.PI / 6), s = Math.sin(Math.PI / 6);
  const P = (x, y, z) => [(x - y) * c, (x + y) * s - z];
  const v000 = P(0, 0, 0), v100 = P(w, 0, 0), v010 = P(0, h, 0), v110 = P(w, h, 0);
  const v001 = P(0, 0, d), v101 = P(w, 0, d), v011 = P(0, h, d), v111 = P(w, h, d);
  const padL = 56, padR = 64, padT = 26, padB = 40;
  const w0 = (w + h) * c, h0 = d + (w + h) * s;
  const k = Math.min(340 / (w0 + padL + padR), 300 / (h0 + padT + padB));
  const width = Math.round(w0 * k + padL + padR);
  const height = Math.round(h0 * k + padT + padB);
  const X0 = padL + h * c * k;
  const Y0 = padT + d * k;
  const S = (p) => [X0 + p[0] * k, Y0 + p[1] * k];
  const f = (v) => String(Math.round(v * 10) / 10);
  const pt = (p) => f(S(p)[0]) + " " + f(S(p)[1]);
  const poly = (...pts) => "M " + pts.map(pt).join(" L ") + " Z";
  const mid = (a, b) => [(S(a)[0] + S(b)[0]) / 2, (S(a)[1] + S(b)[1]) / 2];
  const unit = units ? " " + units : "";
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "带孔长方体预览 w=" + f(w) + " h=" + f(h) + " d=" + f(d) + " r=" + f(r),
  });
  svg.append(svgEl("title", {}, "带孔长方体 w=" + f(w) + unit + " h=" + f(h) + unit + " d=" + f(d) + unit + " 孔半径 r=" + f(r) + unit));
  // 被遮挡的三条底边
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + pt(v000) + " L " + pt(v100) + " M " + pt(v000) + " L " + pt(v010) + " M " + pt(v000) + " L " + pt(v001),
  }));
  svg.append(svgEl("path", { class: "face-left", d: poly(v010, v110, v111, v011) }));
  svg.append(svgEl("path", { class: "face-right", d: poly(v100, v110, v111, v101) }));
  // 孔口椭圆（顶面平面内的圆在等轴测投影下仍是轴对齐椭圆）：圆心在顶面中心
  const hc = S(P(w / 2, h / 2, d));
  const hrx = r * c * Math.SQRT2 * k, hry = r * s * Math.SQRT2 * k;
  const hd = Math.min(hry * 1.3, d * k * 0.4);   // 孔内可见孔壁的深度
  const ellipse = () =>
    "M " + f(hc[0] - hrx) + " " + f(hc[1]) + " A " + f(hrx) + " " + f(hry) + " 0 0 1 " + f(hc[0] + hrx) + " " + f(hc[1]) +
    " A " + f(hrx) + " " + f(hry) + " 0 0 1 " + f(hc[0] - hrx) + " " + f(hc[1]) + " Z";
  // 孔内可见内壁：孔口后半弧下沉 hd
  svg.append(svgEl("path", {
    class: "top",
    d: "M " + f(hc[0] - hrx) + " " + f(hc[1]) + " A " + f(hrx) + " " + f(hry) + " 0 0 1 " + f(hc[0] + hrx) + " " + f(hc[1]) +
       " L " + f(hc[0] + hrx) + " " + f(hc[1] + hd) +
       " A " + f(hrx) + " " + f(hry) + " 0 0 0 " + f(hc[0] - hrx) + " " + f(hc[1] + hd) + " Z",
  }));
  // 顶面：平行四边形 + 孔口椭圆，evenodd 挖空
  svg.append(svgEl("path", { class: "face-top", "fill-rule": "evenodd", d: poly(v001, v101, v111, v011) + " " + ellipse() }));
  // 尺寸标注：w / h / d 与 r
  const mw = mid(v010, v110), mh = mid(v100, v110), md = mid(v110, v111);
  svg.append(svgEl("text", { x: f(mw[0] - 8), y: f(mw[1] + 18), "text-anchor": "end" }, "w = " + f(w) + unit));
  svg.append(svgEl("text", { x: f(mh[0] + 8), y: f(mh[1] + 18), "text-anchor": "start" }, "h = " + f(h) + unit));
  svg.append(svgEl("text", { x: f(md[0] + 10), y: f(md[1] - 8), "text-anchor": "start", "dominant-baseline": "middle" }, "d = " + f(d) + unit));
  svg.append(svgEl("path", { class: "dim", d: "M " + f(hc[0]) + " " + f(hc[1]) + " L " + f(hc[0] + hrx) + " " + f(hc[1]) }));
  svg.append(svgEl("text", { x: f(hc[0] + hrx / 2), y: f(hc[1] - 7), "text-anchor": "middle" }, "r = " + f(r) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（带孔平板）：w = " + f(w) + "，h = " + f(h) + "，d = " + f(d) + "，孔半径 r = " + f(r) + (units ? "（" + units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图"));
}

function renderChamferedBox(model) {
  // 倒角长方体（长方体四条竖边倒角，feature.chamfer）：与长方体相同的等轴测投影（相机在 +x +y +z 方向），
  // 横截面是切去四个直角的正八边形（各切角边长为 c）。可见面：左面（y = +h/2，x 从 −w/2 + c 到 w/2 − c）、
  // 右面（x = +w/2，y 从 −h/2 + c 到 h/2 − c）、(+x, +y) 角的倒角面与顶面（八边形）；
  // 另两条朝向相机的倒角面在此投影下恰好侧对相机（投影成一条竖线，不画）。被遮挡的五条底边用虚线；
  // 标注 w / h / d 与倒角尺寸 c
  const { w, h, d, c, units } = model;
  const X = w / 2, Y = h / 2;
  const c30 = Math.cos(Math.PI / 6), s30 = Math.sin(Math.PI / 6);
  const P = (x, y, z) => [(x - y) * c30, (x + y) * s30 - z];
  // 横截面八边形的 8 个顶点（自 (+x, −y) 角起逆时针）：右上角（+x, +y）切掉后留下 (X − c, Y) 与 (X, Y − c)
  const ring = [
    [X - c, -Y], [X, -Y + c], [X, Y - c], [X - c, Y],
    [-X + c, Y], [-X, Y - c], [-X, -Y + c], [-X + c, -Y],
  ];
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (const [x, y] of ring) for (const z of [0, d]) {
    const p = P(x, y, z);
    minX = Math.min(minX, p[0]); maxX = Math.max(maxX, p[0]);
    minY = Math.min(minY, p[1]); maxY = Math.max(maxY, p[1]);
  }
  const padL = 56, padR = 64, padT = 26, padB = 40;
  const k = Math.min(340 / (maxX - minX + padL + padR), 300 / (maxY - minY + padT + padB));
  const width = Math.round((maxX - minX) * k + padL + padR);
  const height = Math.round((maxY - minY) * k + padT + padB);
  const S = (p) => [padL + (p[0] - minX) * k, padT + (p[1] - minY) * k];
  const f = (v) => String(Math.round(v * 10) / 10);
  const pt = (p) => f(S(p)[0]) + " " + f(S(p)[1]);
  const poly = (...pts) => "M " + pts.map(pt).join(" L ") + " Z";
  const mid = (a, b) => [(S(a)[0] + S(b)[0]) / 2, (S(a)[1] + S(b)[1]) / 2];
  const unit = unitsOf(model);
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "倒角长方体预览 w=" + f(w) + " h=" + f(h) + " d=" + f(d) + " c=" + f(c),
  });
  svg.append(svgEl("title", {}, "倒角长方体 w=" + f(w) + unit + " h=" + f(h) + unit + " d=" + f(d) + unit + " 倒角 c=" + f(c) + unit));
  // 被遮挡的五条底边（底面上不属于 +y 面、+x 面与 (+x, +y) 倒角面的边）
  const b0 = (i) => P(ring[i][0], ring[i][1], 0);
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + pt(b0(0)) + " L " + pt(b0(1)) + " M " + pt(b0(4)) + " L " + pt(b0(5)) +
       " M " + pt(b0(5)) + " L " + pt(b0(6)) + " M " + pt(b0(6)) + " L " + pt(b0(7)) +
       " M " + pt(b0(7)) + " L " + pt(b0(0)),
  }));
  // 可见面：左面（y = +Y）、右面（x = +X）、(+x, +y) 倒角面、顶面（八边形）
  svg.append(svgEl("path", { class: "face-left", d: poly(P(-X + c, Y, 0), P(X - c, Y, 0), P(X - c, Y, d), P(-X + c, Y, d)) }));
  svg.append(svgEl("path", { class: "face-right", d: poly(P(X, -Y + c, 0), P(X, Y - c, 0), P(X, Y - c, d), P(X, -Y + c, d)) }));
  svg.append(svgEl("path", { class: "face-chamfer", d: poly(P(X - c, Y, 0), P(X, Y - c, 0), P(X, Y - c, d), P(X - c, Y, d)) }));
  svg.append(svgEl("path", { class: "face-top", d: poly(...ring.map(([x, y]) => P(x, y, d))) }));
  // 尺寸标注：w 沿左面底边（向外侧左下方），h 沿右面底边（向右下方），d 在 (+x, +y − c) 竖边右侧，c 在倒角面左侧
  const mw = mid(P(-X + c, Y, 0), P(X - c, Y, 0)), mh = mid(P(X, -Y + c, 0), P(X, Y - c, 0));
  const md = mid(P(X, Y - c, 0), P(X, Y - c, d));
  const mc = mid(P(X - c, Y, d / 2), P(X, Y - c, d / 2));
  svg.append(svgEl("text", { x: f(mw[0] - 8), y: f(mw[1] + 18), "text-anchor": "end" }, "w = " + f(w) + unit));
  svg.append(svgEl("text", { x: f(mh[0] + 8), y: f(mh[1] + 18), "text-anchor": "start" }, "h = " + f(h) + unit));
  svg.append(svgEl("text", { x: f(md[0] + 10), y: f(md[1] - 8), "text-anchor": "start", "dominant-baseline": "middle" }, "d = " + f(d) + unit));
  svg.append(svgEl("text", { x: f(mc[0] - 12), y: f(mc[1] + 4), "text-anchor": "end", "dominant-baseline": "middle" }, "c = " + f(c) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（倒角长方体）：w = " + f(w) + "，h = " + f(h) + "，d = " + f(d) + "，倒角 c = " + f(c) + (units ? "（" + units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图（倒角四条竖边）"));
}

function renderChamferedCylinder(model) {
  // 倒角圆柱（feature.chamfer 倒角上圆边）：与圆柱相同的等轴测投影。柱身（半径 r）画到 z = h − c，
  // 其上是高 c 的圆台，顶面缩为半径 r − c 的椭圆；标注 h、r（z = h − c 处的圆）与倒角尺寸 c
  const { r, h, c, units } = model;
  const rx0 = r * Math.cos(Math.PI / 6) * Math.SQRT2;
  const ry0 = r * Math.sin(Math.PI / 6) * Math.SQRT2;
  const padL = 90, padR = 76, padT = 30, padB = 14;
  const w0 = 2 * rx0, h0 = h + 2 * ry0;
  const k = Math.min(340 / (w0 + padL + padR), 300 / (h0 + padT + padB));
  const rx = rx0 * k, ry = ry0 * k, H = h * k, C = c * k;
  const rtx = rx * (r - c) / r, rty = ry * (r - c) / r;   // 顶面椭圆（半径 r − c）
  const width = Math.round(w0 * k + padL + padR);
  const height = Math.round(h0 * k + padT + padB);
  const cx = padL + rx;
  const cyTop = padT + rty;         // 顶面圆心 y
  const cyEdge = cyTop + C;         // 圆台下沿（半径 r）圆心 y
  const cyBase = cyTop + H;         // 底面圆心 y
  const f = (v) => String(Math.round(v * 10) / 10);
  const unit = unitsOf(model);
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "倒角圆柱预览 r=" + f(r) + " h=" + f(h) + " c=" + f(c),
  });
  svg.append(svgEl("title", {}, "倒角圆柱 r=" + f(r) + unit + " h=" + f(h) + unit + " 倒角 c=" + f(c) + unit));
  // 被遮挡的底面后半弧
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + f(cx - rx) + " " + f(cyBase) + " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx + rx) + " " + f(cyBase),
  }));
  // 柱身 + 圆台：左侧轮廓（圆台斜线 → 柱身竖线）+ 顶面椭圆前半弧 + 右侧轮廓 + 底面可见前半弧
  // （前半弧从右端 (cx + rx) 走到左端：sweep = 1 才经过底面圆心下方；sweep = 0 会画成被遮挡的后半弧）
  svg.append(svgEl("path", {
    class: "body",
    d: "M " + f(cx - rx) + " " + f(cyEdge) + " L " + f(cx - rtx) + " " + f(cyTop) +
       " A " + f(rtx) + " " + f(rty) + " 0 0 0 " + f(cx + rtx) + " " + f(cyTop) +
       " L " + f(cx + rx) + " " + f(cyEdge) + " L " + f(cx + rx) + " " + f(cyBase) +
       " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx - rx) + " " + f(cyBase) + " Z",
  }));
  svg.append(svgEl("ellipse", { class: "top", cx: f(cx), cy: f(cyTop), rx: f(rtx), ry: f(rty) }));
  // 高度标注：左侧尺寸线
  const dx = cx - rx - 20;
  svg.append(svgEl("path", {
    class: "dim",
    d: "M " + f(dx) + " " + f(cyTop) + " L " + f(dx) + " " + f(cyBase) +
       " M " + f(dx - 5) + " " + f(cyTop) + " L " + f(dx + 5) + " " + f(cyTop) +
       " M " + f(dx - 5) + " " + f(cyBase) + " L " + f(dx + 5) + " " + f(cyBase),
  }));
  svg.append(svgEl("text", { x: f(dx - 6), y: f(cyTop + H / 2), "text-anchor": "end", "dominant-baseline": "middle" }, "h = " + f(h) + unit));
  // 半径 r：z = h − c 处（圆台下沿）圆心到外椭圆右端；倒角 c：右侧圆台轮廓旁
  svg.append(svgEl("path", { class: "dim", d: "M " + f(cx) + " " + f(cyEdge) + " L " + f(cx + rx) + " " + f(cyEdge) }));
  svg.append(svgEl("text", { x: f(cx + rx / 2), y: f(cyEdge + 15), "text-anchor": "middle" }, "r = " + f(r) + unit));
  svg.append(svgEl("text", { x: f(cx + rx + 8), y: f((cyTop + cyEdge) / 2), "text-anchor": "start", "dominant-baseline": "middle" }, "c = " + f(c) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（倒角圆柱）：r = " + f(r) + "，h = " + f(h) + "，倒角 c = " + f(c) + (units ? "（" + units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图（倒角上圆边）"));
}

function renderFilletedBox(model) {
  // 圆角长方体（长方体四条竖边圆角，feature.fillet）：与长方体相同的等轴测投影（相机在 +x +y +z 方向），
  // 横截面是四角内缩为半径 f 圆弧的圆角矩形。可见面：左面（y = +h/2，x 从 −w/2 + f 到 w/2 − f）、
  // 右面（x = +w/2，y 从 −h/2 + f 到 h/2 − f）、(+x, +y) 角整段圆角面（1/4 圆柱面，法向都朝向相机）、
  // (+x, −y) 角与 (−x, +y) 角朝向相机的半段圆角面（以投影轮廓线为界），以及顶面（圆角矩形）。
  // 圆弧用折线近似；被遮挡的底边用虚线；标注 w / h / d 与圆角半径 f
  const { w, h, d, units } = model;
  const fr = model.f;
  const X = w / 2, Y = h / 2;
  const c30 = Math.cos(Math.PI / 6), s30 = Math.sin(Math.PI / 6);
  const P = (x, y, z) => [(x - y) * c30, (x + y) * s30 - z];
  const N = 8;   // 每段 1/4 圆弧的折线段数
  // 四个圆角圆弧（自 (+x, −y) 角起绕截面一周）：圆心 (cx, cy)、角度 a0 → a1（弧度）
  const corners = [
    [X - fr, -Y + fr, -Math.PI / 2, 0],
    [X - fr, Y - fr, 0, Math.PI / 2],
    [-X + fr, Y - fr, Math.PI / 2, Math.PI],
    [-X + fr, -Y + fr, Math.PI, Math.PI * 1.5],
  ];
  // 圆角圆弧上的点（世界坐标 xy）；z 为高度，缺省 0
  const arc = (c, a0, a1, z) => {
    const pts = [];
    for (let i = 0; i <= N; i++) {
      const t = a0 + (a1 - a0) * i / N;
      pts.push(P(c[0] + fr * Math.cos(t), c[1] + fr * Math.sin(t), z || 0));
    }
    return pts;
  };
  const outline = corners.flatMap((c) => arc(c, c[2], c[3], 0));   // 截面边界（z = 0）
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  for (const [x, y] of outline) for (const z of [0, d]) {
    minX = Math.min(minX, x); maxX = Math.max(maxX, x);
    minY = Math.min(minY, y - z); maxY = Math.max(maxY, y - z);
  }
  const padL = 56, padR = 64, padT = 26, padB = 40;
  const k = Math.min(340 / (maxX - minX + padL + padR), 300 / (maxY - minY + padT + padB));
  const width = Math.round((maxX - minX) * k + padL + padR);
  const height = Math.round((maxY - minY) * k + padT + padB);
  const S = (p) => [padL + (p[0] - minX) * k, padT + (p[1] - minY) * k];
  const f = (v) => String(Math.round(v * 10) / 10);
  const pt = (p) => f(S(p)[0]) + " " + f(S(p)[1]);
  const poly = (...pts) => "M " + pts.map(pt).join(" L ") + " Z";
  const mid = (a, b) => [(S(a)[0] + S(b)[0]) / 2, (S(a)[1] + S(b)[1]) / 2];
  const unit = unitsOf(model);
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "圆角长方体预览 w=" + f(w) + " h=" + f(h) + " d=" + f(d) + " f=" + f(fr),
  });
  svg.append(svgEl("title", {}, "圆角长方体 w=" + f(w) + unit + " h=" + f(h) + unit + " d=" + f(d) + unit + " 圆角 f=" + f(fr) + unit));
  // 被遮挡的底边：从 (+x, −y) 角的轮廓切点起，沿 (+x, −y) 角后半段圆弧 → 平边 y = −Y → (−x, −y) 角整段圆弧
  // → 平边 x = −X → (−x, +y) 角后半段圆弧（到左侧轮廓切点止）
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + arc(corners[0], -Math.PI / 4, -Math.PI / 2, 0).concat(
      arc(corners[3], 1.5 * Math.PI, Math.PI, 0), arc(corners[2], Math.PI, 0.75 * Math.PI, 0)).map(pt).join(" L "),
  }));
  // 可见面：左面（y = +Y）、右面（x = +X）
  svg.append(svgEl("path", { class: "face-left", d: poly(P(-X + fr, Y, 0), P(X - fr, Y, 0), P(X - fr, Y, d), P(-X + fr, Y, d)) }));
  svg.append(svgEl("path", { class: "face-right", d: poly(P(X, -Y + fr, 0), P(X, Y - fr, 0), P(X, Y - fr, d), P(X, -Y + fr, d)) }));
  // 圆角面：下沿弧（z = 0）接上沿弧（z = d，反向）围成闭合区域
  const band = (c, a0, a1) => poly(...arc(c, a0, a1, 0), ...arc(c, a1, a0, d));
  svg.append(svgEl("path", { class: "face-fillet", d: band(corners[1], 0, Math.PI / 2) }));                       // (+x, +y) 角整段
  svg.append(svgEl("path", { class: "face-fillet", d: band(corners[0], -Math.PI / 4, 0) }));                       // (+x, −y) 角朝向相机的半段
  svg.append(svgEl("path", { class: "face-fillet", d: band(corners[2], Math.PI / 2, 0.75 * Math.PI) }));           // (−x, +y) 角朝向相机的半段
  // 顶面（圆角矩形）
  svg.append(svgEl("path", { class: "face-top", d: poly(...corners.flatMap((c) => arc(c, c[2], c[3], d))) }));
  // 尺寸标注：w 沿左面底边（向外侧左下方），h 沿右面底边（向右下方），d 在 (+x, +y − f) 竖边右侧，f 在 (+x, +y) 角圆角面左侧
  const mw = mid(P(-X + fr, Y, 0), P(X - fr, Y, 0)), mh = mid(P(X, -Y + fr, 0), P(X, Y - fr, 0));
  const md = mid(P(X, Y - fr, 0), P(X, Y - fr, d));
  const mf = S(P(X - fr + fr * Math.cos(Math.PI / 4), Y - fr + fr * Math.sin(Math.PI / 4), d / 2));
  svg.append(svgEl("text", { x: f(mw[0] - 8), y: f(mw[1] + 18), "text-anchor": "end" }, "w = " + f(w) + unit));
  svg.append(svgEl("text", { x: f(mh[0] + 8), y: f(mh[1] + 18), "text-anchor": "start" }, "h = " + f(h) + unit));
  svg.append(svgEl("text", { x: f(md[0] + 10), y: f(md[1] - 8), "text-anchor": "start", "dominant-baseline": "middle" }, "d = " + f(d) + unit));
  svg.append(svgEl("text", { x: f(mf[0] - 12), y: f(mf[1] + 4), "text-anchor": "end", "dominant-baseline": "middle" }, "f = " + f(fr) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（圆角长方体）：w = " + f(w) + "，h = " + f(h) + "，d = " + f(d) + "，圆角半径 f = " + f(fr) + (units ? "（" + units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图（圆角四条竖边）"));
}

function renderFilletedCylinder(model) {
  // 圆角圆柱（feature.fillet 圆角上圆边）：与圆柱相同的等轴测投影。柱身（半径 r）画到 z = h − f，
  // 其上是 1/4 圆环面（表面半径从 r 平滑收为 r − f，高度从 h − f 升到 h，与柱身相切），顶面缩为半径 r − f 的椭圆；
  // 标注 h、r（z = h − f 处的圆）与圆角半径 f
  const { r, h, units } = model;
  const fr = model.f;
  const rx0 = r * Math.cos(Math.PI / 6) * Math.SQRT2;
  const ry0 = r * Math.sin(Math.PI / 6) * Math.SQRT2;
  const padL = 90, padR = 90, padT = 30, padB = 14;
  const w0 = 2 * rx0, h0 = h + 2 * ry0;
  const k = Math.min(340 / (w0 + padL + padR), 300 / (h0 + padT + padB));
  const rx = rx0 * k, ry = ry0 * k, H = h * k, F = fr * k;
  const rtx = rx * (r - fr) / r, rty = ry * (r - fr) / r;   // 顶面椭圆（半径 r − f）
  const width = Math.round(w0 * k + padL + padR);
  const height = Math.round(h0 * k + padT + padB);
  const cx = padL + rx;
  const cyTop = padT + rty;         // 顶面圆心 y
  const cyEdge = cyTop + F;         // 圆角带下沿（半径 r，z = h − f）圆心 y
  const cyBase = cyTop + H;         // 底面圆心 y
  const f = (v) => String(Math.round(v * 10) / 10);
  const unit = unitsOf(model);
  const svg = svgEl("svg", {
    class: "model-svg",
    viewBox: "0 0 " + width + " " + height,
    width,
    height,
    role: "img",
    "aria-label": "圆角圆柱预览 r=" + f(r) + " h=" + f(h) + " f=" + f(fr),
  });
  svg.append(svgEl("title", {}, "圆角圆柱 r=" + f(r) + unit + " h=" + f(h) + unit + " 圆角 f=" + f(fr) + unit));
  // 被遮挡的底面后半弧
  svg.append(svgEl("path", {
    class: "hidden",
    d: "M " + f(cx - rx) + " " + f(cyBase) + " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx + rx) + " " + f(cyBase),
  }));
  // 柱身：左竖线 + 底面可见前半弧 + 右竖线 + 上沿（z = h − f 处半径 r 的圆的前半弧，与圆角带相切）
  svg.append(svgEl("path", {
    class: "body",
    d: "M " + f(cx - rx) + " " + f(cyEdge) + " L " + f(cx - rx) + " " + f(cyBase) +
       " A " + f(rx) + " " + f(ry) + " 0 0 0 " + f(cx + rx) + " " + f(cyBase) +
       " L " + f(cx + rx) + " " + f(cyEdge) + " A " + f(rx) + " " + f(ry) + " 0 0 1 " + f(cx - rx) + " " + f(cyEdge) + " Z",
  }));
  // 圆角带轮廓：高度 z = h − f + f·sinφ（φ 从 0 到 π/2），该处表面半径 r − f + f·cosφ，
  // 投影椭圆的半轴按半径等比缩放；φ = 0 是圆角带下沿（半径 r），φ = π/2 是顶面（半径 r − f）
  const NS = 12;
  const flank = (side) => {
    const pts = [];
    for (let i = 0; i <= NS; i++) {
      const phi = Math.PI / 2 * i / NS;
      const rho = r - fr + fr * Math.cos(phi);
      pts.push([cx + side * rx * rho / r, cyEdge - F * Math.sin(phi)]);
    }
    return pts;
  };
  const flankPts = (pts) => pts.map((p) => f(p[0]) + " " + f(p[1])).join(" L ");
  // 圆角带：右轮廓（下 → 上）+ 顶面前半弧（右 → 左）+ 左轮廓（上 → 下）+ 下沿前半弧（左 → 右，与柱身分界的相切线）
  svg.append(svgEl("path", {
    class: "face-fillet",
    d: "M " + flankPts(flank(1)) + " A " + f(rtx) + " " + f(rty) + " 0 0 1 " + f(cx - rtx) + " " + f(cyTop) +
       " L " + flankPts(flank(-1).reverse()) + " A " + f(rx) + " " + f(ry) + " 0 0 0 " + f(cx + rx) + " " + f(cyEdge) + " Z",
  }));
  svg.append(svgEl("ellipse", { class: "top", cx: f(cx), cy: f(cyTop), rx: f(rtx), ry: f(rty) }));
  // 高度标注：左侧尺寸线
  const dx = cx - rx - 20;
  svg.append(svgEl("path", {
    class: "dim",
    d: "M " + f(dx) + " " + f(cyTop) + " L " + f(dx) + " " + f(cyBase) +
       " M " + f(dx - 5) + " " + f(cyTop) + " L " + f(dx + 5) + " " + f(cyTop) +
       " M " + f(dx - 5) + " " + f(cyBase) + " L " + f(dx + 5) + " " + f(cyBase),
  }));
  svg.append(svgEl("text", { x: f(dx - 6), y: f(cyTop + H / 2), "text-anchor": "end", "dominant-baseline": "middle" }, "h = " + f(h) + unit));
  // 半径 r：z = h − f 处（圆角带下沿）圆心到外椭圆右端；圆角 f：右侧圆角带轮廓旁
  svg.append(svgEl("path", { class: "dim", d: "M " + f(cx) + " " + f(cyEdge) + " L " + f(cx + rx) + " " + f(cyEdge) }));
  svg.append(svgEl("text", { x: f(cx + rx / 2), y: f(cyEdge + 15), "text-anchor": "middle" }, "r = " + f(r) + unit));
  svg.append(svgEl("text", { x: f(cx + rx + 8), y: f((cyTop + cyEdge) / 2), "text-anchor": "start", "dominant-baseline": "middle" }, "f = " + f(fr) + unit));
  return el("div", { class: "preview-model" }, svg,
    el("div", { class: "caption" }, "配方模型预览（圆角圆柱）：r = " + f(r) + "，h = " + f(h) + "，圆角半径 f = " + f(fr) + (units ? "（" + units + "）" : "") + "；由 IR 参数直接绘制的等轴测示意图（圆角上圆边）"));
}

function unitsOf(model) {
  return model.units ? " " + model.units : "";
}

async function runLog(detail, out) {
  out.replaceChildren(el("p", { class: "muted" }, "加载日志…"));
  try {
    const data = await api(assetPath(detail.id, "log"));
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
    const data = await api(assetPath(detail.id, "diff"));
    const d = data.diff;
    out.replaceChildren(
      el("h3", {}, "diff：" + d.revs.from + " → " + d.revs.to + "（策略 " + (d.strategy || "ir") + "，共 " + d.summary.total + " 项）"),
      el("pre", {}, JSON.stringify(d, null, 2)));
  } catch (err) { showError(out, err); }
}

async function runVerify(detail, out) {
  out.replaceChildren(el("p", { class: "muted" }, "校验中…"));
  try {
    const v = await api(assetPath(detail.id, "verify"));
    let verdict = "通过";
    if (!v.ok) verdict = v.unresolved.length ? "配方漂移：unresolved 节点 " + v.unresolved.join(", ") : "未通过";
    out.replaceChildren(
      el("h3", {}, "校验"),
      el("p", { class: v.ok ? "ok" : "err" }, verdict),
      el("pre", {}, JSON.stringify(v, null, 2)));
  } catch (err) { showError(out, err); }
}

async function download(asset) {
  const resp = await fetch(assetPath(asset, "content"), { headers: authHeaders(false) });
  if (resp.status === 401) { showSettings(); throw new Error("需要访问令牌（401）"); }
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

// ---- 写操作 ----

function syncSubmitKind() {
  const recipe = $("sub-kind").value === "recipe";
  $("sub-type-row").hidden = recipe;
  $("sub-file-row").hidden = recipe;
  $("sub-recipe-row").hidden = !recipe;
}

function fillSubmit(detail) {
  $("sub-asset").value = detail.id;
  $("sub-kind").value = detail.kind === "recipe" ? "recipe" : "content";
  syncSubmitKind();
  $("sub-asset").scrollIntoView({ behavior: "smooth", block: "center" });
  $("sub-message").focus();
}

async function submitAsset() {
  const out = $("sub-out");
  out.replaceChildren(el("p", { class: "muted" }, "提交中…"));
  try {
    const id = $("sub-asset").value.trim();
    if (!id) throw new Error("请填写资产 id");
    const message = $("sub-message").value.trim();
    let data;
    if ($("sub-kind").value === "content") {
      const file = $("sub-file").files[0];
      if (!file) throw new Error("请选择内容文件");
      const type = $("sub-type").value;
      if (!type) throw new Error("请选择类型");
      const q = new URLSearchParams({ type });
      if (message) q.set("message", message);
      data = await api(assetPath(id, "content") + "?" + q.toString(), { method: "POST", body: file });
    } else {
      let recipe;
      try { recipe = JSON.parse($("sub-recipe").value); } catch (err) { throw new Error("配方不是合法 JSON：" + err.message); }
      data = await api(assetPath(id, "recipe"), { method: "POST", json: { recipe, message } });
    }
    const detail = data.kind === "recipe"
      ? "配方 · 重建哈希 " + (data.rebuild_hash || "").slice(0, 12)
      : data.type + " · " + data.size + " B";
    out.replaceChildren(el("p", { class: "ok" }, "已提交 " + data.asset + " → " + data.commit.sha.slice(0, 10) + "（" + detail + "）"));
    refreshAll();
    await selectAsset(id);
  } catch (err) { showError(out, err); }
}

async function lockAsset(detail, out) {
  out.replaceChildren(el("p", { class: "muted" }, "加锁中…"));
  try {
    const data = await api("/api/locks/" + encodeURIComponent(detail.id), { method: "PUT", json: { reason: $("lock-reason").value.trim() } });
    out.replaceChildren(el("p", { class: "ok" }, "已锁定 " + data.lock.asset + "（持有人 " + data.lock.owner + "）"));
    refreshAll();
  } catch (err) { showError(out, err); }
}

async function unlockAsset(detail, out) {
  out.replaceChildren(el("p", { class: "muted" }, "解锁中…"));
  try {
    const data = await api("/api/locks/" + encodeURIComponent(detail.id), { method: "DELETE" });
    out.replaceChildren(el("p", { class: "ok" }, "已解锁 " + data.lock.asset + "（原持有人 " + data.lock.owner + "）"));
    refreshAll();
  } catch (err) { showError(out, err); }
}

async function openReview(detail, out) {
  out.replaceChildren(el("p", { class: "muted" }, "发起审阅…"));
  try {
    const data = await api("/api/reviews", { method: "POST", json: {
      asset: detail.id,
      from: $("rev-from").value.trim() || "HEAD~1",
      to: $("rev-to").value.trim() || "HEAD",
      title: $("rev-title").value.trim(),
    } });
    out.replaceChildren(el("p", { class: "ok" }, "已发起审阅 " + data.review.id + "（" + data.review.from + ".." + data.review.to + "）"));
    refreshAll();
    selectReview(data.review.id);
  } catch (err) { showError(out, err); }
}

async function mergeAsset(detail, out) {
  const theirs = $("merge-theirs").value.trim();
  if (!theirs) { showError(out, new Error("请填写要合并的版本（theirs）")); return; }
  const body = { theirs };
  const message = $("merge-message").value.trim();
  if (message) body.message = message;
  const review = $("merge-review").value.trim();
  if (review) body.review = review;
  out.replaceChildren(el("p", { class: "muted" }, "合并中…"));
  try {
    const data = await api(assetPath(detail.id, "merge"), { method: "POST", json: body });
    const text = data.merged
      ? "已合并（策略 " + data.strategy + "）→ " + data.commit.sha.slice(0, 10)
      : "未产生新提交（策略 " + data.strategy + "）";
    refreshAll();
    await selectAsset(detail.id);
    const fresh = $("write-out");
    if (fresh) fresh.replaceChildren(el("p", { class: "ok" }, text));
  } catch (err) {
    if (err.data && err.data.conflicts) {
      out.replaceChildren(el("p", { class: "err" }, err.message), el("pre", {}, JSON.stringify(err.data.conflicts, null, 2)));
    } else showError(out, err);
  }
}

// ---- 审阅详情 ----

async function selectReview(id) {
  currentReview = id;
  const box = $("review-detail");
  box.hidden = false;
  box.replaceChildren(el("p", { class: "muted" }, "加载中…"));
  try {
    const data = await api("/api/reviews/" + encodeURIComponent(id));
    renderReview(data.review);
  } catch (err) {
    box.replaceChildren(el("p", { class: "err" }, err.message));
  }
}

function renderReview(r) {
  const box = $("review-detail");
  const out = el("div", {});
  const noteInput = el("input", { placeholder: "评论内容", autocomplete: "off" });
  const verdictNote = el("input", { placeholder: "结论说明（可选）", autocomplete: "off" });
  const decision = r.decided_by
    ? r.status + " · " + r.decided_by + " · " + r.decided_at + (r.decision_note ? " · " + r.decision_note : "")
    : "";
  const children = [
    el("h2", {}, "审阅 " + r.id + "  ", el("span", { class: "badge" }, r.status)),
    el("div", { class: "kvs" },
      kv("资产", r.asset),
      kv("范围", r.from + ".." + r.to),
      kv("发起人", r.author),
      kv("标题", r.title || ""),
      kv("结论", decision)),
    el("h3", {}, "评论（" + r.comments.length + "）"),
  ];
  for (const c of r.comments) {
    children.push(el("div", { class: "row" },
      el("span", { class: "name" }, c.author), el("span", { class: "meta" }, c.created), el("span", {}, c.body)));
  }
  if (r.status === "open") {
    children.push(
      el("div", { class: "row" }, noteInput, el("button", { onclick: () => commentReview(r.id, noteInput.value, out) }, "发表评论")),
      el("div", { class: "row" }, verdictNote,
        el("button", { onclick: () => decideReview(r.id, "approved", verdictNote.value, out) }, "批准"),
        el("button", { onclick: () => decideReview(r.id, "rejected", verdictNote.value, out) }, "驳回")));
  }
  children.push(out);
  box.replaceChildren(...children);
}

async function commentReview(id, body, out) {
  if (!body.trim()) { showError(out, new Error("评论内容不能为空")); return; }
  out.replaceChildren(el("p", { class: "muted" }, "提交评论…"));
  try {
    const data = await api("/api/reviews/" + encodeURIComponent(id) + "/comments", { method: "POST", json: { body } });
    renderReview(data.review);
    refreshAll();
  } catch (err) { showError(out, err); }
}

async function decideReview(id, verdict, note, out) {
  out.replaceChildren(el("p", { class: "muted" }, "提交结论…"));
  try {
    const data = await api("/api/reviews/" + encodeURIComponent(id) + "/decisions", { method: "POST", json: { verdict, note } });
    renderReview(data.review);
    refreshAll();
  } catch (err) { showError(out, err); }
}

async function refreshAll() {
  if (userMode) await loadMe();
  loadInfo();
  loadAssets();
  loadLocks();
  loadReviews();
  loadQueue();
}

$("refresh").addEventListener("click", refreshAll);
bindAssetList();
$("settings-toggle").addEventListener("click", () => {
  const box = $("settings");
  if (box.hidden) showSettings(); else box.hidden = true;
});
$("set-close").addEventListener("click", () => { $("settings").hidden = true; });
$("set-save").addEventListener("click", () => {
  token = $("set-token").value.trim();
  writeToken = $("set-write-token").value.trim();
  actor = $("set-actor").value.trim();
  store(KEYS.token, token);
  store(KEYS.write, writeToken);
  store(KEYS.actor, actor);
  $("settings").hidden = true;
  loadInfo();
  loadTypes();
  refreshAll();
});
$("login-btn").addEventListener("click", () => {
  token = $("login-token").value.trim();
  store(KEYS.token, token);
  if (!token) { $("login-note").textContent = "请输入访问令牌"; return; }
  $("settings").hidden = true;
  loadTypes();
  refreshAll();
});
$("logout-btn").addEventListener("click", () => {
  token = "";
  store(KEYS.token, "");
  me = null;
  $("actor-badge").textContent = "未登录";
  $("login-token").value = "";
  $("login-note").textContent = "已退出登录";
  $("logout-btn").hidden = true;
  refreshAll();
});
$("login-token").addEventListener("keydown", (ev) => { if (ev.key === "Enter") $("login-btn").click(); });
$("sub-kind").addEventListener("change", syncSubmitKind);
$("sub-submit").addEventListener("click", submitAsset);

(async function boot() {
  await loadAuth();
  loadTypes();
  refreshAll();
})();
</script>
</body>
</html>
"""


# ---- 服务端 ----

@dataclass
class _WebState:
    repo: Repo
    root: Path
    coord: str | None
    token: str | None
    write_token: str | None
    users: UserStore | None
    actor: str
    max_upload_bytes: int
    verbose: bool
    coord_user_tokens: bool | None = None  # 协调服务是否支持每用户令牌（探测后缓存）
    write_lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class _Cred:
    """请求凭证的解析结果。kind：open（未设鉴权）/ none（未带）/ invalid / shared / user。"""

    kind: str
    actor: str | None = None  # 用户令牌绑定的操作者
    can_read: bool = False
    can_write: bool = False
    token: str | None = None  # 个人令牌原文（转发给支持每用户登录的协调服务）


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


def _load_users(root: Path, users: str | Path | UserStore | None) -> UserStore | None:
    """确定每用户令牌存储：显式传入的用户文件 / UserStore，或 <root>/.zcwt/users.json 存在时自动启用。"""
    return load_users(root / ".zcwt" / USERS_FILE, users)


def _sniff_mime(head: bytes) -> str | None:
    """按魔数识别常见图片 / 音频 / 视频 / PDF 格式（只看开头字节）；识别不了返回 None。"""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"%PDF-"):
        return "application/pdf"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF":
        if head[8:12] == b"WEBP":
            return "image/webp"
        if head[8:12] == b"WAVE":
            return "audio/wav"
    if head.startswith(b"BM") and len(head) >= 26 and head[6:10] == b"\x00\x00\x00\x00":
        return "image/bmp"
    if head.startswith(b"OggS"):
        return "audio/ogg"
    if head.startswith(b"fLaC"):
        return "audio/flac"
    if head.startswith(b"ID3") or (head[:1] == b"\xff" and len(head) > 1 and (head[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return "audio/mp4" if head[8:12] in (b"M4A ", b"M4B ", b"M4P ") else "video/mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    if _SVG_HEAD_RE.match(head[:1024]):
        return "image/svg+xml"
    return None


def _preview_mode(repo: Repo, kind: str, type_id: str | None) -> str:
    """按资产类型给出的预览方式：text（文本类内容）/ image / audio / video / none。

    PDF 不依赖资产类型（类型注册表里没有 pdf 类型），由调用方按魔数补充识别（见 _preview）。
    """
    if kind != "content" or not type_id:
        return "none"
    try:
        facets = repo.registry.effective_facets(type_id)
    except RegistryError:
        return "none"
    if "text" in facets or "dataset" in facets:
        return "text"
    if type_id in ("image", "audio", "video"):
        return type_id
    return "none"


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
        extra: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"error": code, "message": message}
        if extra:
            payload.update(extra)
        self._json(status, payload, head_only=head_only, headers=headers)

    def _method_not_allowed(self, allow: str, *, head_only: bool = False) -> None:
        self._error(
            405,
            "method_not_allowed",
            f"不支持的方法 {self.command}（该路径允许：{allow}）",
            head_only=head_only,
            headers={"Allow": allow},
        )

    # ---- 鉴权与操作者 ----

    def _bearer(self) -> str | None:
        scheme, _, value = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            return None
        token = value.strip()
        return token or None

    def _auth_required(self) -> bool:
        st = self.state
        return bool(st.token or st.write_token or st.users is not None)

    def _credential(self) -> _Cred:
        """解析请求凭证：用户令牌 → 绑定操作者；共享令牌 → 沿用旧规则；未设鉴权 → 放行。"""
        st = self.state
        if not self._auth_required():
            return _Cred("open", can_read=True, can_write=True)
        raw = self._bearer()
        if raw is None:
            return _Cred("none")
        if st.users is not None:
            name = st.users.resolve(raw)
            if name is not None:
                return _Cred("user", actor=name, can_read=True, can_write=True, token=raw)
        if st.token and hmac.compare_digest(raw, st.token):
            # 共享读令牌：未单独设写令牌（或写令牌与读令牌相同）时写操作沿用读令牌
            write_ok = not st.write_token or st.write_token == st.token
            return _Cred("shared", can_read=True, can_write=write_ok)
        if st.write_token and hmac.compare_digest(raw, st.write_token):
            return _Cred("shared", can_read=True, can_write=True)
        return _Cred("invalid")

    def _actor(self, head_only: bool = False) -> str | None:
        """操作者：用户令牌绑定的人（X-ZCWT-Actor 不得改成别人）；否则请求头 X-ZCWT-Actor → 默认操作者。"""
        cred = getattr(self, "_cred", None)
        if cred is not None and cred.kind == "user":
            claimed = (self.headers.get(ACTOR_HEADER) or "").strip()
            if claimed and claimed != cred.actor:
                self._error(
                    403,
                    "actor_mismatch",
                    f"令牌绑定用户 {cred.actor!r}，不能以 {claimed!r} 的身份操作",
                    head_only=head_only,
                )
                return None
            return cred.actor
        actor = (self.headers.get(ACTOR_HEADER) or "").strip() or self.state.actor
        if len(actor) > _MAX_ACTOR_LEN or any(ord(ch) < 32 for ch in actor):
            self._error(400, "invalid_actor", "操作者名称不合法", head_only=head_only)
            return None
        return actor

    def _repo_for(self, actor: str, cred: _Cred | None = None) -> Repo:
        """按操作者构造 Repo：RBAC 与锁归属都按该操作者判定。

        配置了协调服务时：协调服务支持每用户登录令牌（`/v1/auth` 的 `user_tokens`）且调用者用个人令牌登录，
        就用调用者的个人令牌访问协调服务（协调服务独立校验令牌，操作者由令牌绑定）；
        否则沿用共享的协调令牌 + `X-ZCWT-Actor`。
        仓库服务是多用户共享进程：不启用离线队列（offline=False），协调服务不可达时写操作直接返回 502。
        """
        repo = Repo(self.state.root, actor=actor, coord=self.state.coord, offline=False)
        base = self.state.repo.coord_remote
        if base is not None and repo.coord_remote is not None:
            repo.coord_remote.token = base.token
            repo.coord_remote.timeout = base.timeout
            if cred is not None and cred.kind == "user" and cred.token and self._coord_user_tokens(base):
                repo.coord_remote.token = cred.token
        return repo

    def _coord_user_tokens(self, base: Any) -> bool:
        """协调服务是否启用每用户令牌。

        首次探测 `/v1/auth` 后缓存结果；探测失败（协调服务不可达）时不缓存，按否处理，
        由后续的协调调用报 coord_error。协调服务更换鉴权模式后重启仓库服务即可重新探测。
        """
        st = self.state
        if st.coord_user_tokens is None:
            try:
                st.coord_user_tokens = base.auth_info().get("user_tokens") is True
            except CoordError:
                return False
        return st.coord_user_tokens

    # ---- 请求体 ----

    def _discard_body(self) -> None:
        raw = self.headers.get("Content-Length")
        if raw is None:
            return
        try:
            length = int(raw)
        except ValueError:
            return
        if length <= 0:
            return
        if length > _DRAIN_LIMIT:
            self.close_connection = True
            return
        remaining = length
        while remaining > 0:
            piece = self.rfile.read(min(65536, remaining))
            if not piece:
                break
            remaining -= len(piece)

    def _read_body(self, limit: int, head_only: bool = False) -> bytes | None:
        raw = self.headers.get("Content-Length")
        if raw is None:
            self._error(411, "length_required", "缺少 Content-Length", head_only=head_only)
            return None
        try:
            length = int(raw)
        except ValueError:
            length = -1
        if length < 0:
            self._error(400, "invalid_length", f"Content-Length 不合法：{raw!r}", head_only=head_only)
            return None
        if length > limit:
            if length <= _DRAIN_LIMIT:
                remaining = length
                while remaining > 0:
                    piece = self.rfile.read(min(65536, remaining))
                    if not piece:
                        break
                    remaining -= len(piece)
            self._error(413, "too_large", f"请求体 {length} 字节超过上限 {limit}", head_only=head_only)
            return None
        data = self.rfile.read(length)
        if len(data) != length:
            self._error(400, "incomplete_body", "请求体不完整", head_only=head_only)
            return None
        return data

    def _json_body(self, head_only: bool = False, limit: int = _MAX_JSON_BYTES) -> dict[str, Any] | None:
        """读取 JSON 对象请求体；空请求体视为 {}；失败时已回错误响应并返回 None。"""
        body = self._read_body(limit, head_only)
        if body is None:
            return None
        if not body:
            return {}
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._error(400, "invalid_json", f"请求体不是合法 JSON：{exc}", head_only=head_only)
            return None
        if not isinstance(payload, dict):
            self._error(400, "invalid_request", "请求体必须是 JSON 对象", head_only=head_only)
            return None
        return payload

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

    def _write_error(self, exc: Exception, head_only: bool = False) -> None:
        """写操作异常 → HTTP 状态码与错误码。"""
        if isinstance(exc, PermissionDenied):
            self._error(403, "forbidden", str(exc), head_only=head_only)
        elif isinstance(exc, CoordError):
            self._error(502, "coord_error", str(exc), head_only=head_only)
        elif isinstance(exc, ValidationError):
            self._error(422, "validation_error", str(exc), head_only=head_only)
        elif isinstance(exc, RegistryError):
            self._error(422, "invalid_type", str(exc), head_only=head_only)
        elif isinstance(exc, KernelRegistryError):
            self._error(422, "kernel_error", str(exc), head_only=head_only)
        elif isinstance(exc, DriverError):
            self._error(422, "replay_error", str(exc), head_only=head_only)
        elif isinstance(exc, LockError):
            message = str(exc)
            if "未锁定" in message:
                self._error(404, "lock_not_found", message, head_only=head_only)
            else:
                self._error(409, "lock_held", message, head_only=head_only)
        elif isinstance(exc, ReviewError):
            message = str(exc)
            if "不存在" in message:
                self._error(404, "review_not_found", message, head_only=head_only)
            elif "未知结论" in message:
                self._error(400, "invalid_request", message, head_only=head_only)
            elif "发起人" in message:
                self._error(403, "forbidden", message, head_only=head_only)
            else:
                self._error(409, "review_conflict", message, head_only=head_only)
        elif isinstance(exc, MergeConflict):
            self._error(
                409,
                "merge_conflict",
                str(exc),
                head_only=head_only,
                extra={"conflicts": exc.conflicts},
            )
        elif isinstance(exc, MergeError):
            self._error(409, "merge_error", str(exc), head_only=head_only)
        elif isinstance(exc, RepoError):
            message = str(exc)
            if message.startswith("未知版本"):
                self._error(400, "unknown_rev", message, head_only=head_only)
            elif "不存在" in message:
                self._error(404, "asset_not_found", message, head_only=head_only)
            elif "已被" in message and "锁定" in message:
                self._error(409, "locked", message, head_only=head_only)
            elif "没有变更可提交" in message:
                self._error(409, "no_changes", message, head_only=head_only)
            elif "重放未完成" in message:
                self._error(422, "replay_error", message, head_only=head_only)
            elif "asset id 不合法" in message:
                self._error(400, "invalid_asset", message, head_only=head_only)
            else:
                self._error(500, "repo_error", message, head_only=head_only)
        else:
            self._error(500, "internal_error", str(exc), head_only=head_only)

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
        if path == "/api/auth":
            # 鉴权模式说明（不含仓库数据，免鉴权），供网页在登录前渲染登录 / 令牌栏
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._json(200, self._auth_fields(), head_only=head_only)
            return
        cred = self._credential()
        self._cred = cred
        if not cred.can_read:
            self._error(
                401,
                "unauthorized",
                f"需要有效的 Bearer 令牌（用户令牌、--token 或 {TOKEN_ENV}）",
                head_only=head_only,
                headers={"WWW-Authenticate": "Bearer"},
            )
            return
        write = method not in ("GET", "HEAD")
        if write and not cred.can_write:
            self._error(
                401,
                "write_unauthorized",
                f"写操作需要可写的令牌（用户令牌或写入令牌，{WRITE_TOKEN_ENV} / --write-token）",
                head_only=head_only,
                headers={"WWW-Authenticate": "Bearer"},
            )
            return
        if write:
            # 单进程内串行写，避免并发提交争用 Git 索引
            with self.state.write_lock:
                self._route(method, path, head_only)
        else:
            self._route(method, path, head_only)

    def _route(self, method: str, path: str, head_only: bool) -> None:
        if path == "/api/repo":
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._info(head_only)
        elif path == "/api/me":
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._me(head_only)
        elif path == "/api/types":
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._types(head_only)
        elif path == "/api/assets" or path.startswith("/api/assets/"):
            self._assets(method, path, head_only)
        elif path == "/api/locks" or path.startswith("/api/locks/"):
            self._locks(method, path, head_only)
        elif path == "/api/reviews" or path.startswith("/api/reviews/"):
            self._reviews(method, path, head_only)
        elif path == "/api/queue" or path.startswith("/api/queue/"):
            self._queue(method, path, head_only)
        else:
            self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)

    # ---- 读接口 ----

    def _auth_fields(self) -> dict[str, Any]:
        st = self.state
        users = st.users is not None
        return {
            "auth_required": bool(st.token or st.write_token or users),
            "token_required": bool(st.token),
            "write_token_required": bool(st.write_token or st.token or users),
            "separate_write_token": bool(st.write_token and st.write_token != st.token),
            "user_tokens": users,
            "default_actor": st.actor,
        }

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
                **self._auth_fields(),
            },
            head_only=head_only,
        )

    def _me(self, head_only: bool) -> None:
        """当前身份：令牌绑定的人（用户令牌）或 X-ZCWT-Actor / 默认操作者（共享令牌 / 未鉴权）。"""
        cred = self._cred
        if cred.kind == "user":
            actor = cred.actor or ""
        else:
            actor = (self.headers.get(ACTOR_HEADER) or "").strip() or self.state.actor
            if len(actor) > _MAX_ACTOR_LEN or any(ord(ch) < 32 for ch in actor):
                self._error(400, "invalid_actor", "操作者名称不合法", head_only=head_only)
                return
        policy = self.state.repo.policy
        single_user = not policy.exists()
        permissions = policy.permissions(actor)
        can_write = cred.can_write and any(action in permissions for action in _WRITE_ACTIONS)
        self._json(
            200,
            {
                "actor": actor,
                "kind": cred.kind,
                "role": None if single_user else policy.role_of(actor),
                "single_user": single_user,
                "permissions": permissions,
                "can_write": can_write,
            },
            head_only=head_only,
        )

    def _types(self, head_only: bool) -> None:
        reg = self.state.repo.registry
        items = []
        for type_id in reg.types():
            desc = reg.get(type_id)
            items.append(
                {
                    "id": type_id,
                    "parent": desc.parent,
                    "mode": reg.effective_mode(type_id),
                    "facets": list(reg.effective_facets(type_id)),
                    "merge": reg.effective_merge(type_id),
                }
            )
        self._json(200, {"types": items}, head_only=head_only)

    def _assets(self, method: str, path: str, head_only: bool) -> None:
        rest = path[len("/api/assets") :]
        parts = [unquote(part) for part in rest.split("/") if part]
        if not parts:
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._list(head_only)
            return
        asset = parts[0]
        if not ASSET_ID_RE.match(asset):
            self._error(400, "invalid_asset", f"资产 id 不合法：{asset!r}", head_only=head_only)
            return
        if len(parts) == 1:
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._detail(asset, head_only)
            return
        action = parts[1]
        if len(parts) > 2 or action not in ("log", "diff", "verify", "content", "recipe", "merge", "preview"):
            self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)
            return
        if action == "content":
            if method in ("GET", "HEAD"):
                self._content(asset, head_only)
            elif method == "POST":
                self._commit_content(asset, head_only)
            else:
                self._method_not_allowed("GET, HEAD, POST", head_only=head_only)
        elif action == "recipe":
            if method == "POST":
                self._commit_recipe(asset, head_only)
            else:
                self._method_not_allowed("POST", head_only=head_only)
        elif action == "merge":
            if method == "POST":
                self._merge(asset, head_only)
            else:
                self._method_not_allowed("POST", head_only=head_only)
        else:
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            if action == "log":
                self._log(asset, head_only)
            elif action == "diff":
                self._diff(asset, head_only)
            elif action == "preview":
                self._preview(asset, head_only)
            else:
                self._verify(asset, head_only)

    def _list(self, head_only: bool) -> None:
        repo = self.state.repo
        rev = self._rev()
        query = self._query()
        q = (query.get("q") or [""])[0].strip()
        kind = (query.get("kind") or [""])[0].strip()
        type_id = (query.get("type") or [""])[0].strip()
        if len(q) > _ASSETS_MAX_QUERY:
            self._error(400, "invalid_request", f"q 不能超过 {_ASSETS_MAX_QUERY} 个字符", head_only=head_only)
            return
        if kind not in ("", "recipe", "content"):
            self._error(400, "invalid_request", "kind 只能是 recipe 或 content", head_only=head_only)
            return
        limit = _ASSETS_DEFAULT_LIMIT
        offset = 0
        raw_limit = (query.get("limit") or [""])[0].strip()
        raw_offset = (query.get("offset") or [""])[0].strip()
        if raw_limit:
            try:
                limit = int(raw_limit)
            except ValueError:
                limit = 0
            if limit < 1 or limit > _ASSETS_MAX_LIMIT:
                self._error(400, "invalid_request", f"limit 需为 1..{_ASSETS_MAX_LIMIT} 的整数", head_only=head_only)
                return
        if raw_offset:
            try:
                offset = int(raw_offset)
            except ValueError:
                offset = -1
            if offset < 0:
                self._error(400, "invalid_request", "offset 需为不小于 0 的整数", head_only=head_only)
                return
        try:
            ids = repo.assets(rev)
            needle = q.casefold()
            if needle:
                ids = [asset_id for asset_id in ids if needle in asset_id.casefold()]
            if kind or type_id:
                # 按 kind / type 过滤需要读每个候选的元数据，只能先取全量摘要再过滤
                items = [_brief(repo, asset_id, rev) for asset_id in ids]
                items = [
                    item
                    for item in items
                    if (not kind or item["kind"] == kind) and (not type_id or item["type"] == type_id)
                ]
                total = len(items)
                page = items[offset : offset + limit]
            else:
                # 无 kind / type 过滤：只为本页资产读指针与元数据
                total = len(ids)
                page = [_brief(repo, asset_id, rev) for asset_id in ids[offset : offset + limit]]
        except RepoError as exc:
            self._repo_error(exc, head_only)
            return
        self._json(
            200,
            {
                "rev": rev,
                "assets": page,
                "total": total,
                "limit": limit,
                "offset": offset,
                "has_more": offset + len(page) < total,
                "query": {"q": q or None, "kind": kind or None, "type": type_id or None},
            },
            head_only=head_only,
        )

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
        inline = (self._query().get("inline") or [""])[0].strip().lower() in ("1", "true", "yes")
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
            # 内联预览：只对按魔数识别出的图片 / 音频 / 视频放行，其余仍按附件下载
            content_type = "application/octet-stream"
            disposition = f'attachment; filename="{asset}"'
            if inline:
                try:
                    with path.open("rb") as fh:
                        mime = _sniff_mime(fh.read(1024))
                except OSError as exc:
                    self._error(500, "io_error", str(exc), head_only=head_only)
                    return
                if mime in _INLINE_MIMES:
                    content_type = mime
                    disposition = f'inline; filename="{asset}"'
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", disposition)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-ZCWT-Oid", oid)
            if content_type != "application/octet-stream":
                # 直接打开内联内容（如 SVG）时禁止脚本与外部加载
                self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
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

    def _preview(self, asset: str, head_only: bool) -> None:
        repo = self.state.repo
        rev = self._rev()
        if not self._require_rev(repo, rev, head_only):
            return
        limit = _PREVIEW_DEFAULT_BYTES
        values = self._query().get("max")
        if values:
            try:
                limit = int(values[0])
            except ValueError:
                limit = 0
            if limit < 1 or limit > _PREVIEW_MAX_BYTES:
                self._error(
                    400,
                    "invalid_request",
                    f"max 需为 1..{_PREVIEW_MAX_BYTES} 的整数",
                    head_only=head_only,
                )
                return
        try:
            kind = repo.kind(asset, rev)
            pointer = repo.read_pointer(asset, rev)
            meta = repo.read_meta(asset, rev) if kind == "content" else None
        except RepoError as exc:
            self._repo_error(exc, head_only)
            return
        type_id = (meta or {}).get("type") if kind == "content" else None
        mode = _preview_mode(repo, kind, type_id)
        oid = (pointer.get("oid") or "").removeprefix("sha256:")
        if mode == "none" and kind == "content":
            # 类型没有内建预览（binary / asset 等）时按魔数兜底：%PDF- → pdf；其余保持 none
            try:
                head, _total = repo.cas.read_prefix(oid, 1024)
            except FileNotFoundError as exc:
                self._error(404, "blob_not_found", str(exc), head_only=head_only)
                return
            except CorruptBlobError as exc:
                self._error(500, "corrupt_blob", str(exc), head_only=head_only)
                return
            if _sniff_mime(head) == "application/pdf":
                mode = "pdf"
        payload: dict[str, Any] = {
            "asset": asset,
            "rev": rev,
            "kind": kind,
            "type": type_id,
            "size": int(pointer.get("size") or 0),
            "preview": mode,
            "limit": limit,
            "text": None,
            "truncated": False,
        }
        if mode == "text":
            try:
                data, total = repo.cas.read_prefix(oid, limit)
            except FileNotFoundError as exc:
                self._error(404, "blob_not_found", str(exc), head_only=head_only)
                return
            except CorruptBlobError as exc:
                self._error(500, "corrupt_blob", str(exc), head_only=head_only)
                return
            payload["text"] = data.decode("utf-8", errors="replace")
            payload["truncated"] = total > len(data)
            payload["size"] = total
        self._json(200, payload, head_only=head_only)

    def _locks(self, method: str, path: str, head_only: bool) -> None:
        rest = path[len("/api/locks") :]
        if rest in ("", "/"):
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._list_locks(head_only)
            return
        parts = [unquote(part) for part in rest.split("/") if part]
        if len(parts) != 1:
            self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)
            return
        asset = parts[0]
        if not ASSET_ID_RE.match(asset):
            self._error(400, "invalid_asset", f"资产 id 不合法：{asset!r}", head_only=head_only)
            return
        if method == "PUT":
            self._lock_asset(asset, head_only)
        elif method == "DELETE":
            self._unlock_asset(asset, head_only)
        elif method in ("GET", "HEAD"):
            self._get_lock(asset, head_only)
        else:
            self._method_not_allowed("GET, HEAD, PUT, DELETE", head_only=head_only)

    def _list_locks(self, head_only: bool) -> None:
        repo = self._repo_for(self.state.actor, self._cred)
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

    def _get_lock(self, asset: str, head_only: bool) -> None:
        repo = self._repo_for(self.state.actor, self._cred)
        if repo.coord_remote is not None:
            try:
                lock = repo.coord_remote.get_lock(asset)
            except CoordError as exc:
                self._error(502, "coord_error", str(exc), head_only=head_only)
                return
            source = "remote"
        else:
            lock = repo.locks_store.get(asset)
            source = "local"
        if lock is None:
            self._error(404, "lock_not_found", f"资产 {asset} 未锁定", head_only=head_only)
            return
        self._json(200, {"source": source, "lock": lock.to_dict()}, head_only=head_only)

    def _reviews(self, method: str, path: str, head_only: bool) -> None:
        rest = path[len("/api/reviews") :]
        if rest in ("", "/"):
            if method in ("GET", "HEAD"):
                self._list_reviews(head_only)
            elif method == "POST":
                self._open_review(head_only)
            else:
                self._method_not_allowed("GET, HEAD, POST", head_only=head_only)
            return
        parts = [unquote(part) for part in rest.split("/") if part]
        if not parts or len(parts) > 2:
            self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)
            return
        review_id = parts[0]
        if not _REVIEW_ID_RE.match(review_id):
            self._error(400, "invalid_request", f"审阅 id 不合法：{review_id!r}", head_only=head_only)
            return
        if len(parts) == 1:
            if method in ("GET", "HEAD"):
                self._get_review(review_id, head_only)
            else:
                self._method_not_allowed("GET, HEAD", head_only=head_only)
            return
        action = parts[1]
        if action == "comments":
            if method == "POST":
                self._comment_review(review_id, head_only)
            else:
                self._method_not_allowed("POST", head_only=head_only)
        elif action == "decisions":
            if method == "POST":
                self._decide_review(review_id, head_only)
            else:
                self._method_not_allowed("POST", head_only=head_only)
        else:
            self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)

    def _list_reviews(self, head_only: bool) -> None:
        status = (self._query().get("status") or [""])[0].strip() or None
        if status is not None and status not in _REVIEW_STATUSES:
            self._error(
                400,
                "invalid_request",
                f"status 只能是 {' / '.join(_REVIEW_STATUSES)}",
                head_only=head_only,
            )
            return
        repo = self._repo_for(self.state.actor, self._cred)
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

    def _get_review(self, review_id: str, head_only: bool) -> None:
        repo = self._repo_for(self.state.actor, self._cred)
        try:
            if repo.coord_remote is not None:
                review = repo.coord_remote.get_review(review_id)
                source = "remote"
            else:
                review = repo.reviews().get(review_id)
                source = "local"
        except ReviewError as exc:
            self._error(404, "review_not_found", str(exc), head_only=head_only)
            return
        except CoordError as exc:
            self._error(502, "coord_error", str(exc), head_only=head_only)
            return
        self._json(200, {"source": source, "review": review.to_dict()}, head_only=head_only)

    def _queue(self, method: str, path: str, head_only: bool) -> None:
        rest = path[len("/api/queue") :]
        if rest in ("", "/"):
            if method not in ("GET", "HEAD"):
                self._method_not_allowed("GET, HEAD", head_only=head_only)
                return
            self._queue_view(head_only)
            return
        if rest == "/flush":
            if method != "POST":
                self._method_not_allowed("POST", head_only=head_only)
                return
            self._queue_flush(head_only)
            return
        self._error(404, "not_found", f"未知路径：{path}", head_only=head_only)

    def _queue_view(self, head_only: bool) -> None:
        """离线队列（只读）：读仓库所在机器上的 .zcwt/coord-queue.json。

        仓库服务是多用户共享进程，不启用离线队列（协调服务不可达时写操作直接 502），
        这里展示的是本机 CLI 写入的队列文件；文件不存在视为空队列，文件损坏时 200 + error。
        """
        queue = OfflineQueue(self.state.root / ".zcwt" / "coord-queue.json")
        try:
            entries = queue.entries()
        except CoordError as exc:
            self._json(
                200,
                {"source": "local", "pending": 0, "failed": 0, "entries": [], "error": str(exc)},
                head_only=head_only,
            )
            return
        items = []
        for entry in entries:
            item = entry.to_dict()
            item["target"] = entry.target()
            item["summary"] = entry.summary()
            items.append(item)
        self._json(
            200,
            {
                "source": "local",
                "path": ".zcwt/coord-queue.json",
                "pending": sum(1 for entry in entries if entry.status == "pending"),
                "failed": sum(1 for entry in entries if entry.status == "failed"),
                "entries": items,
            },
            head_only=head_only,
        )

    def _queue_flush(self, head_only: bool) -> None:
        """重放离线队列里当前操作者自己的待重放条目（幂等，可重复调用）。

        只处理 entry.actor == 当前操作者、且操作者按 members.json 有对应权限的条目
        （协调服务按令牌绑定操作者，网页不能替别人重放）；其余 pending 条目保持原样，计入 deferred。
        协调服务不可达时队列不变（stopped=True + reason）；队列文件损坏为 500 queue_error。
        """
        actor = self._actor(head_only)
        if actor is None:
            return
        body = self._json_body(head_only)
        if body is None:
            return
        dry_run = body.get("dry_run", False)
        if not isinstance(dry_run, bool):
            self._error(400, "invalid_request", "dry_run 必须是布尔值", head_only=head_only)
            return
        repo = self._repo_for(actor, self._cred)
        remote = repo.coord_remote
        if remote is None:
            self._error(400, "invalid_request", "未配置协调服务，离线队列无法重放", head_only=head_only)
            return
        policy = self.state.repo.policy
        allowed = frozenset(
            action for action, perm in _QUEUE_ACTION_PERMS.items() if policy.allowed(actor, perm)
        )
        queue = OfflineQueue(self.state.root / ".zcwt" / "coord-queue.json")
        try:
            result = queue.flush(remote, dry_run=dry_run, actor=actor, allowed=allowed)
        except CoordError as exc:
            self._error(500, "queue_error", str(exc), head_only=head_only)
            return
        items = []
        for item in result.items:
            entry = item.entry
            items.append(
                {
                    "id": entry.id,
                    "action": entry.action,
                    "actor": entry.actor,
                    "target": entry.target(),
                    "summary": entry.summary(),
                    "outcome": item.outcome,
                    "detail": item.detail,
                }
            )
        self._json(
            200,
            {
                "actor": actor,
                "dry_run": result.dry_run,
                "ok": result.ok,
                "skipped": result.skipped,
                "failed": result.failed,
                "pending": result.pending,
                "deferred": result.deferred,
                "stopped": result.stopped,
                "reason": result.reason,
                "items": items,
            },
            head_only=head_only,
        )

    # ---- 写接口 ----

    def _lock_asset(self, asset: str, head_only: bool) -> None:
        actor = self._actor(head_only)
        if actor is None:
            return
        body = self._json_body(head_only)
        if body is None:
            return
        reason = body.get("reason", "")
        if not isinstance(reason, str):
            self._error(400, "invalid_request", "reason 必须是字符串", head_only=head_only)
            return
        try:
            repo = self._repo_for(actor, self._cred)
            lock = repo.lock_asset(asset, reason)
        except Exception as exc:  # noqa: BLE001 - 统一映射为 HTTP 错误
            self._write_error(exc, head_only)
            return
        self._json(200, {"lock": lock.to_dict(), "actor": actor}, head_only=head_only)

    def _unlock_asset(self, asset: str, head_only: bool) -> None:
        actor = self._actor(head_only)
        if actor is None:
            return
        self._discard_body()
        try:
            repo = self._repo_for(actor, self._cred)
            lock = repo.unlock_asset(asset)
        except Exception as exc:  # noqa: BLE001
            self._write_error(exc, head_only)
            return
        self._json(200, {"lock": lock.to_dict(), "actor": actor}, head_only=head_only)

    def _open_review(self, head_only: bool) -> None:
        actor = self._actor(head_only)
        if actor is None:
            return
        body = self._json_body(head_only)
        if body is None:
            return
        asset = body.get("asset", "")
        rev_from = body.get("from", "HEAD~1")
        rev_to = body.get("to", "HEAD")
        title = body.get("title", "")
        for name, value in (("asset", asset), ("from", rev_from), ("to", rev_to), ("title", title)):
            if not isinstance(value, str):
                self._error(400, "invalid_request", f"{name} 必须是字符串", head_only=head_only)
                return
        asset = asset.strip()
        rev_from = rev_from.strip() or "HEAD~1"
        rev_to = rev_to.strip() or "HEAD"
        if not asset:
            self._error(400, "invalid_request", "发起审阅需要 asset", head_only=head_only)
            return
        if not ASSET_ID_RE.match(asset):
            self._error(400, "invalid_asset", f"资产 id 不合法：{asset!r}", head_only=head_only)
            return
        try:
            repo = self._repo_for(actor, self._cred)
            review = repo.reviews().open(actor, asset, rev_from, rev_to, title)
        except Exception as exc:  # noqa: BLE001
            self._write_error(exc, head_only)
            return
        self._json(201, {"review": review.to_dict()}, head_only=head_only)

    def _comment_review(self, review_id: str, head_only: bool) -> None:
        actor = self._actor(head_only)
        if actor is None:
            return
        body = self._json_body(head_only)
        if body is None:
            return
        text = body.get("body")
        if not isinstance(text, str):
            self._error(400, "invalid_request", "body 必须是字符串", head_only=head_only)
            return
        if not text.strip():
            self._error(400, "invalid_request", "评论内容不能为空", head_only=head_only)
            return
        try:
            repo = self._repo_for(actor, self._cred)
            review = repo.reviews().comment(actor, review_id, text)
        except Exception as exc:  # noqa: BLE001
            self._write_error(exc, head_only)
            return
        self._json(200, {"review": review.to_dict()}, head_only=head_only)

    def _decide_review(self, review_id: str, head_only: bool) -> None:
        actor = self._actor(head_only)
        if actor is None:
            return
        body = self._json_body(head_only)
        if body is None:
            return
        verdict = body.get("verdict")
        note = body.get("note", "")
        if not isinstance(verdict, str):
            self._error(400, "invalid_request", "verdict 必须是字符串", head_only=head_only)
            return
        if not isinstance(note, str):
            self._error(400, "invalid_request", "note 必须是字符串", head_only=head_only)
            return
        if verdict not in VERDICTS:
            self._error(
                400,
                "invalid_request",
                f"verdict 只能是 {' / '.join(VERDICTS)}",
                head_only=head_only,
            )
            return
        try:
            repo = self._repo_for(actor, self._cred)
            review = repo.reviews().decide(actor, review_id, verdict, note)
        except Exception as exc:  # noqa: BLE001
            self._write_error(exc, head_only)
            return
        self._json(200, {"review": review.to_dict()}, head_only=head_only)

    def _commit_content(self, asset: str, head_only: bool) -> None:
        actor = self._actor(head_only)
        if actor is None:
            return
        query = self._query()
        type_id = (query.get("type") or [""])[0].strip()
        if not type_id:
            self._error(400, "invalid_request", "缺少查询参数 type", head_only=head_only)
            return
        message = (query.get("message") or [""])[0].strip() or f"提交资产 {asset}"
        data = self._read_body(self.state.max_upload_bytes, head_only)
        if data is None:
            return
        try:
            repo = self._repo_for(actor, self._cred)
            info = repo.commit_content(asset, data, type_id, message)
            brief = _brief(repo, asset, "HEAD")
        except Exception as exc:  # noqa: BLE001
            self._write_error(exc, head_only)
            return
        self._json(
            201,
            {
                "asset": asset,
                "kind": "content",
                "type": info.type,
                "commit": {"sha": info.sha, "message": info.message},
                "oid": brief["oid"],
                "size": brief["size"],
            },
            head_only=head_only,
        )

    def _commit_recipe(self, asset: str, head_only: bool) -> None:
        actor = self._actor(head_only)
        if actor is None:
            return
        body = self._json_body(head_only)
        if body is None:
            return
        recipe = body.get("recipe")
        message = body.get("message", "")
        if not isinstance(recipe, dict):
            self._error(400, "invalid_request", "recipe 必须是 JSON 对象", head_only=head_only)
            return
        if not isinstance(message, str):
            self._error(400, "invalid_request", "message 必须是字符串", head_only=head_only)
            return
        message = message.strip() or f"提交资产 {asset}"
        try:
            repo = self._repo_for(actor, self._cred)
            kernel = kernel_for(recipe)
            info = repo.commit_asset(asset, recipe, kernel, message)
            brief = _brief(repo, asset, "HEAD")
        except Exception as exc:  # noqa: BLE001
            self._write_error(exc, head_only)
            return
        self._json(
            201,
            {
                "asset": asset,
                "kind": "recipe",
                "type": None,
                "commit": {"sha": info.sha, "message": info.message},
                "oid": brief["oid"],
                "size": brief["size"],
                "rebuild_hash": info.rebuild_hash,
            },
            head_only=head_only,
        )

    def _merge(self, asset: str, head_only: bool) -> None:
        actor = self._actor(head_only)
        if actor is None:
            return
        body = self._json_body(head_only)
        if body is None:
            return
        theirs = body.get("theirs")
        message = body.get("message", "")
        base = body.get("base")
        review_id = body.get("review")
        if not isinstance(theirs, str) or not theirs.strip():
            self._error(400, "invalid_request", "缺少 theirs（要合并的版本）", head_only=head_only)
            return
        for name, value in (("message", message), ("base", base), ("review", review_id)):
            if value is not None and not isinstance(value, str):
                self._error(400, "invalid_request", f"{name} 必须是字符串", head_only=head_only)
                return
        theirs = theirs.strip()
        message = (message or "").strip() or f"合并 {theirs} 到 {asset}"
        base = (base or "").strip() or None
        review_id = (review_id or "").strip() or None
        try:
            repo = self._repo_for(actor, self._cred)
            outcome = merge_asset(repo, asset, theirs, message, base=base, review_id=review_id)
        except Exception as exc:  # noqa: BLE001
            self._write_error(exc, head_only)
            return
        self._json(
            200,
            {
                "asset": asset,
                "merged": outcome.merged,
                "strategy": outcome.strategy,
                "base": outcome.base,
                "ours": outcome.ours,
                "theirs": outcome.theirs,
                "commit": (
                    {"sha": outcome.commit.sha, "message": outcome.commit.message}
                    if outcome.commit is not None
                    else None
                ),
                "conflicts": list(outcome.conflicts),
            },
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
    """把本地仓库以 HTTP JSON API（读 + 写）与单页网页提供。"""

    def __init__(
        self,
        root: str | Path,
        host: str = "127.0.0.1",
        port: int = DEFAULT_PORT,
        *,
        token: str | None = None,
        write_token: str | None = None,
        users: str | Path | UserStore | None = None,
        actor: str | None = None,
        coord: str | None = None,
        max_upload_bytes: int = MAX_UPLOAD_BYTES,
        verbose: bool = False,
    ) -> None:
        if max_upload_bytes < 1:
            raise ValueError("max_upload_bytes 必须为正整数")
        self.repo = Repo(root, coord=coord)
        coord_url = self.repo.coord_remote.url if self.repo.coord_remote is not None else None
        default_actor = (actor or "").strip() or os.environ.get("ZCWT_USER") or "local"
        store = _load_users(self.repo.root, users)
        self._state = _WebState(
            repo=self.repo,
            root=self.repo.root,
            coord=coord_url,
            token=token or None,
            write_token=write_token or None,
            users=store,
            actor=default_actor,
            max_upload_bytes=max_upload_bytes,
            verbose=verbose,
        )
        self._host = host
        self._port = port
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def actor(self) -> str:
        """未带 X-ZCWT-Actor 请求头时的默认操作者。"""
        return self._state.actor

    @property
    def users_store(self) -> UserStore | None:
        """每用户令牌存储；未启用时为 None。"""
        return self._state.users

    @property
    def user_tokens(self) -> bool:
        """是否启用每用户登录令牌。"""
        return self._state.users is not None

    @property
    def auth_required(self) -> bool:
        """是否需要凭证（用户令牌或共享令牌任意一种）。"""
        return bool(self._state.token or self._state.write_token or self._state.users is not None)

    @property
    def token_required(self) -> bool:
        return bool(self._state.token)

    @property
    def write_token_required(self) -> bool:
        return bool(self._state.write_token or self._state.token or self._state.users is not None)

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
