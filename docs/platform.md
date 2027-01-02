# 平台能力（M4 初版）

协作相关的四块能力：权限、锁、审阅、迁移导入。默认是「本地优先」：
状态存在本地仓库的 `.zcwt/` 或仓库根的普通文件里，没有服务端依赖。
锁与审阅可以接入**协调服务**跨机共享（第 6 节）：指定 `--coord` / `ZCWT_COORD_REMOTE` 后，
客户端读写服务端的同一份锁表与审阅表；未指定时仍是本地文件。

## 1. 权限（RBAC）

- 实现：`src/zcwt/core/permissions.py`（`Policy`、`PermissionDenied`）。
- 策略文件：仓库根 `members.json`（**入库**，随历史演进）：

  ```json
  {
    "version": 1,
    "members": {
      "alice": "owner",
      "bob": "contributor"
    }
  }
  ```

- 角色与动作：

  | 角色 | 动作 |
  | --- | --- |
  | `viewer` | `read` |
  | `contributor` | + `commit`、`lock`、`review.open`、`review.comment` |
  | `maintainer` | + `unlock.any`、`review.decide` |
  | `owner` | + `admin` |

- 当前用户：`Repo(actor=...)` 或环境变量 `ZCWT_USER`，默认 `local`。
- 提交身份：作者名即 `actor`，邮箱由 `actor` 派生——非 `[A-Za-z0-9._-]` 字符折叠为 `-`
  （如 `alice/bob@example.com` → `alice-bob-example.com@zcwt.local`）。提交时用
  `git -c user.name=... -c user.email=...` 覆盖，不依赖全局 git 配置。
- 提交范围：所有提交走 `Repo.commit_paths`，只提交 `assets/` 下的改动
  （`git add -A -- assets` 后 `git commit -- assets`）；工作区里其他已暂存改动留在暂存区，
  不随本次提交，也不会被吞掉。
- **单用户本地模式**：没有 `members.json` 时所有动作放行；第一次 `member add`
  时调用者自动成为 `owner`，策略随即生效。
- 已登记的未授权用户按 `viewer` 处理；未登记用户同样按 `viewer` 处理。
- 约束：不能移除最后一位 `owner`；`member add` 只允许 `owner`。
- 接入点：`commit_asset` / `commit_content` / `commit_contents` 要求 `commit`；
  `lock_asset` / `unlock_asset` 要求 `lock`（解他人锁要求 `unlock.any`）；
  审阅各动作分别要求对应权限。

## 2. 独占锁

- 实现：`src/zcwt/core/locks.py`（`LockManager`、`Lock`、`LockError`）。
- 存储：默认本地 `.zcwt/locks.json`（**不入库**）——锁是协调状态，不是历史；
  指定协调服务后锁表在服务端 `<coord_root>/locks.json`，多台机器共享（第 6 节）。
- 规则：
  - 同一资产同一时间只有一个持有人；他人持锁时 `acquire` 抛 `LockError`；
  - 持有人重复加锁会刷新原因与时间；
  - 他人持锁期间，非持有人的提交被拒绝（`RepoError`，提示持有人与原因）；
  - 释放：持有人本人，或具备 `unlock.any` 的 `maintainer` / `owner`。
- 与类型系统的关系：`merge: lock` 的类型（如 `binary`）在语义上最需要独占锁，
  但锁本身不区分类型，任何资产都可锁定。

## 3. 审阅

- 实现：`src/zcwt/core/reviews.py`（`ReviewManager`、`Review`、`ReviewError`）。
- 存储：默认本地 `.zcwt/reviews.json`（**不入库**）；指定协调服务后审阅表在服务端，多台机器共享（第 6 节）。
- 生命周期：`open` → （`comment`…）→ `decide(approved | rejected)`，结束后不可再评论或改判。
- 字段：`id`（`r-0001` 递增）、`asset`、`from`、`to`、`title`、`author`、
  `status`、`created`、`comments`、`decided_by`、`decision_note`、`decided_at`。
- 约束：
  - `open` 要求 `review.open`，`comment` 要求 `review.comment`，`decide` 要求 `review.decide`；
  - **审阅人不得是发起人**（单用户本地模式除外，便于自审）；
  - 结论只接受 `approved` / `rejected`。
- 审阅不改变仓库状态：它是对 `from..to` 两个版本之间变更的评议记录，
  实际合并仍通过 `commit` / `merge` 完成（v0.1 无自动合并门禁）。

## 4. 迁移导入

