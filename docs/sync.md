# 远程同步（M6）

把 Git 提交与 CAS 快照块在仓库之间搬运。**Git 远端保留协调层权威**（提交、分支、权限、审阅），
CAS 远端只负责内容层：快照按内容定义分块，块以 sha256 寻址，因此可以只传对方缺的块。

- 实现：`src/zcwt/core/sync.py`（`push` / `pull` / `fetch` / `gc`、`CasRemote`、`TransferStats`、`GcStats`），
  `src/zcwt/core/cas.py` 增块 / 清单级读写接口与流式接口（`put_stream` / `put_file` / `verify_blob` / `get_to_file`），
  `src/zcwt/core/cas_http.py` 为 HTTP 端点与客户端（见第 6 节），`src/zcwt/core/coord.py` 为同端口的协调层（锁与审阅，见第 6.3 节）。
- 入口：`zcwt push | pull | fetch [--cas DIR|URL] [--git-remote origin] [--branch B] [--no-git]`，`zcwt gc [--dry-run]`，
  `zcwt export --asset ID OUT [REV]`，
  `zcwt cas serve --root DIR [--host H] [--port P] [--token T] [--coord-root DIR] [--members FILE]`。
- CAS 远端默认取 `--cas`，否则取环境变量 `ZCWT_CAS_REMOTE`；`http://` / `https://` 地址走 HTTP 端点，其余当本地目录。

## 1. 为什么不用 Git 传快照

Git 里存的是 `recipe.json` / `meta.json` / `snapshot.zcwt`（几十字节的指针）；快照本体在 `.zcwt/cas/`
（被 `.gitignore` 忽略）。大文件进 Git 会让仓库膨胀；CAS 分块 + 块级去重 + 缺块协商更适合内容分发。

## 2. 数据模型

- 每个资产提交的 `snapshot.zcwt` 记录 blob oid = `sha256(整份内容)`；
- blob 清单 `blobs/<o[:2]>/<oid>.json`：`{"oid", "size", "chunks": [块哈希, ...]}`；
- 块文件 `chunks/<h[:2]>/<h>`，`h = sha256(块内容)`；块读写都会校验哈希。
- 流式接口（大文件不整份进内存，内存只占「一块 + 读缓冲」）：
  - `chunk_stream(stream)` 增量分块，切出的块与 `chunk_bytes(整份内容)` 完全一致；
  - `CasStore.put_stream(stream)` / `put_file(path)` 边读边分块、边算整体 sha256 写入 CAS；
  - `CasStore.verify_blob(oid)` 逐块校验并边读边算整体 sha256（替代把整份内容拼进内存的校验）；
  - `CasStore.get_to_file(oid, path)` 逐块还原到临时文件，校验通过后原子替换目标文件。

## 3. push

`push(repo, cas_remote, git_remote="origin", branch=None, git=True)`：

1. 取分支（默认当前分支），列出该分支下所有 `assets/*/snapshot.zcwt` 引用的 oid（去重）；
2. 对每个 oid：读本地清单 → 问远端缺哪些块 → 只上传缺的块 → 远端没有清单时补写清单；
3. 全部块就位后执行 `git push <remote> <branch>`。**先块后 refs**：别人看到引用时块一定已经在远端。

统计 `TransferStats(blobs, blobs_sent, blobs_skipped, chunks, chunks_sent, chunks_skipped, bytes_sent, oids)`。
`--no-git` 只做第 2 步（适合 Git 走别的通道）。

## 4. pull / fetch

- `pull()`：先 `git pull --ff-only <remote> <branch>`，再对 `old..new` 的每个提交和 `HEAD` 引用的 oid 补齐本地缺的块；
- `fetch()`：先 `git fetch <remote> <branch>`，再只对 `FETCH_HEAD` 补齐，**不动工作区**；
- 补齐逻辑 `pull_cas(repo, remote, revs)`：
  - 本地已有该 blob 清单 → 跳过（`blobs_skipped`）；
  - 远端没有清单 → `SyncError`「远端缺少 blob …」，提示先在拥有内容的仓库 push；
  - 下载本地缺的块（本地已有的块不传，跨 blob 共享），逐块校验 sha256，写清单，再用 `verify_blob` 流式整体校验一次
    （逐块读、边读边算 sha256，不把整份内容拼进内存）；整体校验失败会删掉清单，不留半成品。

## 5. gc

