# 远程同步（M6）

把 Git 提交与 CAS 快照块在仓库之间搬运。**Git 远端保留协调层权威**（提交、分支、权限、审阅），
CAS 远端只负责内容层：快照按内容定义分块，块以 sha256 寻址，因此可以只传对方缺的块。

- 实现：`src/zcwt/core/sync.py`（`push` / `pull` / `fetch` / `gc`、`CasRemote`、`TransferStats`、`GcStats`），
  `src/zcwt/core/cas.py` 增块 / 清单级读写接口。
- 入口：`zcwt push | pull | fetch [--cas DIR] [--git-remote origin] [--branch B] [--no-git]`，`zcwt gc [--dry-run]`。
- CAS 远端默认取 `--cas`，否则取环境变量 `ZCWT_CAS_REMOTE`。

## 1. 为什么不用 Git 传快照

Git 里存的是 `recipe.json` / `meta.json` / `snapshot.zcwt`（几十字节的指针）；快照本体在 `.zcwt/cas/`
（被 `.gitignore` 忽略）。大文件进 Git 会让仓库膨胀；CAS 分块 + 块级去重 + 缺块协商更适合内容分发。

## 2. 数据模型

- 每个资产提交的 `snapshot.zcwt` 记录 blob oid = `sha256(整份内容)`；
- blob 清单 `blobs/<o[:2]>/<oid>.json`：`{"oid", "size", "chunks": [块哈希, ...]}`；
- 块文件 `chunks/<h[:2]>/<h>`，`h = sha256(块内容)`；块读写都会校验哈希。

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
  - 下载本地缺的块（本地已有的块不传，跨 blob 共享），逐块校验 sha256，写清单，再用 `get_bytes` 整体校验一次；
    整体校验失败会删掉清单，不留半成品。

## 5. gc

- 保留集：`git rev-list --all` 每个提交引用的 oid；保留块 = 保留 blob 清单里的块；
- 删除其余 blob 清单与块，返回 `GcStats(keep_oids, blobs_removed, chunks_removed, bytes_freed, chunks_kept)`；
- `--dry-run` 只统计不删除；
- 所有 ref（分支、tag、远程跟踪分支）都会保护其历史，未 push 的本地提交不会被误删。

## 6. 远端形态

- v0.1：本地目录（网络盘 / 挂载点 / 同步盘），布局与本地 CAS 相同，由 `CasRemote` 封装。
- 以后：HTTP 端点或对等网络实现同一组方法（`has_chunk` / `get_chunk` / `put_chunk` / `manifest` / `write_manifest`）
  即可，上层 `push` / `pull` 逻辑不变；块哈希即校验单元，也便于将来用 tracker / DHT 做对等块交换。

## 7. 限制（v0.1）

- 远端只支持本地目录；没有并发控制与配额（同块重复写入是幂等的，清单写入非原子）。
- `pull` 使用 `--ff-only`：分叉时直接报错，需先手工 rebase / merge。
- 整体校验会把完整内容拼进内存（单文件级内存占用）。
- 锁（`.zcwt/locks.json`）与审阅（`.zcwt/reviews.json`）仍是本地协调状态，不随 push / pull 同步；
  跨机共享留给后续（服务端或可同步元数据分支）。
- `gc` 不处理进行中的写入（单机本地使用）。
