# 平台能力（M4 初版）

协作相关的四块能力：权限、锁、审阅、迁移导入。定位是「本地优先」：
状态存在本地仓库的 `.zcwt/` 或仓库根的普通文件里，没有服务端依赖；
后续接入托管服务时，这些文件就是同步的边界。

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
- 存储：`.zcwt/locks.json`（**不入库**）——锁是协调状态，不是历史。
- 规则：
  - 同一资产同一时间只有一个持有人；他人持锁时 `acquire` 抛 `LockError`；
  - 持有人重复加锁会刷新原因与时间；
  - 他人持锁期间，非持有人的提交被拒绝（`RepoError`，提示持有人与原因）；
  - 释放：持有人本人，或具备 `unlock.any` 的 `maintainer` / `owner`。
- 与类型系统的关系：`merge: lock` 的类型（如 `binary`）在语义上最需要独占锁，
  但锁本身不区分类型，任何资产都可锁定。

## 3. 审阅

- 实现：`src/zcwt/core/reviews.py`（`ReviewManager`、`Review`、`ReviewError`）。
- 存储：`.zcwt/reviews.json`（**不入库**）。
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

当前用户通过 `ZCWT_USER=<name>` 指定（默认 `local`）。