- 保留集：`git rev-list --all` 每个提交引用的 oid；保留块 = 保留 blob 清单里的块；
- 删除其余 blob 清单与块，返回 `GcStats(keep_oids, blobs_removed, chunks_removed, bytes_freed, chunks_kept)`；
- `--dry-run` 只统计不删除；
- 所有 ref（分支、tag、远程跟踪分支）都会保护其历史，未 push 的本地提交不会被误删。

## 6. 远端形态

- **本地目录**（网络盘 / 挂载点 / 同步盘）：布局与本地 CAS 相同，由 `CasRemote` 封装。
- **HTTP 端点**（M6.6，`src/zcwt/core/cas_http.py`）：`zcwt cas serve --root <目录>` 把本地目录暴露为
  HTTP CAS 远端，客户端由 `HttpCasRemote` 封装；`--cas http://host:port` 或 `ZCWT_CAS_REMOTE=http://...`
  即走 HTTP，`push` / `pull` / `fetch` 逻辑与本地目录完全一致（`_as_remote` 按 `http(s)://` 前缀分流）。
- 以后的对等网络实现同一组方法（`has_chunk` / `get_chunk` / `put_chunk` / `manifest` / `write_manifest`）
  即可，上层 `push` / `pull` 逻辑不变；块哈希即校验单元，也便于将来用 tracker / DHT 做对等块交换。

### 6.1 HTTP 接口

服务端基于标准库 `ThreadingHTTPServer`，无第三方依赖。接口（JSON 与原始字节）：

| 方法与路径 | 作用 | 成功 | 说明 |
| --- | --- | --- | --- |
| `GET /v1/health` | 探活 | 200 `{"ok": true, "service": "zcwt-cas", "version": "0.1"}` | 不需要 token |
| `HEAD /v1/blobs/<oid>` | 清单是否存在 | 200 / 404 | `has_blob` |
| `GET /v1/blobs/<oid>` | 读取清单 | 200 `{"oid", "size", "chunks"}` / 404 | `manifest` |
| `PUT /v1/blobs/<oid>` | 写入清单 | 201 | 请求体 `{"size": int, "chunks": [h, ...]}`；校验自洽，失败 422 |
| `HEAD /v1/chunks/<h>` | 块是否存在 | 200 / 404 | `has_chunk` |
| `GET /v1/chunks/<h>` | 读取块 | 200 原始字节 / 404 | `get_chunk`（客户端再校验 sha256） |
| `PUT /v1/chunks/<h>` | 写入块 | 201 新建 / 200 已存在 | 请求体为块原始字节，sha256 必须等于 `h`，否则 400 |

错误响应统一为 `{"error": 代码, "message": 说明}`：

| 状态 | `error` | 场景 |
| --- | --- | --- |
| 400 | `invalid_hash` / `invalid_manifest` / `invalid_json` / `chunk_mismatch` / `invalid_length` / `incomplete_body` | 哈希不是 64 位小写十六进制（`..` 等路径一律拒）、清单字段不合法、块内容与路径不符 |
| 401 | `unauthorized` | 服务端开了 token 而请求未带或带错 `Authorization: Bearer <token>` |
| 404 | `blob_not_found` / `chunk_not_found` / `not_found` | 内容不存在或路径未知 |
| 405 | `method_not_allowed` | 方法不支持（响应头 `Allow` 列出允许的方法） |
| 411 / 413 | `length_required` / `too_large` | 缺少 `Content-Length`，或请求体超过上限（块默认 1 MiB、清单默认 16 MiB） |
| 422 | `manifest_invalid` | 清单与已存内容不自洽：块缺失、块损坏、大小不一致或拼接后 sha256 不等于 oid |
| 500 | `corrupt_chunk` | 服务端本地块文件损坏 |

服务端完整性约定：**先块后清单**（与 `push` 顺序一致），`PUT` 块时校验 sha256，`PUT` 清单时由
`CasStore.check_manifest()` 校验块齐全且拼接后长度与 sha256 与 oid 一致才落盘；块与清单都先写临时文件再原子替换，
并发读不会看到半截内容；同块重复写入幂等（返回 `created: false`）。