- 实现：`src/zcwt/core/migrate.py`（`import_tree`、`guess_type`、`asset_id_for`、`ImportItem`）。
- 源：任意目录或已有 Git 仓库（`.git` / `.zcwt` / `node_modules` / `__pycache__` /
  `.venv` / `venv` 被跳过）。
- 类型映射（内置，可用 `--map EXT=TYPE` 覆盖单个扩展名）：

  | 扩展名 | 类型 |
  | --- | --- |
  | `.md .txt .rst .tex .json .yaml .yml .toml .xml .html .htm` | `text` |
  | `.csv .tsv .jsonl` | `dataset` |
  | `.png .jpg .jpeg .gif .webp .svg .bmp` | `image` |
  | `.mp4 .mov .mkv .webm` | `video` |
  | `.mp3 .wav .flac .ogg .m4a` | `audio` |
  | 其他 | `binary`（可用 `--default-type` 改） |

- asset id 由相对路径派生：路径分隔符换为 `__`，不安全字符折叠为 `_`，
  首字符非字母数字时加 `a_` 前缀；与已有资产或同批资产冲突时追加 `-2`、`-3`……
- 同一批文件写入 CAS 与工作区后**合并为一个提交**，提交信息即导入说明。
- 权限：要求 `commit`；被他人锁定的资产同样会被拒绝。
- 限制（v0.1）：原仓库的提交历史不保留；空目录或不存在目录抛 `MigrationError`。

## 5. 命令行

```sh
zcwt member list
zcwt member add bob --role contributor
zcwt member remove bob

zcwt lock list
zcwt lock acquire doc --reason "编辑第二章"
zcwt lock release doc

zcwt review open --asset doc --from HEAD~1 --to HEAD --title "初审"
zcwt review comment r-0001 "引用需要核对"
zcwt review decide r-0001 --verdict approved --note "LGTM"
zcwt review list [--status open|approved|rejected]
zcwt review show r-0001

zcwt import <目录> -m "从旧仓库导入" [--map .xyz=text ...] [--default-type binary]
```

当前用户通过 `ZCWT_USER=<name>` 指定（默认 `local`）。全局选项 `--coord <http://…>`（或环境变量
`ZCWT_COORD_REMOTE`）让锁与审阅走协调服务，见第 6 节：

```sh
zcwt --coord http://127.0.0.1:8787 lock acquire doc --reason "编辑中"
ZCWT_COORD_REMOTE=http://127.0.0.1:8787 zcwt review list
```

## 6. 跨机共享：协调服务

锁与审阅是协调状态而不是历史，默认只存在本机 `.zcwt/`。要让多台机器看到同一份锁表与审阅表，
把 `zcwt cas serve` 当作协调点（与 HTTP CAS 端点同一个进程、同一个端口、同一个 token）：

- 实现：`src/zcwt/core/coord.py`（`CoordRemote`、`RemoteLockManager`、`RemoteReviewManager`、`CoordStore`），
  路由挂在 `src/zcwt/core/cas_http.py`。
- 服务端存储：`<coord_root>/locks.json`、`<coord_root>/reviews.json`（默认 `<root>/coord`，可用 `--coord-root` 改）；
  以及幂等键表 `<coord_root>/idempotency.json`（`idem` 请求去重，见 6.4）；
  可选 `<coord_root>/members.json` 或 `--members <仓库的 members.json>` 作为服务端权限表；
  可选 `<coord_root>/users.json` 或 `--users <仓库的 .zcwt/users.json>` 作为每用户令牌表（存在时自动启用，见 6.2）。
- 客户端开启：全局选项 `--coord http://host:port` 或环境变量 `ZCWT_COORD_REMOTE`；
  库调用为 `Repo(root, actor=..., coord=url)`。开启后：
  - `Repo.lock_asset / unlock_asset / locks` 读写服务端锁表，`commit` 前的锁检查也走服务端；
  - `Repo.reviews()` 返回远端审阅管理器，`merge --review` 的审阅门禁同样读服务端；
  - 仓库本地不再生成 `.zcwt/locks.json`、`.zcwt/reviews.json`。
- 鉴权：共享令牌与 CAS 端点共用 `ZCWT_CAS_TOKEN`（服务端 `--token`）；每用户令牌见 6.2 与 6.3。

### 6.1 HTTP 接口

写操作（PUT / DELETE / POST）必须确定操作者：带**个人令牌**时操作者就是令牌主人（忽略 / 校验 `X-ZCWT-Actor`），
共享令牌或未鉴权时取请求头 `X-ZCWT-Actor: <actor>`（缺失 → 400 `actor_required`）；读操作不需要操作者。

