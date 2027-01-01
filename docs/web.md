# 仓库浏览服务（M8 雏形）

把本地仓库以**只读 HTTP JSON API + 内嵌单页网页**提供出来，方便在浏览器或脚本里查看：
资产列表与详情、提交历史、语义 diff、校验结果、快照下载，以及锁表与审阅表。

- 实现：`src/zcwt/core/web.py`（`RepoWebServer`），基于标准库 `ThreadingHTTPServer`，无第三方依赖。
- 仓库读辅助：`Repo` 新增 `has_rev` / `has_commits` / `head` / `branch` / `assets`。
- 只读：所有接口只接受 `GET` / `HEAD`，写操作仍走 CLI / SDK。
- 默认只监听 `127.0.0.1:8788`；对外提供服务时请放在 TLS 反向代理之后。

## 1. 启动

```sh
python3 -m zcwt.cli -C <repo> serve [--host 127.0.0.1] [--port 8788] [--token s3cret] [--verbose]
python3 -m zcwt.cli --coord http://127.0.0.1:8787 -C <repo> serve     # 锁与审阅读协调服务
```

- `--port 0` 取随机空闲端口（测试用）；启动行会打印实际地址。
- `--token` 缺省取环境变量 `ZCWT_CAS_TOKEN`；开启后 `/api/*` 需要 `Authorization: Bearer <token>`。
- `--coord` 缺省取环境变量 `ZCWT_COORD_REMOTE`；协调服务的 token 同样取 `ZCWT_CAS_TOKEN`。
- 仓库路径来自全局 `-C/--repo`；目录不是 ZCWT 仓库时启动失败（`RepoError`）。

## 2. 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 内嵌单页网页（不含仓库数据） |
| GET | `/api/repo` | 仓库概况：名称、分支、HEAD、资产数、协调服务、是否需要 token |
| GET | `/api/assets[?rev=HEAD]` | 资产列表：`id` / `kind` / `type` / `oid` / `size` |
| GET | `/api/assets/<id>[?rev=HEAD]` | 资产详情：`kind`、`pointer`、`meta`、`recipe` |
| GET | `/api/assets/<id>/log[?limit=20]` | 该资产的提交历史（`limit` 1..200） |
| GET | `/api/assets/<id>/diff[?from=&to=]` | 语义 diff；`from` 缺省为上一个改动该资产的提交 |
| GET | `/api/assets/<id>/verify[?rev=HEAD]` | 校验：内容资产流式校验快照，配方资产重放配方 |
| GET | `/api/assets/<id>/content[?rev=HEAD]` | 流式下载快照内容（先整份校验，再逐块写出） |
| GET | `/api/locks` | 锁表（`source: local \| remote`） |
| GET | `/api/reviews[?status=open\|approved\|rejected]` | 审阅表（`source: local \| remote`） |

`rev` 可以是任何 Git 版本（`HEAD`、`HEAD~2`、提交 sha、分支名）；缺省 `HEAD`。

### 2.1 响应约定

- 成功：JSON（内容下载为二进制），`Cache-Control: no-store`，`X-Content-Type-Options: nosniff`。
- 失败：`{"error": 代码, "message": 说明}`。

  | 状态码 | `error` | 场景 |
  | --- | --- | --- |
  | 400 | `invalid_asset` | 资产 id 不合法 |
  | 400 | `unknown_rev` | 版本无法解析为 commit |
  | 400 | `invalid_request` | 查询参数不合法（`limit`、`status`） |
  | 401 | `unauthorized` | 缺少或错误的 Bearer token（带 `WWW-Authenticate: Bearer`） |
  | 404 | `asset_not_found` | 该版本下没有这个资产（或仓库还没有任何提交） |
  | 404 | `not_found` | 未知路径 |
  | 404 | `blob_not_found` | 快照清单缺失 |
  | 405 | `method_not_allowed` | 非 GET / HEAD（带 `Allow: GET, HEAD`） |
  | 409 | `no_baseline` | diff 没有显式 `from`，且该资产只有一个提交 |
  | 422 | `verify_error` | 校验无法进行（缺重放内核、FreeCAD 不可用、配方不合法） |
  | 500 | `corrupt_blob` | 快照块缺失 / 损坏、大小或摘要不符 |
  | 500 | `repo_error` | 其他仓库读失败 |

- `HEAD` 与 `GET` 同状态码、同响应头，只是不写响应体。

### 2.2 各接口字段

**`GET /api/repo`**

```json
{
  "service": "zcwt-web", "version": "0.1",
  "repo": "repo", "branch": "develop", "head": "<commit sha 或 null>",
  "assets": 3, "coord": null, "token_required": false
}
```

**`GET /api/assets?rev=HEAD`** —— 按 `id` 升序；只认带 `recipe.json` 或 `meta.json` 的 `assets/<id>/` 目录。

```json
{
  "rev": "HEAD",
  "assets": [
    {"id": "cyl-001", "kind": "recipe", "type": null, "oid": "sha256:…", "size": 120},
    {"id": "paper-001", "kind": "content", "type": "text", "oid": "sha256:…", "size": 20}
  ]
}
```

