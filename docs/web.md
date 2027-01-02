# 仓库服务（M8 雏形）

把本地仓库以 **HTTP JSON API + 内嵌单页网页** 提供出来，在浏览器或脚本里查看与修改：
资产列表与详情、提交历史、语义 diff、校验结果、快照下载与内嵌预览（文本、图片、音频、视频、PDF、圆柱 / 长方体配方示意图），锁表与审阅表、离线队列（查看 + 重放自己的条目），以及
加锁 / 解锁、发起审阅、评论、结论、提交内容、提交配方、合并到 HEAD。

- 实现：`src/zcwt/core/web.py`（`RepoWebServer`），基于标准库 `ThreadingHTTPServer`，无第三方依赖；
  每用户令牌存储见 `src/zcwt/core/users.py`（`UserStore`）。
- 读接口只接受 `GET` / `HEAD`，写接口接受 `POST` / `PUT` / `DELETE`；写接口都走仓库 RBAC（见第 4 节）。
- 鉴权支持两种凭证，可同时配置：**每用户登录令牌**（令牌与操作者绑定，见 1.2）与**共享令牌**（`--token` / `--write-token`，见 1.1）。
- 默认只监听 `127.0.0.1:8788`；对外提供服务时请放在 TLS 反向代理之后。
- 接口版本 `API_VERSION = "0.7"`（`/api/repo` 的 `version` 字段；0.3 新增 `/api/assets/<id>/preview` 与 `/content?inline=1`；0.4 起 `/preview` 增加 `pdf` 模式，`/content?inline=1` 识别 `application/pdf`；0.5 起 `/api/assets` 支持 `q / kind / type / limit / offset` 与分页元数据；0.6 起新增只读接口 `/api/queue`；0.7 起新增 `POST /api/queue/flush`）。

## 1. 启动

```sh
python3 -m zcwt.cli -C <repo> user add alice --role owner     # 生成个人访问令牌（只显示一次）
python3 -m zcwt.cli -C <repo> serve [--host 127.0.0.1] [--port 8788] [--users FILE] \
    [--token s3cret] [--write-token w3cret] [--actor alice] [--max-upload 67108864] [--verbose]
python3 -m zcwt.cli --coord http://127.0.0.1:8787 -C <repo> serve     # 锁与审阅读协调服务
```

| 选项 | 环境变量 | 说明 |
| --- | --- | --- |
| `--host` / `--port` | — | 监听地址，缺省 `127.0.0.1:8788`；`--port 0` 取随机空闲端口（测试用），启动行打印实际地址 |
| `--users` | `ZCWT_WEB_USERS` | 每用户登录令牌文件；缺省 `<repo>/.zcwt/users.json`，该文件存在时自动启用每用户登录 |
| `--token` | `ZCWT_CAS_TOKEN` | 共享读令牌；开启后 `/api/*` 需要 `Authorization: Bearer <token>` |
| `--write-token` | `ZCWT_WEB_WRITE_TOKEN` | 共享写令牌；开启后写接口（POST / PUT / DELETE）必须带它，读接口也接受它 |
| `--actor` | `ZCWT_USER` | 默认操作者（共享令牌 / 未鉴权时请求没带 `X-ZCWT-Actor` 使用）；都没有则为 `local` |
| `--max-upload` | — | 上传请求体上限（字节），缺省 64 MiB（`MAX_UPLOAD_BYTES`）；小于 1 拒绝启动 |
| `--coord` | `ZCWT_COORD_REMOTE` | 协调服务地址；协调服务的 token 同样取 `ZCWT_CAS_TOKEN` |

- 仓库路径来自全局 `-C/--repo`；目录不是 ZCWT 仓库时启动失败（`RepoError`）；`--users` 指向的文件不存在或格式不合法时启动失败。
- 启动行会打印：地址、仓库、协调服务、读鉴权、写鉴权、默认操作者。启用每用户登录时读鉴权显示 `每用户登录（N 个用户，文件路径）`。

### 1.1 共享令牌规则（`--token` / `--write-token`）

| 读令牌 `--token` | 写令牌 `--write-token` | 读接口接受 | 写接口接受 |
| --- | --- | --- | --- |
| 未设 | 未设 | 无需令牌 | 无需令牌 |
| 设了 | 未设 | 读令牌 | 读令牌（沿用） |
| 设了 | 设了（相同） | 两者皆可 | 读令牌 |
| 设了 | 设了（不同） | 读令牌或写令牌 | 只有写令牌 |
| 未设 | 设了 | 读令牌或写令牌 | 只有写令牌 |

- 共享令牌是**共享口令**：操作者由请求头 `X-ZCWT-Actor` 声明（缺省 `--actor` / `ZCWT_USER` / `local`），服务端不校验它与谁对应，只按 `members.json` 的角色判权限。
- 读鉴权失败：401 `unauthorized`；写鉴权失败：401 `write_unauthorized`；两者都带 `WWW-Authenticate: Bearer`。
- 令牌比较用 `hmac.compare_digest`。

### 1.2 每用户登录令牌（推荐）

每个用户一枚高熵随机令牌，**令牌绑定操作者**：请求的操作者就是令牌的主人，不能再借 `X-ZCWT-Actor` 换成别人。

- **令牌文件**：`<repo>/.zcwt/users.json`（在 `.gitignore` 里，不入库、不随仓库分发；可用 `--users` / `ZCWT_WEB_USERS` 改路径）：

  ```json
  {"version": 1, "users": {"alice": {"hash": "sha256:<hex>"}}}
  ```

  只保存令牌的 SHA-256 摘要，令牌明文只在生成时显示一次；文件权限 0600，原子写。
- **管理命令**：

  ```sh
  zcwt -C <repo> user add alice [--token T] [--role owner]   # 添加用户并生成令牌；--role 同时在 members.json 登记角色
  zcwt -C <repo> user list                                    # 列出用户与角色（未登记 / 单用户模式会有提示）
  zcwt -C <repo> user rotate alice [--token T]                # 轮换令牌，旧令牌立即失效
  zcwt -C <repo> user remove alice                            # 移除用户，令牌立即失效
  ```

  令牌至少 16 个可见 ASCII 字符（缺省 `zcwt_` + `secrets.token_urlsafe(24)`），不能与其他用户重复。不在 `members.json` 的用户按 `viewer`（只读）处理；没有 `members.json` 时是单用户模式，全部放行。
- **请求**：`Authorization: Bearer <个人令牌>`，读和写用同一枚令牌，权限由该用户在 `members.json` 中的角色决定（`viewer` 只读、`contributor` 可提交 / 加锁 / 发起审阅 / 评论、`maintainer` 可给结论 / 解他人锁、`owner` 另有 `admin`）。
- **绑定**：带上与令牌主人不同的 `X-ZCWT-Actor` → 403 `actor_mismatch`（`令牌绑定用户 'alice'，不能以 'bob' 的身份操作`）；不带或与令牌一致则放行。
- **热重载**：增删用户、轮换令牌后无需重启服务，下次请求按文件 mtime 自动生效；文件被改坏时保留上一次成功加载的名单（`/api/*` 不会因此全部 500）。
- **与共享令牌并存**：配了 `users` 时三条路径都可认证 —— 用户令牌（绑定操作者）、共享令牌（旧规则）、未配置任何凭证时放行。共享只读令牌在设了独立写令牌时仍不能写（401 `write_unauthorized`）；用户令牌总能写（再受 RBAC 约束）。
- **未鉴权**：`--token`、`--write-token`、`users` 都没有时，`/api/*` 不需要凭证，操作者取 `X-ZCWT-Actor` / 默认操作者（与之前一致）。