| 方法与路径 | 作用 | 成功 |
| --- | --- | --- |
| `GET /v1/auth` | 鉴权模式（免鉴权） | 200 `{"service", "version", "auth_required", "token_required", "user_tokens"}` |
| `GET /v1/me` | 当前身份 | 200 `{"actor", "kind", "role", "single_user", "permissions"}` |
| `GET /v1/locks` | 列出全部锁 | 200 `{"locks": [{"asset", "owner", "reason", "created"}, ...]}` |
| `GET /v1/locks/<asset>` | 读取某个资产的锁 | 200 锁 JSON / 404 未锁定 |
| `PUT /v1/locks/<asset>` | 加锁，请求体 `{"reason": "..."}`（可省略） | 201 新建 / 200 同一持有人刷新 |
| `DELETE /v1/locks/<asset>` | 解锁 | 200 被释放的锁 |
| `GET /v1/reviews[?status=open\|approved\|rejected]` | 列出审阅 | 200 `{"reviews": [...]}` |
| `POST /v1/reviews` | 发起审阅 `{"asset", "from", "to", "title", "idem"?}` | 201 审阅 JSON；同一 `idem` 再次到达 → 200 已有审阅（带 `"replayed": true`） |
| `GET /v1/reviews/<id>` | 读取审阅 | 200 审阅 JSON |
| `POST /v1/reviews/<id>/comments` | 添加评论 `{"body", "idem"?}` | 200 更新后的审阅；同一 `idem` 再次到达 → 200 已有审阅（带 `"replayed": true`，不重复追加评论） |
| `POST /v1/reviews/<id>/decisions` | 给出结论 `{"verdict", "note"}` | 200 更新后的审阅 |

错误响应统一为 `{"error": 代码, "message": 说明}`：

| 状态 | `error` | 场景 |
| --- | --- | --- |
| 400 | `actor_required` / `invalid_actor` / `invalid_asset` / `invalid_json` / `invalid_request` / `review_invalid` | 缺 `X-ZCWT-Actor`、操作者名称不合法、资产 id 不合法（`..`、含 `/` 等一律拒）、请求体不是 JSON 对象、字段类型不对、`idem` 不是 1..128 位字母数字或 `._-`、审阅字段缺失 / 评论为空 / 结论非法 |
| 401 | `unauthorized` | 服务端开了鉴权而请求未带或带错令牌（响应头 `WWW-Authenticate: Bearer`） |
| 403 | `forbidden` | 权限不足：无 `lock` 权限、非持有人且无 `unlock.any`、无 `review.*` 权限、审阅人即发起人 |
| 403 | `actor_mismatch` | `X-ZCWT-Actor` 与个人令牌绑定的操作者不一致（`令牌绑定用户 'alice'，不能以 'bob' 的身份操作`） |
| 404 | `lock_not_found` / `review_not_found` / `not_found` | 锁 / 审阅不存在或路径未知 |
| 405 | `method_not_allowed` | 方法不支持（响应头 `Allow` 列出允许的方法） |
| 409 | `lock_held` / `review_conflict` | 锁被他人持有；审阅已结束不能再评论 / 改判 |
| 411 / 413 | `length_required` / `too_large` | 缺少 `Content-Length`，或请求体超过上限（默认 1 MiB） |

### 6.2 语义与并发

- 服务端用一把互斥锁串行化全部锁 / 审阅操作，读改写不会互相覆盖（同一时刻只有一个人能抢到锁、
  并发发起审阅不会重号）；锁表与审阅表都是先写临时文件再原子替换。
- 权限两处把关：客户端先用仓库 `members.json`（`Policy`）判定，服务端再按 `--members` 或协调目录下的
  `members.json` 判定。服务端没有成员表时按单用户模式放行（与本地模式一致）；此时「审阅人不得是发起人」
  只在客户端校验，多人协作建议给服务端 `--members`。
- **每用户令牌**：服务端 `--users <users.json>`（或环境变量 `ZCWT_COORD_USERS`；缺省 `<coord_root>/users.json`
  存在时自动启用）开启后，个人令牌（`zcwt user add` 生成，与仓库服务同一套 `UserStore`）可直接访问全部端点
  （CAS 块 / 清单与协调端点）。令牌绑定操作者：写操作的操作者就是令牌主人，`X-ZCWT-Actor` 与之不同 → 403 `actor_mismatch`；
  不带或一致则放行。权限仍按服务端 `--members`（`/v1/me` 返回 `kind: "user"`、`role`、`permissions`）。
  共享令牌 `--token` 可并存（`kind: "shared"`，沿用 `X-ZCWT-Actor`）；两者都没配时不鉴权（`kind: "open"`）。
  `GET /v1/auth` 免鉴权返回鉴权模式，仓库服务据此决定是否把调用者的个人令牌转发给协调服务（见 `web.md` 第 5 节）。