**`GET /api/assets/<id>`** —— 详情；`recipe` 资产带 `recipe`（完整 IR），内容资产带 `meta`（类型、facet、身份、血缘）。

```json
{
  "id": "cyl-001", "rev": "HEAD", "kind": "recipe", "type": null,
  "pointer": {"version": "zcwt-cas/v1", "oid": "sha256:…", "size": 120},
  "meta": null, "recipe": {"schema": "zcwt/ir@0.1", "nodes": ["…"]}
}
```

**`GET /api/assets/<id>/log`** —— `{"asset", "rev", "commits": [{"sha", "message"}]}`，最新在前。

**`GET /api/assets/<id>/diff`** —— 返回 `{"asset", "from", "to", "diff"}`；`diff` 与 `Repo.diff` 同构：
配方资产是 IR 操作级 diff（`from` / `to` / `changes` / `summary`），内容资产另带
`strategy` / `type` / `facets` / `degraded_facets`；两者都有 `revs` 与 `snapshot`。
不给 `from` 时取该资产上一个提交（`repo.log(asset, limit=2)[1].sha`）；只有一个提交时返回 409 `no_baseline`。

**`GET /api/assets/<id>/verify`**

```json
{
  "asset": "paper-001", "rev": "HEAD", "kind": "content", "ok": true,
  "rebuild_hash": "sha256:…", "stored_hash": "sha256:…",
  "degraded": [], "unresolved": []
}
```

- 内容资产：`CasStore.verify_blob` 流式校验（逐块校验块哈希，整体 sha256 边读边算）；快照缺失或损坏时 `ok: false`。
- 配方资产：`kernel_for(recipe)` 选内核后重放，与指针里的 `rebuild_hash` 比对；`unresolved` 非空即漂移（`ok: false`）。
- 内核无法确定 / FreeCAD 不可用 / 配方不合法 → 422 `verify_error`。

**`GET /api/assets/<id>/content`** —— 响应头带 `Content-Type: application/octet-stream`、
`Content-Disposition: attachment; filename="<id>"`、`X-ZCWT-Oid`；服务端先 `get_to_file` 整份校验到临时文件，
通过后再按 64 KiB 逐块写出，损坏时回 500 且不发出任何内容字节。

**`GET /api/locks`** —— `{"source": "local" | "remote", "locks": [{"asset", "owner", "reason", "created"}]}`。

**`GET /api/reviews`** —— `{"source": "local" | "remote", "reviews": [<Review.to_dict()>]}`。

## 3. 网页

`/` 返回内嵌单页（纯 HTML/CSS/JS，无外部资源，支持浅色 / 深色）：

- 顶栏：仓库名、分支、HEAD、协调服务状态、「刷新」；
- 左栏：资产列表（id + kind / type / 大小）、锁表、审阅表；
- 右栏：资产详情（oid / size / version、配方或元数据 JSON），以及「日志」「与上一版对比」「校验」「下载内容」；
- 所有数据都来自 `/api/*`，页面里不嵌仓库数据；节点用 `textContent` 构造，不拼 HTML。

开启 token 时：页面本身照常打开，首次请求得到 401 后在顶栏显示令牌输入框；令牌存 `localStorage`
（键 `zcwt-web-token`），之后的请求都带 `Authorization: Bearer`。下载经 `fetch` 取回 `Blob` 再触发保存，
大文件会整份进入浏览器内存（脚本直接访问 `/content` 则没有这个限制）。

## 4. 协调服务与降级

- 未配置协调服务：`/api/locks`、`/api/reviews` 读本地 `.zcwt/locks.json`、`.zcwt/reviews.json`（`source: local`）。
- 配置协调服务：读服务端 `/v1/locks`、`/v1/reviews`（`source: remote`），多台机器看到同一份。
- 协调服务不可达：**仍返回 200**，`locks` / `reviews` 为空列表并附 `error`（如「无法连接协调服务 …」），
  **不回退**到本地文件，避免把两份状态混在一起；网页会把 `error` 显示在对应面板。

## 5. 限制

- 只读；写操作（提交、加锁、审阅决定、合并）仍走 CLI / SDK。
- 单进程 `ThreadingHTTPServer`，无 TLS、无限流、无多用户鉴权（token 是共享口令）。
- 每次请求都会起 `git` 子进程读仓库；资产列表为整个版本的 `assets/`，没有分页与搜索。
- 语义 diff 与类型提取仍会把快照整份读入内存（与 CLI 一致）；下载与校验是流式的。
- 配方资产校验会真实重放（FreeCAD 配方需要 `freecadcmd`）。
- 没有预览渲染（图片 / 视频 / 三维模型的内嵌预览）、没有写操作页面。

## 6. 测试与演示

- `tests/test_web.py`：网页与路由、仓库概况、列表与详情、日志、diff（配方 / 内容 / 基线缺失）、
  校验（内容篡改、内核与驱动失败）、内容下载（多块往返、HEAD、损坏、清单缺失）、
  锁与审阅（本地、协调服务、不可达降级）、token 鉴权、只读约束、空仓库、CLI `serve`。
- `scripts/demo_web.py`：起一个临时仓库与浏览服务，依次调用各接口并打印结果。