### 1.3 鉴权模式接口

- `GET /api/auth`（免鉴权，不含仓库数据）：`auth_required` / `token_required` / `write_token_required` / `separate_write_token` / `user_tokens` / `default_actor`。网页在登录前用它决定显示「登录」还是「令牌 / 操作者」栏。
- `GET /api/me`（需要有效凭证）：当前操作者、凭证类型（`user` / `shared` / `open`）、角色、权限列表、`can_write`。网页登录后用它显示身份徽章。

## 2. 接口

### 2.1 读接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 内嵌单页网页（不含仓库数据） |
| GET | `/api/auth` | 鉴权模式（免鉴权）：是否需要令牌、是否启用每用户令牌、默认操作者 |
| GET | `/api/me` | 当前身份：操作者、角色、权限、能否写 |
| GET | `/api/repo` | 仓库概况：名称、分支、HEAD、资产数、协调服务、鉴权要求、默认操作者 |
| GET | `/api/types` | 类型注册表：`id` / `parent` / 生效 `mode` / `facets` / `merge` |
| GET | `/api/assets[?rev=HEAD&q=&kind=&type=&limit=&offset=]` | 资产列表：`id` / `kind` / `type` / `oid` / `size`；`q` 搜索、`kind` / `type` 过滤、`limit`（缺省 100，最多 500）/ `offset` 分页，附 `total` / `has_more` / `query` |
| GET | `/api/assets/<id>[?rev=HEAD]` | 资产详情：`kind`、`pointer`、`meta`、`recipe` |
| GET | `/api/assets/<id>/log[?limit=20]` | 该资产的提交历史（`limit` 1..200） |
| GET | `/api/assets/<id>/diff[?from=&to=]` | 语义 diff；`from` 缺省为上一个改动该资产的提交 |
| GET | `/api/assets/<id>/verify[?rev=HEAD]` | 校验：内容资产流式校验快照，配方资产重放配方 |
| GET | `/api/assets/<id>/content[?rev=HEAD][&inline=1]` | 流式下载快照内容（先整份校验，再逐块写出）；`inline=1` 时按魔数识别出的图片 / 音频 / 视频以内联方式返回 |
| GET | `/api/assets/<id>/preview[?rev=HEAD&max=65536]` | 预览：文本类内容返回前 `max` 字节文本，其余返回 `preview` 提示（`image` / `audio` / `video` / `pdf` / `none`） |
| GET | `/api/locks` | 锁表（`source: local \| remote`） |
| GET | `/api/locks/<asset>` | 单个资产的锁（`source`、`lock`；未锁 404 `lock_not_found`） |
| GET | `/api/reviews[?status=open\|approved\|rejected]` | 审阅表（`source: local \| remote`） |
| GET | `/api/reviews/<id>` | 单条审阅（`source`、`review`；不存在 404 `review_not_found`） |
| GET | `/api/queue` | 离线队列（只读，`source: local`）：`path`、`pending` / `failed` 计数与 `entries`（本机 `.zcwt/coord-queue.json` 的条目，见 2.4 与第 5 节）；重放见 `POST /api/queue/flush` |

`rev` 可以是任何 Git 版本（`HEAD`、`HEAD~2`、提交 sha、分支名）；缺省 `HEAD`。

### 2.2 写接口

| 方法 | 路径 | 请求体 | 成功响应 |
| --- | --- | --- | --- |
| PUT | `/api/locks/<asset>` | JSON `{"reason": "…"}`（可空） | 200 `{"lock", "actor"}` |
| DELETE | `/api/locks/<asset>` | 无 | 200 `{"lock", "actor"}`（被释放的锁） |
| POST | `/api/reviews` | JSON `{"asset", "from", "to", "title"}` | 201 `{"review"}` |
| POST | `/api/reviews/<id>/comments` | JSON `{"body"}` | 200 `{"review"}` |
| POST | `/api/reviews/<id>/decisions` | JSON `{"verdict": "approved" \| "rejected", "note"}` | 200 `{"review"}` |
| POST | `/api/assets/<id>/content?type=<类型>&message=<说明>` | 原始字节（任意 `Content-Type`） | 201 `{"asset", "kind": "content", "type", "commit": {"sha", "message"}, "oid", "size"}` |
| POST | `/api/assets/<id>/recipe` | JSON `{"recipe": {...}, "message": "…"}` | 201 `{"asset", "kind": "recipe", "type": null, "commit", "oid", "size", "rebuild_hash"}` |
| POST | `/api/assets/<id>/merge` | JSON `{"theirs", "message", "base", "review"}` | 200 `{"asset", "merged", "strategy", "base", "ours", "theirs", "commit", "conflicts"}` |
| POST | `/api/queue/flush` | JSON `{"dry_run": false}`（可空；`dry_run` 必须是布尔值） | 200 `{"actor", "dry_run", "ok", "skipped", "failed", "pending", "deferred", "stopped", "reason", "items"}`（见 2.4） |

约定：

- **操作者**：用户令牌 → 令牌绑定的用户（带不同的 `X-ZCWT-Actor` → 403 `actor_mismatch`）；共享令牌或未鉴权 → 请求头 `X-ZCWT-Actor`（去首尾空白），没有则用服务端默认操作者，超过 128 字符或含控制字符 → 400 `invalid_actor`。
  每个写请求按操作者构造 `Repo(root, actor=…, coord=…)`，提交作者、锁持有人、审阅发起人 / 评论人 / 结论人都记为该操作者。
- **权限**：按 `<repo>/members.json` 的角色检查（`read / commit / lock / unlock.any / review.open / review.comment / review.decide / admin`），
  不足 → 403 `forbidden`；没有 `members.json` 时单用户放行（与 CLI 一致）。
- **串行**：所有写请求在进程内由一把锁串行执行，避免并发提交争用 Git 索引；读请求不经过这把锁。
- **请求体**：`Content-Length` 必须给出且合法（否则 411 `length_required` / 400 `invalid_length`）；读不满 → 400 `incomplete_body`；
  超过上限 → 413 `too_large`（并尽量把请求体读掉再回应）；JSON 接口的请求体上限 1 MiB，且必须是对象（否则 400 `invalid_json` / `invalid_request`）。
- **加锁**：`reason` 非字符串 → 400 `invalid_request`；资产已被他人锁定 → 409 `lock_held`；重复解锁或未锁 → 404 `lock_not_found`。
- **发起审阅**：`asset` 必填；`from` 缺省 `HEAD~1`，`to` 缺省 `HEAD`；字段非字符串 → 400 `invalid_request`，id 不合法 → 400 `invalid_asset`；审阅 id 形如 `r-0001`，依次递增。
- **评论 / 结论**：`body` 必须是非空字符串；`verdict` 只能是 `approved` / `rejected`；审阅已结束 → 409 `review_conflict`；结论人不能是发起人本人 → 403 `forbidden`。
- **提交内容**：查询参数 `type` 必填（来自 `/api/types` 或内置注册表）；`message` 缺省 `提交资产 <id>`；资产被他人锁定 → 409 `locked`；
  内容与 HEAD 相同 → 409 `no_changes`；未知类型 → 422 `invalid_type`；内容不满足类型要求 → 422 `validation_error`；id 不合法 → 400 `invalid_asset`。