- 审阅生命周期与本地一致：`open` → （`comment`…）→ `decide(approved | rejected)`，结束后不可再评论或改判。
- 客户端错误映射：401 / 连接失败 → `CoordError`；403（含 `actor_mismatch`）→ `PermissionDenied`；404 / 409 / 400 → `LockError` / `ReviewError`。

### 6.3 用法

```sh
# 服务端：CAS 与协调层同一端口（协调目录默认 <root>/coord）
zcwt cas serve --root /srv/zcwt-cas --port 8787 --token s3cret \
  --members /srv/zcwt-repo/members.json
# 客户端（任选其一）
ZCWT_COORD_REMOTE=http://127.0.0.1:8787 ZCWT_CAS_TOKEN=s3cret zcwt lock acquire doc --reason "编辑中"
zcwt --coord http://127.0.0.1:8787 review open --asset doc --title "初审"

# 每用户令牌：把仓库的 users.json 交给协调服务（同一份文件，或复制一份）
zcwt cas serve --root /srv/zcwt-cas --port 8787 \
  --members /srv/zcwt-repo/members.json --users /srv/zcwt-repo/.zcwt/users.json
# 客户端把个人令牌放进 ZCWT_CAS_TOKEN，ZCWT_USER 须与令牌主人一致（否则 403 actor_mismatch）
ZCWT_COORD_REMOTE=http://127.0.0.1:8787 ZCWT_USER=alice ZCWT_CAS_TOKEN=<alice 的个人令牌> \
  zcwt lock acquire doc --reason "编辑中"
```

### 6.4 离线队列

协调服务暂时连不上时，锁与审阅的**写操作**不再直接失败，而是按入队顺序记在本地
`.zcwt/coord-queue.json`（**不入库**），服务恢复后重放。**离线不会假装成功**：入队的操作当时并没有执行，
队列文件是唯一记录；读操作（`lock list`、`review list / show`、提交前的锁检查、`merge --review` 的审阅门禁）
离线时仍直接报错。

- 实现：`src/zcwt/core/coord.py`（`CoordUnreachable`、`OfflineQueued`、`OfflineQueue`、`QueueEntry`、`FlushResult`）。
  连接失败 / 超时抛 `CoordUnreachable`（`CoordError` 子类）；HTTP 业务错误（401 / 403 / 404 / 409）不算不可达。
- 入队范围（只在 `CoordUnreachable` 时触发）：
  `lock acquire`（`lock.acquire`）、`lock release`（`lock.release`）、`review open`（`review.open`）、
  `review comment`（`review.comment`）、`review decide`（`review.decide`）。
  本地校验（RBAC、结论合法、评论非空）仍在入队之前；离线读不到锁表 / 审阅时跳过两道本地预检
  （解锁的持有人 / `unlock.any` 判定、结论的「审阅人不得是发起人」），由服务端在重放时校验。
- 条目：`id`（`q-0001` 递增）、`action`、`actor`（入队时的操作者）、`params`、`created`、`key`（随机幂等键，24 位 hex）、
  `status`（`pending` / `failed`）、`attempts`、`last_error`、`failed_at`。同一仓库的队列不分用户，按入队顺序重放。
  旧版本写下的条目没有 `key` 时按空串处理（重放时不带 `idem`）。
- 入队去重：队列里已有**相同且仍 `pending`** 的条目（`action` + `actor` + `params` 完全相同，`params` 按排序后的 JSON 比较）
  时不再追加，返回已有条目，消息为「协调服务不可达，该操作已在离线队列 q-0001 中（相同操作不重复入队）…」；
  `failed` 条目不算重复（失败后允许重新发起，新条目用新的幂等键）。