鉴权：`zcwt cas serve --token <值>`（或环境变量 `ZCWT_CAS_TOKEN`）开启共享 Bearer token，客户端读同一个环境变量；
`zcwt cas serve --users <users.json>`（或环境变量 `ZCWT_COORD_USERS`；缺省 `<coord-root>/users.json` 存在时自动启用）
开启**每用户令牌**：个人令牌（`zcwt user add` 生成）绑定操作者，可用于全部端点（CAS 与协调端点），
`X-ZCWT-Actor` 与令牌主人不同返回 403 `actor_mismatch`。两种凭证可并存，都没配时任何能连上端口的人都能读写（只适合本机 / 内网）。
`GET /v1/auth` 免鉴权返回鉴权模式（`auth_required` / `token_required` / `user_tokens`），`GET /v1/me` 返回当前身份。

### 6.2 用法

```sh
# 服务端（本机或内网）
zcwt cas serve --root /srv/zcwt-cas --host 0.0.0.0 --port 8787 --token s3cret
# 客户端
zcwt push --cas http://127.0.0.1:8787
ZCWT_CAS_REMOTE=http://127.0.0.1:8787 ZCWT_CAS_TOKEN=s3cret zcwt pull
```

### 6.3 协调端点（锁与审阅）

同一个 `zcwt cas serve` 进程还提供协调层端点（`/v1/locks`、`/v1/reviews`），让锁与审阅跨机共享：
客户端 `--coord http://…` 或 `ZCWT_COORD_REMOTE` 后，`lock` / `review` 命令、`commit` 前的锁检查与
`merge --review` 的审阅门禁都读写服务端的共享状态；未指定时仍是本地 `.zcwt/*.json`。
状态落在 `<coord_root>/locks.json`、`<coord_root>/reviews.json`（默认 `<root>/coord`），可选 `--members`
指向仓库的 `members.json` 让服务端按成员角色把关，可选 `--users` 指向仓库的 `.zcwt/users.json` 让服务端按个人令牌
识别操作者（令牌绑定操作者，`X-ZCWT-Actor` 不同 → 403 `actor_mismatch`）。接口、错误码与限制见 `platform.md` 第 6 节。

```sh
zcwt cas serve --root /srv/zcwt-cas --port 8787 --token s3cret --members /srv/zcwt-repo/members.json
ZCWT_COORD_REMOTE=http://127.0.0.1:8787 ZCWT_CAS_TOKEN=s3cret zcwt lock acquire doc --reason "编辑中"

# 每用户令牌：ZCWT_CAS_TOKEN 放个人令牌，ZCWT_USER 与令牌主人一致
zcwt cas serve --root /srv/zcwt-cas --port 8787 \
  --members /srv/zcwt-repo/members.json --users /srv/zcwt-repo/.zcwt/users.json
ZCWT_COORD_REMOTE=http://127.0.0.1:8787 ZCWT_USER=alice ZCWT_CAS_TOKEN=<alice 的个人令牌> \
  zcwt lock acquire doc --reason "编辑中"
```

## 7. 限制（v0.1）

- 远端有两种形态：本地目录与 HTTP 端点。本地目录没有并发控制与配额；HTTP 端点没有 TLS（需要时放在
  nginx / Caddy 等反向代理后面）、没有配额 / 限流 / 多用户鉴权（单个共享 token），也没有远程删除与 gc 接口
  （服务端目录请直接在其文件系统上维护）。
- HTTP 服务端是单进程多线程的 stdlib 服务器，适合小团队 / 内网；大规模部署应换更前面的网关或对象存储。
- 每个块整块读入内存（块上限 16 KiB）；清单请求体上限 16 MiB（约对应 1 GB 内容）。
- 校验、导出与写入是流式的（逐块处理，内存只占一块）；但语义 diff / 类型提取（`read_snapshot`、`diff`、`merge`）
  仍需把整份内容读入内存，大二进制文件（`binary` / 音视频）的语义操作暂未流式化。
- `pull` 使用 `--ff-only`：分叉时直接报错，需先手工 rebase / merge。
- 锁与审阅默认是本地文件（`.zcwt/locks.json`、`.zcwt/reviews.json`），不随 push / pull 同步；
  指定协调服务（`--coord` / `ZCWT_COORD_REMOTE`，服务端即 `zcwt cas serve`）后跨机共享，见第 6.3 节与
  `platform.md` 第 6 节。协调服务是单点：连不上时读操作直接失败；锁 / 审阅写操作可进本地离线队列
  （`.zcwt/coord-queue.json`；相同 pending 操作不重复入队），恢复后用 `zcwt coord flush` 手动重放——重放是幂等的：
  效果已生效的条目跳过，审阅 / 评论按条目幂等键由服务端去重，见 `platform.md` 第 6.4 节。
- `gc` 只清理本地 CAS，不处理进行中的写入（单机本地使用）。