- **提交配方**：`recipe` 必须是 JSON 对象；按配方线索选内核（`kernel_for`）后重放；内核无法确定 → 422 `kernel_error`；
  配方不合法 → 422 `validation_error`；重放有未完成节点（如带 `refs` 依赖外部文件）→ 422 `replay_error`，不产生提交。
- **合并**：`theirs` 必填（分支 / sha / 其他版本）；`base`、`review`（审阅 id，`manual` 策略需要）可选；资产需在当前 HEAD 已存在（仅存在于 `theirs` 的新资产不由该接口引入，否则 404 `asset_not_found`）；
  策略与 CLI `merge` 相同（`identical / fast-forward / up-to-date / ir / text / manual / lock`）；合并成功且产生新提交时 `merged: true`、`commit` 为新提交；
  无冲突但无需提交时 `merged: false`、`commit: null`；冲突 → 409 `merge_conflict`，响应另带 `conflicts` 列表，HEAD 不变；
  `lock` 策略（binary 等）非锁持有人合并 → 409 `merge_error`；`manual` 策略缺审阅或审阅未通过 → 409 `merge_error`。

### 2.3 响应约定

- 成功：JSON（内容下载为二进制），`Cache-Control: no-store`，`X-Content-Type-Options: nosniff`。
- 失败：`{"error": 代码, "message": 说明}`（合并冲突另带 `conflicts`）。

  | 状态码 | `error` | 场景 |
  | --- | --- | --- |
  | 400 | `invalid_asset` | 资产 id 不合法 |
  | 400 | `invalid_request` | 查询参数 / 请求体字段不合法 |
  | 400 | `invalid_json` | 请求体不是合法 JSON |
  | 400 | `invalid_actor` | 操作者名称过长或含控制字符 |
  | 400 | `invalid_length` / `incomplete_body` | `Content-Length` 不合法 / 请求体读不满 |
  | 400 | `unknown_rev` | 版本无法解析为 commit |
  | 401 | `unauthorized` | 读接口缺少或错误的令牌 |
  | 401 | `write_unauthorized` | 写接口缺少可写的令牌（共享只读令牌在设了独立写令牌时） |
  | 403 | `forbidden` | RBAC 权限不足；审阅人不能是发起人本人 |
  | 403 | `actor_mismatch` | `X-ZCWT-Actor` 与用户令牌绑定的操作者不一致 |
  | 404 | `asset_not_found` | 该版本下没有这个资产（或仓库还没有任何提交） |
  | 404 | `not_found` | 未知路径 |
  | 404 | `blob_not_found` | 快照清单缺失（下载与文本预览） |
  | 404 | `lock_not_found` | 资产未锁定 |
  | 404 | `review_not_found` | 审阅不存在 |
  | 405 | `method_not_allowed` | 路径不支持该方法（带 `Allow`） |
  | 409 | `no_baseline` | diff 没有显式 `from`，且该资产只有一个提交 |
  | 409 | `no_changes` | 提交内容与 HEAD 相同 |
  | 409 | `locked` | 资产被他人锁定，不能提交 |
  | 409 | `lock_held` | 资产已被他人锁定，不能加锁 |
  | 409 | `review_conflict` | 审阅已结束，不能再评论 / 结论 |
  | 409 | `merge_conflict` | 合并冲突（带 `conflicts`） |
  | 409 | `merge_error` | 合并无法进行（`manual` 缺审阅 / 审阅未通过、`lock` 策略非持有人等） |
  | 411 | `length_required` | 写请求缺少 `Content-Length` |
  | 413 | `too_large` | 请求体超过上限 |
  | 422 | `verify_error` | 校验无法进行（缺重放内核、FreeCAD 不可用、配方不合法） |
  | 422 | `validation_error` | 配方 / 内容不合法 |
  | 422 | `invalid_type` | 未知的类型 id |
  | 422 | `kernel_error` | 配方无法确定重放内核 |
  | 422 | `replay_error` | 配方重放未完成（unresolved 节点） |
  | 500 | `corrupt_blob` | 快照块缺失 / 损坏、大小或摘要不符（下载、校验、文本预览、PDF 魔数识别） |
  | 500 | `io_error` | 内容下载写临时文件失败 |
  | 500 | `queue_error` | 离线队列文件损坏，无法重放（`POST /api/queue/flush`） |
  | 500 | `repo_error` | 其他仓库读写失败 |
  | 500 | `internal_error` | 未预期的异常 |
  | 502 | `coord_error` | 协调服务不可达（写操作与单条查询） |

- `HEAD` 与 `GET` 同状态码、同响应头，只是不写响应体。
- 405 的 `Allow` 按路径给出，例如 `/api/assets/<id>/content` 为 `GET, HEAD, POST`，`/api/locks/<asset>` 为 `GET, HEAD, PUT, DELETE`，`/api/reviews` 为 `GET, HEAD, POST`，`/api/queue/flush` 为 `POST`，只读动作（含 `/preview`、`/log`、`/diff`、`/verify`）与 `/api/auth`、`/api/me`、`/api/types`、`/api/queue` 为 `GET, HEAD`。

### 2.4 各接口字段

**`GET /api/auth`**（免鉴权）

```json
{
  "auth_required": true, "token_required": false, "write_token_required": true,
  "separate_write_token": false, "user_tokens": true, "default_actor": "alice"
}
```

- `auth_required`：任一凭证（用户令牌 / 共享读令牌 / 共享写令牌）是否必需；`token_required`：是否设了共享读令牌 `--token`；`write_token_required`：写操作是否需要凭证；`separate_write_token`：是否设了与读令牌不同的共享写令牌；`user_tokens`：是否启用每用户登录令牌。

**`GET /api/me`**（需要有效凭证）

```json
{
  "actor": "alice", "kind": "user", "role": "owner", "single_user": false,
  "permissions": ["read", "commit", "lock", "unlock.any", "review.open", "review.comment", "review.decide", "admin"],
  "can_write": true
}
```

- `kind`：`user`（个人令牌，`actor` 即令牌主人）/ `shared`（共享令牌，`actor` 取 `X-ZCWT-Actor` 或默认操作者）/ `open`（服务端未配置任何凭证，操作者取 `X-ZCWT-Actor` 或默认操作者）。
- `role`：`members.json` 中的角色；单用户模式（没有 `members.json`）为 `null` 且 `single_user: true`；`members.json` 存在但操作者未登记时 `role: null`、权限只有 `read`。
- `permissions`：按 `Policy` 算出的允许动作（`read / commit / lock / unlock.any / review.open / review.comment / review.decide / admin`）。
- `can_write`：凭证可写且角色含任一写动作（viewer、共享只读令牌为 `false`）。

**`GET /api/repo`**

```json
{
  "service": "zcwt-web", "version": "0.5",
  "repo": "repo", "branch": "develop", "head": "<commit sha 或 null>",
  "assets": 3, "coord": null,
  "auth_required": false, "token_required": false, "write_token_required": false,
  "separate_write_token": false, "user_tokens": false, "default_actor": "alice"
}
```

**`GET /api/types`**

```json
{
  "types": [
    {"id": "asset", "parent": null, "mode": "snapshot", "facets": [], "merge": "manual"},
    {"id": "text", "parent": "asset", "mode": "recipe", "facets": ["text"], "merge": "auto"},
    {"id": "binary", "parent": "asset", "mode": "snapshot", "facets": [], "merge": "lock"}
  ]
}
```

**`GET /api/assets?rev=HEAD&q=&kind=&type=&limit=&offset=`** —— 按 `id` 升序；只认带 `recipe.json` 或 `meta.json` 的 `assets/<id>/` 目录。