- 重放（`zcwt coord flush`，需要 `--coord` / `ZCWT_COORD_REMOTE`）：按入队顺序逐条发给协调服务，**可安全地重复执行**——
  - **已生效（`skipped`）**：重放前先查服务端状态，效果已经在了就跳过并移除，不重复执行：
    `lock.acquire` 锁已由该操作者持有、`lock.release` 锁已不存在、`review.decide` 审阅已由该操作者给出同一结论；
  - **幂等键（`review.open` / `review.comment`）**：这两类没有可靠的状态判据，改用条目自带的 `key` 作为请求体 `idem`
    发给服务端；`CoordStore` 把 `idem → 审阅 id` 记在 `<coord_root>/idempotency.json`，同一个键再次到达时不重复发起审阅 /
    不重复追加评论，直接返回已有审阅（响应带 `"replayed": true`，发起审阅的重复请求返回 200 而不是 201），
    `flush` 的明细注明「幂等重放，未重复发起 / 未重复评论」。因此「上次重放已成功但响应丢失」后再次 `flush` 不会产生重复审阅或评论；
  - 成功 → 移除条目；
  - 业务拒绝（403 / 409 / 400，如「已被 alice 锁定」「审阅已结束」）→ 标记 `failed` 并**继续**后面的条目
    （效果未生效、只是服务端会拒绝的条目照常重放并标 `failed`，跳过只针对「已生效」）；
  - 协调服务仍不可达，或鉴权失败（401）、服务端 / 协议错误 → **停止**，该条与其余保持 `pending`，修好后可再 `flush`。
- `FlushResult` 字段：`items`（每条 `FlushItem` 的 `outcome` 为 `ok` / `skipped` / `failed` / `pending`）、`ok`、`skipped`、
  `failed`、`pending`、`stopped`、`reason`、`deferred`（M8.15：限定范围时未处理、仍保持 `pending` 的条数）；CLI 输出「重放结果：成功 N（已生效跳过 M），失败 …，仍待处理 …」。
- 限定范围重放（M8.15）：`OfflineQueue.flush(remote, actor=..., allowed=...)` 只处理 `entry.actor == actor`、动作在 `allowed` 白名单里的 `pending` 条目，
  其余保持 `pending` 并计入 `deferred`（`dry_run` 同样按范围列出将重放的条目）；不传时行为不变（全部重放）。
  仓库服务的 `POST /api/queue/flush`（见 `web.md` 第 2.4、5 节）用它实现网页端「重放我的条目」：只重放当前操作者自己的、按 `members.json` 有权限的条目。
- `Repo(coord=...)` 默认启用离线队列（`offline=True`）；仓库服务等共享进程传 `offline=False`，离线时写操作直接 502，
  不写入服务器上的队列文件。
- 已知限制：`review open` 入队后拿不到服务端分配的审阅 id，所以 `review comment / decide` 只能引用**已经存在**的审阅
  （离线时无法对「刚离线发起的审阅」评论 / 结论，`flush` 后再操作）；幂等键只认键、不校验请求内容是否一致，
  键表最多保留 4096 条（超出丢弃最早的），且只在同一个协调目录内有效；重放前查状态与重放本身不是原子操作
  （两台机器同时对同一资产 `flush` 时仍以服务端业务校验为准）；队列只防进程内并发，多进程同时 `flush` 没有文件锁；
  `failed` 条目保留在队列里供查看，需 `zcwt coord clear --failed` 清除；`clear` 不重置 `next_id`（id 继续递增）。

```sh
# 服务不可达时：写操作自动入队（退出码 0，输出给出队列 id）
zcwt --coord http://127.0.0.1:8787 lock acquire doc --reason "编辑中"   # → 已加入离线队列 q-0001 …
zcwt --coord http://127.0.0.1:8787 lock acquire doc --reason "编辑中"   # → 该操作已在离线队列 q-0001 中（相同操作不重复入队）
zcwt coord queue                    # 查看队列（本地模式也能看）
zcwt --coord http://127.0.0.1:8787 coord flush --dry-run   # 只列出将重放的操作
zcwt --coord http://127.0.0.1:8787 coord flush             # 重放；全部成功退出码 0，有失败或仍待处理退出码 1
zcwt coord clear [--failed]         # 清空队列 / 只清失败条目
```

### 6.5 限制

- 协调服务是单点：连不上时读操作直接失败（不会退回本地文件，避免两份状态分叉）；写操作可进本地离线队列，
  但需要手动 `zcwt coord flush` 重放，没有自动重试与后台同步（见 6.4）。
- 状态是服务端目录里的两个 JSON 文件，没有备份 / 审计 / 保留期限；审阅 id 在同一协调目录内递增。
- 每用户令牌是静态 Bearer 令牌：无密码登录、无会话过期、无失败限流；协调服务没有自己的用户管理命令，
  需用仓库的 `zcwt user add/rotate/remove` 写同一份 `users.json`（或复制过去）；按 mtime 热重载。
  共享令牌仍是共享口令，操作者由 `X-ZCWT-Actor` 声明（内网 / 只读脚本场景）。
- 服务端权限表每次请求重新读取，改 `members.json` 后无需重启服务。