```json
{
  "rev": "HEAD",
  "assets": [
    {"id": "cyl-001", "kind": "recipe", "type": null, "oid": "sha256:…", "size": 120},
    {"id": "paper-001", "kind": "content", "type": "text", "oid": "sha256:…", "size": 20}
  ],
  "total": 2, "limit": 100, "offset": 0, "has_more": false,
  "query": {"q": null, "kind": null, "type": null}
}
```

- **搜索 `q`**：资产 `id` 的子串匹配，不区分大小写（`casefold`）；前后空白去掉，空串等同不搜索；最长 128 个字符。不搜类型、不搜内容。
- **过滤 `kind`**：`recipe` 或 `content`；**过滤 `type`**：内容资产的类型 id（精确匹配，配方资产 `type` 为 `null`，带 `type` 时不会命中）。两者可同时给。
- **分页 `limit` / `offset`**：`limit` 缺省 100、允许 1..500；`offset` 缺省 0、不小于 0。先过滤后分页，`total` 是过滤后的总数，`assets` 只是本页；
  `has_more = offset + len(assets) < total`。`offset` 超过总数时 `assets` 为空、`total` 不变。
- `query` 回显生效的搜索 / 过滤条件（未给或为空白时为 `null`）。没有 `q` / `kind` / `type` 时只为本页资产读指针与元数据（不为整份列表逐个起 `git`）；有 `kind` / `type` 过滤时需要先取全部候选的摘要再过滤。
- 不兼容旧调用的地方只有一处：`assets` 不再保证是整份列表，缺省最多 100 条；需要全部时请翻页或加大 `limit`。
- 非法参数（`limit` 越界 / 非整数、`offset` 为负 / 非整数、未知 `kind`、`q` 过长）→ 400 `invalid_request`；未知 `rev` → 400 `unknown_rev`。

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

**`GET /api/assets/<id>/content[?inline=1]`** —— 默认响应头带 `Content-Type: application/octet-stream`、
`Content-Disposition: attachment; filename="<id>"`、`X-ZCWT-Oid`；服务端先 `get_to_file` 整份校验到临时文件，
通过后再按 64 KiB 逐块写出，损坏时回 500 且不发出任何内容字节。

- **内联（`inline=1` / `true` / `yes`）**：校验通过后读文件头 1024 字节，按魔数识别类型（不看资产声明的 `type`，也不信任文件扩展名）：

  | 识别结果 | `Content-Type` |
  | --- | --- |
  | PNG / JPEG / GIF / WebP / BMP | `image/png` `image/jpeg` `image/gif` `image/webp` `image/bmp` |
  | SVG（可带 XML 声明与注释的 `<svg`） | `image/svg+xml` |
  | Ogg / FLAC / MP3（`ID3` 或 `0xFFEx` 帧头）/ WAV / M4A | `audio/ogg` `audio/flac` `audio/mpeg` `audio/wav` `audio/mp4` |
  | MP4（`ftyp` 且不是 M4A / M4B / M4P）/ WebM | `video/mp4` `video/webm` |
  | PDF（文件头 `%PDF-`） | `application/pdf` |

  识别为以上之一时：`Content-Type` 为对应 MIME，`Content-Disposition: inline; filename="<id>"`，并加
  `Content-Security-Policy: sandbox; default-src 'none'`（直接打开 SVG 时禁止脚本与外部加载）；`nosniff` 与 `X-ZCWT-Oid` 照旧。
  PDF 也带这条 sandbox 策略：部分浏览器直接打开这类 PDF 时可能改为下载而不是内嵌阅读，网页预览不受影响（走 `Blob` URL，不带 CSP 头）。
  其余（文本、二进制、配方、无法识别的格式，以及非 1 的 `inline` 值）仍是 `application/octet-stream` + `attachment`，不带 CSP 头。
  内容本身先整份校验再发出，所以即使是内联请求，损坏的快照也不会流出任何字节。
- 流式写出：每 64 KiB 一块写到连接，客户端断开即停止；`HEAD` 只返回响应头（含 `Content-Length`）。

**`GET /api/assets/<id>/preview[?rev=HEAD&max=65536]`** —— 预览元数据与文本前缀（JSON）：

```json
{
  "asset": "paper-001", "rev": "HEAD", "kind": "content", "type": "text",
  "size": 125, "preview": "text", "limit": 65536, "text": "# 标题\n\n正文。\n", "truncated": false
}
```

- `preview`：`text`（类型生效 facets 含 `text` 或 `dataset` 的内容资产）/ `image` / `audio` / `video`（`type` 分别为 `image` / `audio` / `video` 的内容资产）/
  `pdf`（按魔数兜底识别出的 PDF）/ `none`（其余内容资产与全部配方资产）。
- PDF 识别不看声明类型：类型注册表里没有 `pdf` 类型，所以声明为 `binary` / `asset` 等（类型本身没有内建预览）的内容资产，
  会用 `CasStore.read_prefix` 取前 1024 字节按魔数判断，文件头是 `%PDF-` 时 `preview` 为 `pdf`（同样整份校验，清单缺失 404、损坏 500）。
  声明为 `text` / `image` / `audio` / `video` 的资产仍按类型给出的模式预览，不做魔数覆盖。
- 只有 `preview: "text"` 时 `text` 为字符串（其余为 `null`），按**字节**取前 `max` 字节后用 UTF-8 解码（`errors="replace"`，截在半个字符上会出现 `\ufffd`）；
  `truncated = 是否还有更多字节`；`size` 为内容总字节数。`max` 缺省 65536，允许 1..1048576（1 MiB），非整数或越界 → 400 `invalid_request`。
  读取用 `CasStore.read_prefix`：逐块校验块哈希、边读边算整体 sha256，**整份校验通过才返回**（所以大文件的文本预览仍会读完整个快照）。
- 非文本预览（`image` / `audio` / `video` / `pdf`）不返回内容字节，网页再请求 `/content?inline=1`；`text` 与 `truncated` 此时恒为 `null` / `false`。
- 配方资产：`kind: "recipe"`、`type: null`、`preview: "none"`，`size` 取指针里的 `size`（IR 字节数）；内容预览由网页根据配方自行绘制（见第 3 节）。
- 快照清单缺失 → 404 `blob_not_found`；块缺失 / 损坏 → 500 `corrupt_blob`。

**`GET /api/locks`** —— `{"source": "local" | "remote", "locks": [{"asset", "owner", "reason", "created"}]}`。

**`GET /api/locks/<asset>`** —— `{"source": …, "lock": {"asset", "owner", "reason", "created"}}`。

**`GET /api/reviews`** —— `{"source": "local" | "remote", "reviews": [<Review.to_dict()>]}`。

**`GET /api/reviews/<id>`** —— `{"source": …, "review": <Review.to_dict()>}`；字段
`id / asset / from / to / title / author / status / created / comments / decided_by / decision_note / decided_at`，
`comments` 每项为 `{"author", "created", "body"}`。

**`GET /api/queue`** —— `{"source": "local", "path": ".zcwt/coord-queue.json", "pending": 1, "failed": 1, "entries": [...]}`。
每条条目是 `QueueEntry.to_dict()`（`id / action / actor / params / created / key / status / attempts / last_error / failed_at`）另加 `target`（操作对象：资产 id 或审阅 id）与 `summary`（一行可读摘要，如 `cyl-001（改半径）`）；
`pending` / `failed` 分别按 `status` 计数。队列文件不存在视为空队列；文件损坏时仍 200，`entries` 为空并附 `error`（如「离线队列文件无法读取 …」）。

**`POST /api/queue/flush`** —— 重放离线队列里**当前操作者自己的**待重放条目（幂等，可重复调用；需要写令牌，走仓库写锁串行）。
请求体 `{"dry_run": false}`（可空；`dry_run` 非布尔值 → 400 `invalid_request`；未配置协调服务 → 400 `invalid_request`；队列文件损坏 → 500 `queue_error`）。响应：

```json
{"actor": "alice", "dry_run": false, "ok": 1, "skipped": 0, "failed": 0, "pending": 1, "deferred": 1,
 "stopped": false, "reason": "",
 "items": [{"id": "q-0001", "action": "lock.acquire", "actor": "alice", "target": "paper-001",
            "summary": "paper-001（离线加锁）", "outcome": "ok", "detail": "锁 paper-001 持有人 alice"}]}
```

- 只处理 `entry.actor == 当前操作者`、且当前操作者按 `members.json` 有对应权限的 `pending` 条目
  （`lock.acquire / lock.release` 要 `lock`，`review.open / review.comment / review.decide` 同名权限）；
  他人的条目与无权限的条目**保持 pending 不动**，条数计入 `deferred`（`items` 里不出现）。
- `items[].outcome`：`ok` 成功 / `skipped` 已生效跳过 / `failed` 业务拒绝（条目标记 `failed` 保留）/ `pending` 未处理（协调服务不可达或鉴权 / 服务端错误时停止）。
- 协调服务不可达时队列不变，**仍返回 200**：`stopped: true`、`reason` 为原因、该条 `outcome: "pending"`；`failed` 不会因此增加。
- `dry_run: true`：不改动队列，只按同一范围列出将重放的条目（`outcome: "pending"`、`detail: "（dry-run，未执行）"`）。
- `pending` 是重放后队列里剩余的 `pending` 条数（含 `deferred` 的）；`skipped` 计入成功但不计入 `ok`。

**`PUT /api/locks/<asset>`** / **`DELETE /api/locks/<asset>`**

```json
{"lock": {"asset": "cyl-001", "owner": "alice", "reason": "写第三章", "created": "…"}, "actor": "alice"}
```

**`POST /api/reviews`**（201）、**`POST /api/reviews/<id>/comments`**、**`POST /api/reviews/<id>/decisions`**

```json
{"review": {"id": "r-0001", "asset": "cyl-001", "from": "HEAD~1", "to": "HEAD", "title": "改半径",
  "author": "alice", "status": "open", "created": "…",
  "comments": [{"author": "bob", "created": "…", "body": "没问题"}],
  "decided_by": null, "decision_note": "", "decided_at": null}}
```

**`POST /api/assets/<id>/content?type=text&message=…`**（201）

```json
{"asset": "paper-002", "kind": "content", "type": "text",
 "commit": {"sha": "…", "message": "论文初稿"}, "oid": "sha256:…", "size": 20}
```

**`POST /api/assets/<id>/recipe`**（201）

```json
{"asset": "cyl-002", "kind": "recipe", "type": null,
 "commit": {"sha": "…", "message": "初始圆柱"}, "oid": "sha256:…", "size": 120,
 "rebuild_hash": "sha256:…"}
```

**`POST /api/assets/<id>/merge`**（200）

```json
{"asset": "paper-001", "merged": true, "strategy": "text", "base": "<sha>",
 "ours": "<sha>", "theirs": "<sha>", "commit": {"sha": "…", "message": "合并 feature 到 paper-001"},
 "conflicts": []}
```

冲突时（409）：

```json
{"error": "merge_conflict", "message": "合并 X 存在冲突", "conflicts": ["…"]}
```

## 3. 网页

`/` 返回内嵌单页（纯 HTML/CSS/JS，无外部资源，支持浅色 / 深色）：

- 顶栏：仓库名、分支、HEAD、协调服务状态、身份徽章、「令牌 / 操作者」（每用户登录模式下为「登录」）、「刷新」；
- 鉴权栏（默认收起，按 `/api/auth` 的 `user_tokens` 切换两种形态）：
  - **每用户登录**（`user_tokens: true`）：访问令牌 + 「登录」/「退出登录」与身份说明。操作者由令牌绑定，页面不再发送 `X-ZCWT-Actor`；
    令牌存 `localStorage`（键 `zcwt-web-token`），登录后调用 `/api/me` 显示「登录为 alice · owner」或「· 只读」，退出即清掉本机令牌；
    首次打开或收到 401 自动弹出；共享令牌也可以直接填进登录框（身份显示「共享令牌」）；
  - **共享令牌**（`user_tokens: false`）：读取令牌、写入令牌、操作者，保存到 `localStorage`（键 `zcwt-web-token`、`zcwt-web-write-token`、`zcwt-web-actor`）；
    读取令牌 / 写入令牌任一为空且服务端要求时，或缺少独立写令牌时自动弹出；说明文字提示写操作优先用写入令牌；
- 左栏：
  - 资产列表（id + kind / type / 大小），服务端分页与搜索：
    - 搜索框按 id 子串搜索（不区分大小写），输入停顿 200ms 后请求 `/api/assets?limit=50&offset=0&q=…`；旁边的下拉框按 `kind` 过滤（全部 / 配方 / 内容）；搜索或过滤条件变化时回到第一页；
    - 每页 50 条；下方「上一页 / 下一页」与「第 a–b 条 / 共 N 条」（来自响应的 `offset` / `total` / `has_more`），没有下一页或已在第一页时按钮置灰；没有匹配时显示「（没有匹配的资产）」，无过滤且为空时显示「（暂无资产）」；
  - 「提交资产」：资产 id、方式（内容文件 / 配方 JSON）、类型下拉（来自 `/api/types`，显示 `id（mode · merge …）`）、提交说明、文件或配方 JSON、「提交」；
  - 锁表、审阅表（审阅 id 可点击打开详情）；
  - **离线队列**（`/api/queue`，重放走 `POST /api/queue/flush`）：显示待重放 / 失败条数与一行提示（重放只处理当前操作者自己的条目，幂等可重复；本机也可执行 `zcwt coord flush` 重放、`zcwt coord queue clear --failed` 清除失败条目），
    每条列出 `q-0001 · lock.acquire`、状态（待重放 / 失败）、操作者、摘要与尝试次数，失败条目另显示 `last_error`；
    有待重放条目时显示「试运行」「重放我的条目」两个按钮（写请求，需要写令牌）：「试运行」只列出将重放的条目，「重放我的条目」执行后显示
    「成功 N（已生效跳过 M），失败 K，仍待处理 P，未重放（他人的条目或无权限）D」与逐条结果（`outcome` 中文标签 + `detail`；协调服务不可达时红字「已停止：原因」），并刷新队列、锁表与审阅表；
    空队列显示「（离线队列为空）」，文件损坏时显示服务端 `error`。仓库服务自身不启用离线队列（见第 5 节），条目由本机 CLI 写入，网页只能重放当前操作者自己的条目；
- 右栏：
  - 资产详情：oid / size / version，配方或元数据 JSON；只读动作「日志」「与上一版对比」「校验」「下载内容」；
  - **预览区**（详情里元数据下方，选中资产时自动加载，切换资产即释放旧的 `Blob` URL）：
    - 文本类内容（`preview: "text"`）：调 `/api/assets/<id>/preview`，用 `<pre>` 显示前 64 KiB 文本；被截断时标注「只显示前 N 字节（共 M 字节）；完整内容请下载」，否则标注字节数与类型；空内容显示「（空内容）」；
    - 图片 / 音频 / 视频（`preview: "image" | "audio" | "video"`）：调 `/api/assets/<id>/content?inline=1` 取 `Blob`，`URL.createObjectURL` 后放进 `<img>` / `<audio controls>` / `<video controls>`（`preload="metadata"`），下方标注服务端识别出的 MIME、字节数与资产类型；浏览器无法解码时显示提示（含识别出的 MIME），仍可下载后查看；
    - PDF（`preview: "pdf"`）：同样取 `Blob` 后 `URL.createObjectURL`，放进 `<iframe>`（高 480px，交给浏览器内置阅读器；`Blob` 不带 CSP 头，不受内联响应的 sandbox 策略影响），下方标注 `application/pdf`、字节数、资产类型，并附「在新标签页打开」链接（同一 `Blob` URL）与「或下载后查看」提示；
    - 配方资产：网页按节点顺序求值（`recipeSpec`，规则与演示内核 `CylinderKernel.execute` 一致；参数可以是字面量或 `@name` 引用 `recipe.parameters` 里的具名参数），输出节点的几何类型决定画什么；演示内核会拒绝的配方不画示意图，显示「该配方暂无内嵌预览」：
      - 单草图 + `feature.extrude`：
        - **圆柱**（`sketch.circle(radius)` + `feature.extrude(depth)`）：用 IR 里的 `radius` / `depth` 绘制**等轴测 SVG 示意图**（柱身、顶面、隐藏的底面后半弧、高度与半径尺寸标注）；
        - **长方体**（`sketch.rectangle(width, height)` + `feature.extrude(depth)`）：按等轴测投影（相机在 `+x, +y, +z` 方向）绘制顶面、左面（`y = height`）、右面（`x = width`）三个可见面（不同深浅的填充），被遮挡的三条底边用虚线，并标注 `w` / `h` / `d`；
      - 单草图 + `feature.revolve`（`angle` 缺省或为 360、`axis` 缺省或为 `Z`（大小写不敏感）——与演示内核一致，只认整周绕 Z 轴；草图 `center[0]` 是到旋转轴的径向坐标）：
        - **球体**（圆心在轴上的 `sketch.circle`）：正投影圆 + 赤道椭圆（前半实线、后半虚线）+ 竖直旋转轴虚线 + 半径标注 `r`；
        - **圆环**（圆心离轴 `d > r` 的 `sketch.circle`）：沿 Z 轴向下看的俯视图——外轮廓圆（`R + r`）、内孔圆（`R − r`）、虚线中心圆（`R`），标注大半径 `R` 与小半径 `r`；
        - **圆管**（内缘离轴的 `sketch.rectangle`）：与圆柱相同的等轴测投影（外轮廓 `R`），顶面圆环用 `evenodd` 挖出内孔、孔内画出可见内壁，标注 `h`、`R` 与内半径 `r`；
        - **圆柱**（内缘贴轴的 `sketch.rectangle`，或矩形在轴左侧镜像后）：同圆柱等轴测图；
        - 圆与轴相交（`d ≤ r`）、矩形跨轴、`angle ≠ 360`、`axis ≠ Z` 等内核会拒绝的配方不画示意图；
      - 倒角（`feature.chamfer`，单个圆柱或长方体输入，`size`，规则见 `chamferSpec` 与 `_chamfer` 一致）：
        - **倒角圆柱**（圆柱倒角上圆边）：与圆柱相同的等轴测投影，柱身画到 `z = h − c`，其上是高 `c` 的圆台，顶面缩为半径 `r − c` 的椭圆；标注 `h`、`r`（`z = h − c` 处的圆）与倒角尺寸 `c`；
        - **倒角长方体**（长方体四条竖边倒角）：横截面是切去四个直角的正八边形，画左面（`y = +h/2`）、右面（`x = +w/2`）、`(+x, +y)` 角的倒角面（另两条朝向相机的倒角面在此投影下侧对相机，不画）与八边形顶面，被遮挡的五条底边用虚线；标注 `w` / `h` / `d` 与倒角尺寸 `c`；
        - 倒角尺寸过大（不小于圆柱半径、圆柱高或长方体短边的一半）、对草图或其他结果倒角等内核会拒绝的配方不画；
      - 圆角（`feature.fillet`，单个圆柱或长方体输入，`radius`，规则见 `filletSpec` 与 `_fillet` 一致）：
        - **圆角圆柱**（圆柱圆角上圆边）：与圆柱相同的等轴测投影，柱身画到 `z = h − f`，其上是 1/4 圆环面（表面半径从 `r` 平滑收为 `r − f`，两侧轮廓是圆弧的投影曲线，与柱身相切），顶面缩为半径 `r − f` 的椭圆；圆角带用 `.face-fillet` 填充；标注 `h`、`r`（`z = h − f` 处的圆）与圆角半径 `f`；
        - **圆角长方体**（长方体四条竖边圆角）：横截面是四角内缩为半径 `f` 圆弧的圆角矩形（圆弧用折线近似），画左面（`y = +h/2`）、右面（`x = +w/2`）、`(+x, +y)` 角整段圆角面（1/4 圆柱面，全部朝向相机）、`(+x, −y)` 角与 `(−x, +y)` 角朝向相机的半段圆角面（以投影轮廓线为界）与圆角矩形顶面，被遮挡的底边用虚线；标注 `w` / `h` / `d` 与圆角半径 `f`；
        - 圆角半径过大（不小于圆柱半径、圆柱高或长方体短边的一半）、对草图 / 圆角体 / 倒角体 / 阶梯体等其他结果圆角等内核会拒绝的配方不画；
      - 多特征（两段「草图 + 拉伸」再用 `bool.union` / `bool.cut` 合并，或两个实体用 `bool.intersect` 求交，演示内核只做可解析的同轴布尔，规则见 `booleanSpec` 与 `_union` / `_cut` / `_intersect` 一致）：
        - **阶梯轴**（`bool.union` 两个同轴圆柱，第二段叠在第一段上面）：自下而上逐段画柱身 + 顶面（下一段更细时顶面是圆环，更粗时顶面被上一段挡住不画），左侧标注总高 `H`，右侧逐段标注 `r` / `h`；
        - **阶梯块**（`bool.union` 两个同轴长方体）：自下而上逐段画左面 / 右面 / 顶面三个可见面，最底一段画被遮挡的三条虚线底边，底段标注 `w` / `h`，各段 `w` / `h` / `d` 见说明文字；
        - **带孔平板**（`bool.cut` 长方体 − 同轴圆柱打通孔）：与长方体相同的等轴测投影，顶面用 `evenodd` 挖出椭圆孔口并画出孔内可见的后半圈孔壁，标注 `w` / `h` / `d` 与孔半径 `r`；
        - **圆管**（`bool.cut` 圆柱 − 同轴圆柱打通孔）：同圆管等轴测图；
        - **求交**（`bool.intersect`：圆柱 ∩ 圆柱、长方体 ∩ 长方体、圆柱 ∩ 长方体 → 内切圆柱，结果取较小者）：同圆柱 / 长方体等轴测图；
        - 盲孔（工具圆柱比基体薄）、孔太大（不小于长方体短边的一半 / 圆柱半径）、混合类型（圆柱 + 长方体）的并 / 差、阶梯体 / 圆管 / 带孔平板 / 倒角体 / 圆角体的求交等内核会拒绝或不支持的组合不画；
      - 文字固定 12px（先按模型尺寸算世界坐标再整体缩放到像素）；内核不支持的算子（求值时跳过该节点）或其他配方显示「该配方暂无内嵌预览（目前只支持单草图 + feature.extrude 的圆柱 / 长方体，单草图 + feature.revolve 的球 / 圆环 / 圆管 / 圆柱，以及演示内核可解析的倒角（feature.chamfer）/ 圆角（feature.fillet）与布尔（bool.union 叠放 / bool.cut 通孔 / bool.intersect 求交）多特征配方）。」；
    - 其余内容资产（`preview: "none"`，如 `binary`、`asset`）显示「暂无内嵌预览（类型，N 字节）；可下载后查看。」；
  - 写操作区：「加锁 / 解锁」（原因可选）、「发起审阅」（from / to / 标题）、「合并到当前 HEAD」（theirs / 审阅 id / 合并说明）、「在左侧提交新版本」（把 id 与方式带到左侧提交面板）；
  - 输出区显示成功信息或服务端错误；合并冲突时额外显示 `conflicts` 的 JSON；
  - 审阅详情面板：状态、资产、范围、发起人、标题、结论、评论列表；`open` 时显示「评论内容」+「发表评论」、「结论说明」+「批准」/「驳回」；
- 每用户登录模式下读写请求都只带 `Authorization: Bearer <个人令牌>`；共享令牌模式下写请求带 `<写入令牌，没有则读取令牌>` 与 `X-ZCWT-Actor: <操作者>`（操作者为空则不带），读请求带 `<读取令牌，没有则写入令牌>`；
- 所有数据都来自 `/api/*`，页面里不嵌仓库数据；节点用 `textContent` 构造，不拼 HTML。
- 下载与图片 / 音频 / 视频 / PDF 预览都经 `fetch` 取回 `Blob` 再使用，大文件会整份进入浏览器内存（脚本直接访问 `/content` 或 `/content?inline=1` 则没有这个限制）；文本预览只取前 `max` 字节。
- 提交内容时文件以原始请求体上传（`POST /api/assets/<id>/content`），受 `--max-upload` 限制；提交配方为 JSON 文本。

## 4. 操作者与 RBAC

- 操作者来源：
  - 用户令牌：令牌绑定的用户（`X-ZCWT-Actor` 不同 → 403 `actor_mismatch`）；
  - 共享令牌 / 未鉴权：`X-ZCWT-Actor` 请求头 → `--actor` → 环境变量 `ZCWT_USER` → `local`。
- `members.json` 位于仓库根目录，角色 `owner > maintainer > contributor > viewer`，动作映射：
  `read`（viewer+）、`commit` / `lock` / `review.open` / `review.comment`（contributor+）、
  `unlock.any` / `review.decide`（maintainer+）、`admin`（owner）。
- 没有 `members.json` 时视为单用户仓库，全部放行。
- 每用户令牌只回答「你是谁」，权限仍由 `members.json` 的角色决定；不在 `members.json` 的用户按 `viewer` 只读。
- 共享令牌仍是共享口令（可借 `X-ZCWT-Actor` 声明操作者）；要按人追责与限权，请用 `zcwt user add` 给每人发个人令牌，共享令牌只留给只读脚本或临时用途。

## 5. 协调服务与降级

- 未配置协调服务：`/api/locks`、`/api/reviews` 读本地 `.zcwt/locks.json`、`.zcwt/reviews.json`（`source: local`）；写操作同样写本地。
- 配置协调服务：读写服务端 `/v1/locks`、`/v1/reviews`（`source: remote`），多台机器看到同一份；协调服务 token 取 `ZCWT_CAS_TOKEN`。
- **个人令牌转发**：协调服务启用每用户令牌（`GET /v1/auth` 的 `user_tokens: true`，即 `zcwt cas serve --users`）时，
  仓库服务对每个请求都用**调用者自己的个人令牌**访问协调服务（列表、单条查询与写操作都一样）：协调服务独立校验令牌并把操作者绑定为令牌主人，
  不再依赖 `X-ZCWT-Actor`。协调服务不支持每用户令牌时沿用共享协调令牌 + `X-ZCWT-Actor`（旧行为）。
  仓库服务首次探测 `/v1/auth` 后缓存结果，协调服务更换鉴权模式后重启仓库服务即可。
  协调服务的用户表需要包含同样的令牌（把同一份 `users.json` 交给 `zcwt cas serve --users`，或复制一份）；
  个人令牌在协调服务上没有登记 → 协调服务 401 → 写操作与单条查询 502 `coord_error`（消息带 401 与提示），列表接口 200 空列表 + `error`。
- 协调服务不可达：列表接口**仍返回 200**，`locks` / `reviews` 为空列表并附 `error`（如「无法连接协调服务 …」），
  **不回退**到本地文件，避免把两份状态混在一起；网页会把 `error` 显示在对应面板。
- 协调服务不可达时，写操作与单条查询（`GET /api/locks/<asset>`、`GET /api/reviews/<id>`）返回 502 `coord_error`。
  仓库服务是多用户共享进程，**不启用离线队列**（`Repo(..., offline=False)`）：写操作不会写入服务器上的队列文件；
  离线排队是 CLI / 库层（`Repo(coord=...)` 默认启用）的能力，见 `platform.md` 第 6.4 节。
- 离线队列视图（`GET /api/queue`）与协调服务是否可达无关：只读仓库所在机器上的 `.zcwt/coord-queue.json`（`source: local`），
  展示本机 CLI 写入的待重放 / 失败条目；文件损坏时 200 + `error`。
- 网页端重放（`POST /api/queue/flush`）：用当前操作者的身份（每用户令牌 → 个人令牌；共享令牌 / 未鉴权 → `X-ZCWT-Actor`）访问协调服务，
  只重放 `entry.actor == 当前操作者` 且按 `members.json` 有对应权限的 `pending` 条目；他人的 / 无权限的条目留在队列里（`deferred`），
  不能替别人重放（协调服务按令牌绑定操作者）。协调服务不可达时队列不变（`stopped: true` + `reason`）；清空仍只在仓库所在机器上用 CLI（`zcwt coord queue clear`）。

## 6. 限制

- 写请求串行执行（一把进程内锁）；多进程 / 多实例同时写同一仓库不在支持范围。
- 单进程 `ThreadingHTTPServer`，无 TLS、无限流。
- 每用户令牌是静态 Bearer 令牌：无密码登录、无会话 / 过期时间、无登录失败限流；令牌明文只保存在用户手里，服务端只存 SHA-256 摘要（令牌须高熵，缺省随机生成）。
  共享令牌仍是共享口令（不与操作者绑定）；对外提供服务请放在 TLS 反向代理之后，并按需只发个人令牌。
- `users.json` 与 `members.json` 是两套文件：前者只在本机 `.zcwt/`（不入库），后者入库决定角色；新环境需要重新 `zcwt user add`。
- 上传内容整份读入内存再交给 `commit_content`（上限由 `--max-upload` 控制，缺省 64 MiB）；下载与校验是流式的。
- 每次请求都会起 `git` 子进程读仓库；资产列表的搜索只在当前版本的全部资产 `id` 上做子串匹配（不分词、不搜类型与内容、没有索引），
  带 `kind` / `type` 过滤时会为全部候选各读一次指针与元数据。
- 语义 diff 与类型提取仍会把快照整份读入内存（与 CLI 一致）。
- 配方资产校验与提交会真实重放（FreeCAD 配方需要 `freecadcmd`）；网页不能选择内核，按配方线索自动选。
- 合并接口按当前 HEAD 合并 `theirs`，不创建分支，也不推送到远端；需要远端同步请继续用 CLI `push / pull`。
- 预览只覆盖：文本类内容的前 64 KiB（`max` 最多 1 MiB）、浏览器原生能解码的图片 / 音频 / 视频、PDF（交给浏览器内置阅读器，整份进浏览器内存，无转码、无缩略图、无 Range 拖动）、
  演示内核可解析的配方的 SVG 示意图（按 IR 参数直接绘制的示意图，不是真实的 B-rep 渲染；只认单草图 + 拉伸 / 旋转的两节点配方，以及倒角（`feature.chamfer`）/ 圆角（`feature.fillet`）与布尔（`bool.union` 叠放 / `bool.cut` 通孔 / `bool.intersect` 求交）多特征配方；不支持抽壳、阵列、三个以上输入的布尔、多草图等）；
  其他三维模型（`feature.revolve` 非整周 / 非 Z 轴、`sweep` / `loft`、其他多特征配方等）、Office 文档、数据集表格没有内嵌预览；文本预览仍会整份读取并校验快照（`read_prefix` 校验整份）。
- 内联返回的 SVG 带 `Content-Security-Policy: sandbox; default-src 'none'`，直接打开时脚本与外部资源被禁止；网页里用 `<img>` 加载，不执行其中脚本。
- 离线队列：`GET /api/queue` 只读，`POST /api/queue/flush` 只能重放**当前操作者自己的**、按 `members.json` 有权限的 `pending` 条目；不提供 API 入队，也不能清空（清空用本机 CLI `zcwt coord queue clear`）。
  队列文件按仓库路径共享、不区分本机用户；网页 flush 与 CLI flush 同时进行没有跨进程文件锁（重放本身幂等，预检 / 幂等键会跳过已生效的条目，但仍可能出现重复尝试与最后写入覆盖）。
  `lock.release` 条目按 `lock` 权限判定（只重放自己的条目，释放的是自己持有的锁）。

## 7. 测试与演示

- `tests/test_users.py`：`UserStore`（空存储、添加 / 解析、摘要与 0600 权限、拒绝重名 / 短令牌 / 重复令牌 / 非法用户名、轮换与移除、热重载、文件改坏时保留上次快照）与 `zcwt user list/add/rotate/remove` 子命令。
- `tests/test_stream.py`：流式校验（`put_stream` / `verify_blob` / `get_to_file` / `read_prefix`：整份与部分读取、取前 N 字节仍整份校验、清单或块缺失）。
- `tests/test_web.py`：网页与路由、仓库概况、类型注册表、列表与详情（含资产列表分页与搜索：`q` 子串不区分大小写、`kind` / `type` 过滤、`limit` / `offset` / `total` / `has_more` / `query`、旧版本分页、非法参数 400、`HEAD` 与 405）、日志、diff（配方 / 内容 / 基线缺失）、
  校验（内容篡改、内核与驱动失败）、内容下载（多块往返、HEAD、损坏、清单缺失）、
  预览（`_sniff_mime` 魔数识别与误判（含 `%PDF-`）、`/content?inline=1` 的 MIME / `inline` 处置 / CSP / 非媒体仍附件 / `inline=0`、`/preview` 文本全文与按字节截断 / 替换字符 / `max` 越界 / 大文本默认 64 KiB / `rev` 与缺失资产、
  `preview` 模式 `text / image / audio / video / pdf / none`、PDF 按魔数兜底与类型优先、长方体、旋转体（球 / 圆环 / 圆管）、多特征配方（阶梯轴 / 阶梯块 / 带孔平板）与倒角 / 求交 / 圆角配方（倒角圆柱 / 倒角长方体 / 内切圆柱 / 圆角圆柱 / 圆角长方体）提交与预览、配方 `size`、清单缺失 404 与块篡改 500、`Allow` 与 `HEAD` 与鉴权）、
  锁与审阅（本地、协调服务、不可达降级、写操作 502）、离线队列只读视图（空队列、待重放条目与摘要、flush 业务拒绝后的失败条目与 `last_error`、损坏文件 200 + `error`）、
  网页端重放（试运行不改队列、只重放当前操作者的条目、他人条目与无权限条目计入 `deferred` 并保留、协调服务不可达 200 + `stopped`、未配置协调服务 400、只读令牌 401、队列损坏 500 `queue_error`）、共享令牌与写令牌鉴权、每用户登录（`/api/auth`、`/api/me`、绑定操作者、
  `actor_mismatch`、RBAC 越权、提交作者、审阅人、与共享令牌并存、热重载、自动启用 / 显式路径 / 启动失败）、
  方法约束（405 + `Allow`）、写接口（加锁 / 解锁 / 单条查询、RBAC、审阅流程、提交内容 / 配方、合并各策略与冲突、操作者头、上传上限）、空仓库、CLI `serve`（含 `--users`）。
- `tests/test_replay.py`：圆柱、长方体（`sketch.rectangle` + `feature.extrude`，`box_ir`）与旋转体（`sphere_ir` / `torus_ir` / `tube_ir`：球、圆环、圆管、内缘贴轴的圆柱、轴左侧镜像）的重放、参数 `@name` 解析、缺省 `angle` / `axis` 与相交 / 跨轴 / 非 360° / 非 Z 轴 / 非法 `center` 报错；布尔多特征（`shaft_ir` / `stepped_box_ir` / `plate_ir`：阶梯轴、阶梯块、带孔平板、圆柱打孔得到圆管）与求交（`intersect_ir`：圆柱 ∩ 圆柱、长方体 ∩ 长方体、圆柱 ∩ 长方体 → 内切圆柱，与顺序无关，参数合并与重名报错）的体积 / 表面积 / 包围盒与解析公式一致、参数化，以及盲孔 / 孔太大 / 混合类型 / 输入数量不对 / 草图输入 / 不支持的求交组合 / `feature.shell` 等报错；倒角（`chamfered_cylinder_ir` / `chamfered_box_ir`：倒角圆柱、倒角长方体）与圆角（`filleted_cylinder_ir` / `filleted_box_ir`：圆角圆柱、圆角长方体）的体积 / 表面积 / 包围盒与解析公式一致、参数化，以及尺寸 / 半径过大、非正数、非数字、对草图或其他结果倒角 / 圆角、圆角体参与布尔等报错。
- `scripts/demo_web.py`：起一个临时仓库与仓库服务（每用户令牌 + 共享只读 / 写令牌 + `members.json`），依次调用读接口（含资产列表搜索与分页 `?q=…&limit=2&offset=0`、PNG 图片与 PDF 的 `/preview` 与 `/content?inline=1` 内联 MIME、长方体、旋转体（球 / 圆环 / 圆管）、多特征配方（阶梯轴 / 阶梯块 / 带孔平板）与倒角 / 求交 / 圆角配方（倒角圆柱 / 倒角长方体 / 内切圆柱 / 圆角圆柱 / 圆角长方体）的 `/preview`、文本预览与截断）与写接口
  （`/api/me` 各角色、共享只读令牌不能写、个人令牌加锁、冒充他人 403、viewer 越权 403、提交内容 / 配方、发起审阅 → 自批被拒 → 评论 → 批准、三路合并、解锁）并打印结果，
  最后向本机队列写入两条待重放条目并读 `/api/queue` 展示离线队列视图；再另起一个配置协调服务的仓库服务，alice 用个人令牌 `POST /api/queue/flush`（试运行 + 重放）重放自己的条目，bob 的条目保持待重放。
