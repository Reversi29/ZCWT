# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""zcwt 命令行。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from zcwt import __version__
from zcwt.core.cas_http import CasHttpServer
from zcwt.core.coord import CoordError, OfflineQueue, OfflineQueued
from zcwt.core.kernels import default_kernels, kernel_for
from zcwt.core.locks import LockError
from zcwt.core.merge import MergeConflict, MergeError, merge_asset
from zcwt.core.migrate import MigrationError, import_tree
from zcwt.core.permissions import PermissionDenied, ROLES
from zcwt.core.registry import RegistryError, default_registry
from zcwt.core.repo import Repo, RepoError
from zcwt.core.reviews import ReviewError
from zcwt.core.sync import FetchResult, PullResult, PushResult, SyncError, fetch, gc, pull, push
from zcwt.core.users import (
    COORD_USERS_ENV,
    USERS_ENV as WEB_USERS_ENV,
    UserStore,
    UserStoreError,
)
from zcwt.core.web import (
    DEFAULT_PORT as WEB_DEFAULT_PORT,
    MAX_UPLOAD_BYTES as WEB_MAX_UPLOAD_BYTES,
    WRITE_TOKEN_ENV as WEB_WRITE_TOKEN_ENV,
    RepoWebServer,
)
from zcwt.core.replay import replay
from zcwt.drivers import default_drivers
from zcwt.ir.validate import ValidationError, validate_document
from zcwt.sdk.driver import DriverError
from zcwt.sdk.plugins import PluginError


def _load_json(path: str) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RepoError(f"无法读取 {path}：{exc}") from exc


def _cmd_ir_validate(args: argparse.Namespace) -> int:
    errors = validate_document(_load_json(args.file))
    if errors:
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
        return 1
    print(f"ok: {args.file}")
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    repo = Repo.init(args.path)
    print(f"已初始化仓库：{repo.root}")
    return 0


def _cmd_replay(args: argparse.Namespace) -> int:
    doc = _load_json(args.recipe)
    result = replay(doc, kernel_for(doc, args.kernel))
    print(f"rebuild_hash: {result.rebuild_hash}")
    print(f"ok: {result.ok}  degraded: {list(result.degraded)}  unresolved: {list(result.unresolved)}")
    if args.out:
        Path(args.out).write_bytes(result.snapshot)
        print(f"重建结果已写入：{args.out}")
    return 0 if result.ok else 1


def _cmd_extract(args: argparse.Namespace) -> int:
    path = Path(args.file)
    drivers = default_drivers()
    driver_id = args.driver or ("freecad" if path.suffix.lower() == ".fcstd" else "cylinder")
    if driver_id not in drivers:
        raise DriverError(f"未知驱动：{driver_id}（可用：{', '.join(drivers.ids())}）")
    ir = drivers.get(driver_id).extract(str(path))
    text = json.dumps(ir, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"已提取配方：{args.out}")
    else:
        print(text, end="")
    return 0


def _cmd_commit(args: argparse.Namespace) -> int:
    repo = _repo(args)
    if args.type:
        try:
            data = Path(args.file).read_bytes()
        except OSError as exc:
            raise RepoError(f"无法读取 {args.file}：{exc}") from exc
        info = repo.commit_content(args.asset, data, args.type, args.message)
        print(f"commit: {info.sha[:12]}  asset: {info.asset}  type: {info.type}")
        print(f"content_hash: {info.content_hash}")
        return 0
    doc = _load_json(args.file)
    info = repo.commit_asset(args.asset, doc, kernel_for(doc, args.kernel), args.message)
    print(f"commit: {info.sha[:12]}  asset: {info.asset}")
    print(f"rebuild_hash: {info.rebuild_hash}")
    return 0


def _cmd_log(args: argparse.Namespace) -> int:
    repo = _repo(args)
    infos = repo.log(args.asset)
    if not infos:
        print("（暂无提交）")
        return 0
    for info in infos:
        print(f"{info.sha[:8]}  {info.message}")
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    repo = _repo(args)
    if len(args.revs) == 0:
        rev_a, rev_b = "HEAD~1", "HEAD"
    elif len(args.revs) == 2:
        rev_a, rev_b = args.revs
    else:
        print("error: diff 需要 0 个或 2 个 REV 参数", file=sys.stderr)
        return 2
    result = repo.diff(args.asset, rev_a, rev_b)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    repo = _repo(args)
    kind = repo.kind(args.asset, args.rev)
    kernel = kernel_for(repo.read_recipe(args.asset, args.rev), args.kernel) if kind == "recipe" else None
    result = repo.verify(args.asset, args.rev, kernel)
    print(f"rebuild_hash: {result.rebuild_hash}")
    print(f"stored_hash : {result.stored_hash}")
    if result.ok:
        if result.kind == "content":
            print("ok: 快照完整，与提交一致")
        else:
            print("ok: 重放结果与提交一致")
        return 0
    if result.kind == "content":
        print("failed: 快照缺失、损坏或与指针不一致")
        return 1
    if result.unresolved:
        print(f"drift: unresolved 节点 {list(result.unresolved)}")
    else:
        print("drift: 重放结果与提交不一致（配方漂移）")
    return 1


def _cmd_meta(args: argparse.Namespace) -> int:
    repo = _repo(args)
    kind = repo.kind(args.asset, args.rev)
    if kind == "content":
        info = repo.read_meta(args.asset, args.rev)
    else:
        info = {"kind": "recipe", "snapshot": repo.read_pointer(args.asset, args.rev)}
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def _repo(args: argparse.Namespace) -> Repo:
    return Repo(args.repo, coord=getattr(args, "coord", None))


def _cmd_export(args: argparse.Namespace) -> int:
    repo = _repo(args)
    size = repo.export_snapshot(args.asset, args.out, args.rev)
    print(f"已导出 {args.asset}（{size} 字节）→ {args.out}")
    return 0


def _cmd_cas_stats(args: argparse.Namespace) -> int:
    repo = _repo(args)
    print(json.dumps(repo.cas.stats(), ensure_ascii=False, indent=2))
    return 0


def _cmd_cas_serve(args: argparse.Namespace) -> int:
    root = Path(args.root)
    token = args.token or os.environ.get("ZCWT_CAS_TOKEN") or None
    users = args.users or os.environ.get(COORD_USERS_ENV) or None
    try:
        server = CasHttpServer(
            root,
            host=args.host,
            port=args.port,
            token=token,
            users=users,
            coord_root=args.coord_root,
            members=args.members,
            verbose=args.verbose,
        )
    except ValueError as exc:  # 显式 --users 指向的文件不存在
        raise UserStoreError(str(exc)) from exc
    server.start()
    if server.user_tokens:
        store = server.users_store
        assert store is not None
        auth = f"每用户登录（{len(store.names())} 个用户，{store.path}）"
        if token:
            auth += " + 共享令牌"
    else:
        auth = "开启" if token else "关闭"
    print(
        f"CAS 远端已启动：{server.url}（存储 {root.resolve()}，协调 {server.coord_root.resolve()}，鉴权{auth}）",
        flush=True,
    )
    try:
        server.wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    print("CAS 远端已停止")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    token = args.token or os.environ.get("ZCWT_CAS_TOKEN") or None
    write_token = args.write_token or os.environ.get(WEB_WRITE_TOKEN_ENV) or None
    users = args.users or os.environ.get(WEB_USERS_ENV) or None
    server = RepoWebServer(
        args.repo,
        host=args.host,
        port=args.port,
        token=token,
        write_token=write_token,
        users=users,
        actor=args.actor,
        coord=args.coord,
        max_upload_bytes=args.max_upload,
        verbose=args.verbose,
    )
    server.start()
    if server.user_tokens:
        store = server.users_store
        assert store is not None
        auth = f"每用户登录（{len(store.names())} 个用户，{store.path}）"
        wauth = "用户令牌（按成员角色 RBAC）"
    else:
        auth = "开启" if token else "关闭"
        if write_token:
            wauth = "独立写令牌" if write_token != token else "与读令牌相同"
        elif token:
            wauth = "沿用读令牌"
        else:
            wauth = "关闭（写操作无需令牌）"
    coord = server.repo.coord_remote.url if server.repo.coord_remote is not None else "本地"
    print(
        f"仓库服务已启动：{server.url}（仓库 {server.repo.root}，协调 {coord}，"
        f"读鉴权{auth}，写鉴权{wauth}，默认操作者 {server.actor}）",
        flush=True,
    )
    try:
        server.wait()
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    print("仓库服务已停止")
    return 0


def _cmd_types(args: argparse.Namespace) -> int:
    reg = default_registry()
    if args.type_command == "show":
        desc = reg.get(args.type_id)
        info = {
            "type": desc.id,
            "parent": desc.parent,
            "chain": list(reg.chain(desc.id)),
            "mode": reg.effective_mode(desc.id),
            "merge": reg.effective_merge(desc.id),
            "facets": list(reg.effective_facets(desc.id)),
            "own_facets": list(desc.facets),
            "identity": list(reg.effective_identity(desc.id)),
        }
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0
    for tid in reg.types():
        facets = ",".join(reg.effective_facets(tid)) or "-"
        print(f"{tid:<16} mode={reg.effective_mode(tid):<8} merge={reg.effective_merge(tid):<6} facets={facets}")
    return 0


def _cmd_kernels(args: argparse.Namespace) -> int:
    registry = default_kernels()
    for entry in registry.entries():
        kernel = registry.create(entry.id)
        source = entry.source or "-"
        print(f"{entry.id:<16} {getattr(kernel, 'name', '-'):<28} source={source}")
    return 0


def _cmd_drivers(args: argparse.Namespace) -> int:
    registry = default_drivers()
    for driver_id in registry.ids():
        driver = registry.get(driver_id)
        print(f"{driver_id:<16} mode={getattr(driver, 'mode', '-'):<8} {type(driver).__name__}")
    return 0


def _cmd_member(args: argparse.Namespace) -> int:
    repo = _repo(args)
    if args.member_command == "add":
        members = repo.policy.add_member(repo.actor, args.name, args.role)
        print(f"已登记 {args.name} → {args.role}")
        print(f"成员：{json.dumps(members, ensure_ascii=False)}")
        return 0
    if args.member_command == "remove":
        members = repo.policy.remove_member(repo.actor, args.name)
        print(f"已移除 {args.name}")
        print(f"成员：{json.dumps(members, ensure_ascii=False)}")
        return 0
    members = repo.policy.members()
    if not members:
        print(f"（单用户本地模式：没有 {repo.policy.path.name}，所有动作放行）")
        return 0
    for name, role in sorted(members.items()):
        print(f"{name:<20} {role}")
    return 0


def _users_store(repo: Repo) -> UserStore:
    store = UserStore.default(repo.root)
    if store.error:
        raise UserStoreError(store.error)
    return store


def _cmd_user(args: argparse.Namespace) -> int:
    repo = _repo(args)
    store = _users_store(repo)
    command = args.user_command or "list"
    if command == "add":
        token = store.add(args.name, args.token)
        if args.role:
            members = repo.policy.add_member(repo.actor, args.name, args.role)
            print(f"已登记成员 {args.name} → {args.role}：{json.dumps(members, ensure_ascii=False)}")
        elif repo.policy.exists() and repo.policy.role_of(args.name) is None:
            print(f"提示：{args.name} 不在 members.json 中，按 viewer（只读）处理；可用 zcwt member add {args.name} --role <角色> 登记")
        print(f"已添加用户 {args.name}")
        print(f"令牌（只显示一次，请妥善保存）：{token}")
        print(f"令牌文件：{store.path}")
        return 0
    if command == "rotate":
        token = store.rotate(args.name, args.token)
        print(f"已轮换用户 {args.name} 的令牌（旧令牌立即失效）")
        print(f"令牌（只显示一次，请妥善保存）：{token}")
        return 0
    if command == "remove":
        store.remove(args.name)
        print(f"已移除用户 {args.name}（其令牌立即失效）")
        return 0
    names = store.names()
    if not names:
        print(f"（还没有用户令牌：{store.path} 不存在或为空；用 zcwt user add <名字> 添加）")
        return 0
    has_policy = repo.policy.exists()
    for name in names:
        role = repo.policy.role_of(name) if has_policy else None
        label = role if role else ("未登记（只读）" if has_policy else "单用户模式")
        print(f"{name:<20} {label}")
    print(f"令牌文件：{store.path}")
    return 0


def _queued_offline(exc: OfflineQueued) -> int:
    """离线入队的写操作：打印入队信息，按成功返回（操作没有执行，恢复后由 zcwt coord flush 重放）。"""
    print(str(exc))
    return 0


def _cmd_lock(args: argparse.Namespace) -> int:
    repo = _repo(args)
    if args.lock_command == "acquire":
        try:
            lock = repo.lock_asset(args.asset, args.reason or "")
        except OfflineQueued as exc:
            return _queued_offline(exc)
        print(f"已锁定 {lock.asset}（{lock.owner}）")
        return 0
    if args.lock_command == "release":
        try:
            lock = repo.unlock_asset(args.asset)
        except OfflineQueued as exc:
            return _queued_offline(exc)
        print(f"已解锁 {lock.asset}（原持有人 {lock.owner}）")
        return 0
    locks = repo.locks()
    if not locks:
        print("（没有锁）")
        return 0
    for lock in locks:
        reason = f"  {lock.reason}" if lock.reason else ""
        print(f"{lock.asset:<24} {lock.owner:<16} {lock.created}{reason}")
    return 0


def _reviews(repo: Repo) -> Any:
    return repo.reviews()


def _cmd_review(args: argparse.Namespace) -> int:
    repo = _repo(args)
    manager = _reviews(repo)
    if args.review_command == "open":
        try:
            review = manager.open(repo.actor, args.asset, args.rev_from, args.rev_to, args.title or "")
        except OfflineQueued as exc:
            return _queued_offline(exc)
        print(f"审阅已发起：{review.id}  {review.asset}  {review.rev_from} → {review.rev_to}")
        return 0
    if args.review_command == "comment":
        try:
            review = manager.comment(repo.actor, args.review_id, args.body)
        except OfflineQueued as exc:
            return _queued_offline(exc)
        print(f"评论已添加：{review.id}（共 {len(review.comments)} 条）")
        return 0
    if args.review_command == "decide":
        try:
            review = manager.decide(repo.actor, args.review_id, args.verdict, args.note or "")
        except OfflineQueued as exc:
            return _queued_offline(exc)
        print(f"审阅结论：{review.id} → {review.status}（{review.decided_by}）")
        return 0
    if args.review_command == "show":
        print(json.dumps(manager.get(args.review_id).to_dict(), ensure_ascii=False, indent=2))
        return 0
    reviews = manager.list(args.status)
    if not reviews:
        print("（暂无审阅）")
        return 0
    for review in reviews:
        print(f"{review.id}  {review.status:<9} {review.asset}  {review.rev_from}..{review.rev_to}  {review.author}")
    return 0


def _queue_of(repo: Repo) -> OfflineQueue:
    """离线队列：协调模式用 Repo 的队列；本地模式直接读 .zcwt/coord-queue.json（只查看 / 清空）。"""
    if repo.offline_queue is not None:
        return repo.offline_queue
    return OfflineQueue(repo.root / ".zcwt" / "coord-queue.json")


def _cmd_coord(args: argparse.Namespace) -> int:
    repo = _repo(args)
    queue = _queue_of(repo)
    command = getattr(args, "coord_command", None) or "queue"
    if command == "queue":
        entries = queue.entries()
        if not entries:
            print("离线队列为空")
            return 0
        for entry in entries:
            error = f"  {entry.last_error}" if entry.last_error else ""
            print(
                f"{entry.id}  {entry.status:<7} {entry.action:<14} {entry.actor:<12} "
                f"{entry.created}  {entry.summary()}{error}"
            )
        return 0
    if command == "clear":
        failed_only = bool(getattr(args, "failed", False))
        removed = queue.clear(failed_only=failed_only)
        suffix = "（仅失败条目）" if failed_only else ""
        print(f"已清除 {removed} 条离线队列条目{suffix}")
        return 0
    # flush：需要协调服务地址
    if repo.coord_remote is None:
        raise CoordError("重放离线队列需要指定协调服务（--coord 或 ZCWT_COORD_REMOTE）")
    if bool(getattr(args, "dry_run", False)):
        result = queue.flush(repo.coord_remote, dry_run=True)
        if not result.items:
            print("没有待重放的操作")
            return 0
        print(f"将重放 {len(result.items)} 条待处理操作（dry-run，未执行）：")
        for item in result.items:
            print(f"{item.entry.id}  {item.entry.action:<14} {item.entry.summary()}")
        return 0
    result = queue.flush(repo.coord_remote)
    labels = {"ok": "成功", "skipped": "已生效", "failed": "失败", "pending": "未处理"}
    for item in result.items:
        entry = item.entry
        print(
            f"{entry.id}  {entry.action:<14} {entry.summary()}  → "
            f"{labels.get(item.outcome, item.outcome)}：{item.detail}"
        )
    failed_left = sum(1 for entry in queue.entries() if entry.status == "failed")
    if not result.items and result.pending == 0:
        if failed_left:
            print(f"没有待重放的操作（队列中另有 {failed_left} 条失败条目，可用 zcwt coord clear --failed 清除）")
        else:
            print("离线队列为空，没有待重放的操作")
        return 0
    tail = f"（{result.reason}）" if result.stopped and result.reason else ""
    skipped = f"（已生效跳过 {result.skipped}）" if result.skipped else ""
    print(f"重放结果：成功 {result.ok}{skipped}，失败 {result.failed}，仍待处理 {result.pending}{tail}")
    if failed_left:
        print(f"失败条目累计 {failed_left} 条（zcwt coord queue 查看，zcwt coord clear --failed 清除）")
    return 0 if result.failed == 0 and result.pending == 0 else 1


def _cmd_import(args: argparse.Namespace) -> int:
    repo = _repo(args)
    type_map: dict[str, str] = {}
    for pair in args.map or []:
        if "=" not in pair:
            raise MigrationError(f"--map 需要 EXT=TYPE 形式：{pair!r}")
        ext, _, type_id = pair.partition("=")
        ext = ext if ext.startswith(".") else "." + ext
        type_map[ext.lower()] = type_id
    items = import_tree(
        repo,
        args.source,
        args.message,
        type_map=type_map or None,
        fallback_type=args.default_type,
    )
    print(f"导入 {len(items)} 个资产：{items[0].sha[:12]}")
    for item in items:
        print(f"  {item.asset:<32} {item.type:<8} {item.source}")
    return 0


def _cmd_merge(args: argparse.Namespace) -> int:
    repo = _repo(args)
    try:
        outcome = merge_asset(
            repo,
            args.asset,
            args.theirs,
            args.message,
            kernel=kernel_for(None, args.kernel) if args.kernel else None,
            base=args.base,
            review_id=args.review,
        )
    except MergeConflict as exc:
        print(json.dumps({"conflicts": exc.conflicts}, ensure_ascii=False, indent=2))
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"merge: {outcome.strategy}  asset: {outcome.asset}  {outcome.ours} <- {outcome.theirs}")
    if outcome.commit is None:
        print("无需新提交" if outcome.strategy in ("identical", "up-to-date") else "已合并")
    else:
        print(f"commit: {outcome.commit.sha[:12]}")
    return 0


def _cas_remote(args: argparse.Namespace) -> str:
    remote = args.cas or os.environ.get("ZCWT_CAS_REMOTE") or ""
    if not remote:
        raise SyncError("需要指定 CAS 远端：--cas <目录或 http://地址> 或环境变量 ZCWT_CAS_REMOTE")
    return remote


def _report_transfer(label: str, stats: Any, git_output: str = "") -> None:
    print(
        f"{label}: blobs={stats.blobs} 传输={stats.blobs_sent} 跳过={stats.blobs_skipped} "
        f"chunks={stats.chunks} 传输={stats.chunks_sent} 跳过={stats.chunks_skipped} "
        f"字节={stats.bytes_sent}"
    )
    if git_output:
        for line in git_output.splitlines():
            print(f"  git: {line}")


def _cmd_push(args: argparse.Namespace) -> int:
    repo = _repo(args)
    result: PushResult = push(
        repo,
        _cas_remote(args),
        git_remote=args.git_remote,
        branch=args.branch,
        git=not args.no_git,
    )
    _report_transfer(f"push {result.branch}", result.stats, result.git_output)
    return 0


def _cmd_pull(args: argparse.Namespace) -> int:
    repo = _repo(args)
    result: PullResult = pull(
        repo,
        _cas_remote(args),
        git_remote=args.git_remote,
        branch=args.branch,
        git=not args.no_git,
    )
    _report_transfer(f"pull {result.branch}", result.stats, result.git_output)
    return 0


def _cmd_fetch(args: argparse.Namespace) -> int:
    repo = _repo(args)
    result: FetchResult = fetch(
        repo,
        _cas_remote(args),
        git_remote=args.git_remote,
        branch=args.branch,
        git=not args.no_git,
    )
    _report_transfer(f"fetch {result.branch}", result.stats, result.git_output)
    return 0


def _cmd_gc(args: argparse.Namespace) -> int:
    repo = _repo(args)
    result = gc(repo, dry_run=args.dry_run)
    prefix = "gc（dry-run）" if result.dry_run else "gc"
    print(
        f"{prefix}: 保留 blobs={result.keep_oids} chunks={result.chunks_kept}  "
        f"删除 blobs={result.blobs_removed} chunks={result.chunks_removed} "
        f"释放字节={result.bytes_freed}"
    )
    return 0


def _sync_common(sub_parser: argparse.ArgumentParser, no_git_help: str) -> None:
    sub_parser.add_argument("--cas", help="CAS 远端：本地目录或 http:// 地址（默认取环境变量 ZCWT_CAS_REMOTE）")
    sub_parser.add_argument("--git-remote", default="origin", help="Git 远端名（默认 origin）")
    sub_parser.add_argument("--branch", help="分支（默认当前分支）")
    sub_parser.add_argument("--no-git", action="store_true", help=no_git_help)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zcwt", description="ZCWT 命令行")
    parser.add_argument("--version", action="version", version=f"zcwt {__version__}")
    parser.add_argument("-C", "--repo", default=".", help="仓库路径（默认当前目录）")
    parser.add_argument(
        "--coord",
        help="协调服务地址 http://…（锁与审阅跨机共享；默认取环境变量 ZCWT_COORD_REMOTE）",
    )
    sub = parser.add_subparsers(dest="command")

    ir = sub.add_parser("ir", help="配方 IR 工具")
    ir_sub = ir.add_subparsers(dest="ir_command")
    validate = ir_sub.add_parser("validate", help="校验一份 IR 文档")
    validate.add_argument("file")
    validate.set_defaults(func=_cmd_ir_validate)

    init = sub.add_parser("init", help="初始化仓库")
    init.add_argument("path", nargs="?", default=".")
    init.set_defaults(func=_cmd_init)

    replay_p = sub.add_parser("replay", help="重放一份配方（按配方线索选内核，可用 --kernel / ZCWT_KERNEL 指定）")
    replay_p.add_argument("recipe")
    replay_p.add_argument("--kernel", help="指定重放内核（cylinder / freecad）")
    replay_p.add_argument("--out", help="把重建结果写到文件")
    replay_p.set_defaults(func=_cmd_replay)

    extract_p = sub.add_parser("extract", help="从原生文件提取配方 IR（.FCStd → FreeCAD 驱动）")
    extract_p.add_argument("file")
    extract_p.add_argument("--driver", help="驱动 id（内置 cylinder / freecad，或插件驱动；默认按扩展名推断）")
    extract_p.add_argument("-o", "--out", help="把配方 IR 写到文件")
    extract_p.set_defaults(func=_cmd_extract)

    commit_p = sub.add_parser("commit", help="提交资产：配方 IR，或按 --type 提交原始文件")
    commit_p.add_argument("file", metavar="FILE", help="配方 IR（无 --type）或原始文件（有 --type）")
    commit_p.add_argument("--asset", required=True)
    commit_p.add_argument("--type", dest="type", help="资产类型（如 paper / dataset / video），给出时按内容资产提交")
    commit_p.add_argument("--kernel", help="配方资产的重放内核（默认按配方线索自动选择）")
    commit_p.add_argument("-m", "--message", required=True)
    commit_p.set_defaults(func=_cmd_commit)

    log_p = sub.add_parser("log", help="查看提交历史")
    log_p.add_argument("--asset")
    log_p.set_defaults(func=_cmd_log)

    diff_p = sub.add_parser("diff", help="语义 diff")
    diff_p.add_argument("--asset", required=True)
    diff_p.add_argument("revs", nargs="*", metavar="REV")
    diff_p.set_defaults(func=_cmd_diff)

    verify_p = sub.add_parser("verify", help="校验资产（配方重放 / 快照完整性）")
    verify_p.add_argument("--asset", required=True)
    verify_p.add_argument("rev", nargs="?", default="HEAD")
    verify_p.add_argument("--kernel", help="配方资产的重放内核（默认按配方线索自动选择）")
    verify_p.set_defaults(func=_cmd_verify)

    meta_p = sub.add_parser("meta", help="查看资产元数据（类型、facet、身份）")
    meta_p.add_argument("--asset", required=True)
    meta_p.add_argument("rev", nargs="?", default="HEAD")
    meta_p.set_defaults(func=_cmd_meta)

    export_p = sub.add_parser("export", help="把资产的快照导出为文件（流式校验，校验通过后原子替换）")
    export_p.add_argument("--asset", required=True)
    export_p.add_argument("out", metavar="OUT", help="导出到的文件路径")
    export_p.add_argument("rev", nargs="?", default="HEAD")
    export_p.set_defaults(func=_cmd_export)

    cas_p = sub.add_parser("cas", help="CAS 工具")
    cas_sub = cas_p.add_subparsers(dest="cas_command")
    stats = cas_sub.add_parser("stats", help="CAS 统计")
    stats.set_defaults(func=_cmd_cas_stats)
    serve = cas_sub.add_parser("serve", help="把本地目录作为 CAS 远端以 HTTP 提供")
    serve.add_argument("--root", required=True, help="远端存储目录（不存在会自动创建）")
    serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    serve.add_argument("--port", type=int, default=8787, help="监听端口（默认 8787；0 表示随机空闲端口）")
    serve.add_argument("--token", help="可选共享 Bearer token（默认取环境变量 ZCWT_CAS_TOKEN）")
    serve.add_argument(
        "--users",
        help=f"每用户登录令牌文件（默认 <coord-root>/users.json，存在时自动启用；也可用 {COORD_USERS_ENV}）",
    )
    serve.add_argument("--coord-root", help="协调状态目录（锁表 / 审阅表；默认 <root>/coord）")
    serve.add_argument("--members", help="服务端权限表（仓库的 members.json；不给则按单用户模式放行）")
    serve.add_argument("--verbose", action="store_true", help="输出访问日志")
    serve.set_defaults(func=_cmd_cas_serve)

    serve_p = sub.add_parser("serve", help="启动仓库服务（JSON API + 单页网页，可读可写）")
    serve_p.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    serve_p.add_argument(
        "--port", type=int, default=WEB_DEFAULT_PORT, help=f"监听端口（默认 {WEB_DEFAULT_PORT}；0 表示随机空闲端口）"
    )
    serve_p.add_argument("--token", help="可选读令牌 Bearer token（默认取环境变量 ZCWT_CAS_TOKEN）")
    serve_p.add_argument(
        "--write-token",
        help=f"可选写令牌 Bearer token（默认取环境变量 {WEB_WRITE_TOKEN_ENV}；不给则写操作沿用读令牌）",
    )
    serve_p.add_argument("--actor", help="未带 X-ZCWT-Actor 请求头时的默认操作者（默认取 ZCWT_USER，再缺省 local）")
    serve_p.add_argument(
        "--users",
        help=f"每用户登录令牌文件（默认 <repo>/.zcwt/users.json，存在时自动启用；也可用 {WEB_USERS_ENV}）",
    )
    serve_p.add_argument(
        "--max-upload",
        type=int,
        default=WEB_MAX_UPLOAD_BYTES,
        help=f"内容上传请求体上限（字节，默认 {WEB_MAX_UPLOAD_BYTES}）",
    )
    serve_p.add_argument("--verbose", action="store_true", help="输出访问日志")
    serve_p.set_defaults(func=_cmd_serve)

    kernels_p = sub.add_parser("kernels", help="列出重放内核（内置 + 插件）")
    kernels_p.set_defaults(func=_cmd_kernels)

    drivers_p = sub.add_parser("drivers", help="列出驱动（内置 + 插件）")
    drivers_p.set_defaults(func=_cmd_drivers)

    types_p = sub.add_parser("types", help="类型注册表")
    types_sub = types_p.add_subparsers(dest="type_command")
    types_sub.add_parser("list", help="列出类型（默认）")
    show = types_sub.add_parser("show", help="查看类型详情")
    show.add_argument("type_id")
    types_p.set_defaults(func=_cmd_types)

    member_p = sub.add_parser("member", help="成员与权限（members.json）")
    member_sub = member_p.add_subparsers(dest="member_command")
    member_sub.add_parser("list", help="列出成员（默认）")
    member_add = member_sub.add_parser("add", help="登记或修改成员")
    member_add.add_argument("name")
    member_add.add_argument("--role", required=True, choices=list(ROLES))
    member_rm = member_sub.add_parser("remove", help="移除成员")
    member_rm.add_argument("name")
    member_p.set_defaults(func=_cmd_member)

    user_p = sub.add_parser("user", help="仓库服务登录用户与访问令牌（.zcwt/users.json，令牌与操作者绑定）")
    user_sub = user_p.add_subparsers(dest="user_command")
    user_sub.add_parser("list", help="列出登录用户（默认）")
    user_add = user_sub.add_parser("add", help="添加用户并生成个人访问令牌（明文只显示一次）")
    user_add.add_argument("name")
    user_add.add_argument("--token", help="指定令牌（缺省随机生成；至少 16 个可见 ASCII 字符）")
    user_add.add_argument("--role", choices=list(ROLES), help="同时在 members.json 登记为该角色")
    user_rotate = user_sub.add_parser("rotate", help="轮换用户的访问令牌（旧令牌立即失效）")
    user_rotate.add_argument("name")
    user_rotate.add_argument("--token", help="指定新令牌（缺省随机生成）")
    user_rm = user_sub.add_parser("remove", help="移除用户（令牌立即失效）")
    user_rm.add_argument("name")
    user_p.set_defaults(func=_cmd_user)

    lock_p = sub.add_parser("lock", help="资产独占锁")
    lock_sub = lock_p.add_subparsers(dest="lock_command")
    lock_sub.add_parser("list", help="列出锁（默认）")
    lock_acq = lock_sub.add_parser("acquire", help="锁定资产")
    lock_acq.add_argument("asset")
    lock_acq.add_argument("--reason", default="")
    lock_rel = lock_sub.add_parser("release", help="解锁资产")
    lock_rel.add_argument("asset")
    lock_p.set_defaults(func=_cmd_lock)

    review_p = sub.add_parser("review", help="审阅请求")
    review_sub = review_p.add_subparsers(dest="review_command")
    review_list = review_sub.add_parser("list", help="列出审阅（默认）")
    review_list.add_argument("--status", choices=["open", "approved", "rejected"])
    review_open = review_sub.add_parser("open", help="发起审阅")
    review_open.add_argument("--asset", required=True)
    review_open.add_argument("--from", dest="rev_from", default="HEAD~1")
    review_open.add_argument("--to", dest="rev_to", default="HEAD")
    review_open.add_argument("--title", default="")
    review_comment = review_sub.add_parser("comment", help="添加评论")
    review_comment.add_argument("review_id")
    review_comment.add_argument("body")
    review_decide = review_sub.add_parser("decide", help="给出结论")
    review_decide.add_argument("review_id")
    review_decide.add_argument("--verdict", required=True, choices=["approved", "rejected"])
    review_decide.add_argument("--note", default="")
    review_show = review_sub.add_parser("show", help="查看审阅详情")
    review_show.add_argument("review_id")
    review_p.set_defaults(func=_cmd_review)

    coord_p = sub.add_parser("coord", help="协调服务离线队列：查看 / 重放 / 清空")
    coord_sub = coord_p.add_subparsers(dest="coord_command")
    coord_sub.add_parser("queue", help="列出离线队列（默认）")
    coord_flush = coord_sub.add_parser("flush", help="按入队顺序重放待处理操作（需要 --coord）")
    coord_flush.add_argument("--dry-run", action="store_true", help="只列出将重放的操作，不执行")
    coord_clear = coord_sub.add_parser("clear", help="清空离线队列")
    coord_clear.add_argument("--failed", action="store_true", help="只清除失败条目")
    coord_p.set_defaults(func=_cmd_coord)

    import_p = sub.add_parser("import", help="把已有目录 / Git 仓库导入为内容资产")
    import_p.add_argument("source")
    import_p.add_argument("-m", "--message", required=True)
    import_p.add_argument("--map", action="append", metavar="EXT=TYPE", help="覆盖扩展名→类型映射，可重复")
    import_p.add_argument("--default-type", default="binary", help="未知扩展名的类型（默认 binary）")
    import_p.set_defaults(func=_cmd_import)

    merge_p = sub.add_parser("merge", help="把另一版本的资产变更合并进 HEAD（语义三路合并 / 审阅门禁）")
    merge_p.add_argument("--asset", required=True)
    merge_p.add_argument("theirs", metavar="THEIRS", help="待合并的版本")
    merge_p.add_argument("-m", "--message", required=True)
    merge_p.add_argument("--base", help="三路合并的基线版本（默认取 git merge-base）")
    merge_p.add_argument("--review", help="manual 合并策略需要的已批准审阅 id")
    merge_p.add_argument("--kernel", help="配方资产的重放内核（默认按配方线索自动选择）")
    merge_p.set_defaults(func=_cmd_merge)

    push_p = sub.add_parser("push", help="推送当前分支：先补 CAS 缺块，再 git push")
    _sync_common(push_p, "只同步 CAS 块，不执行 git push")
    push_p.set_defaults(func=_cmd_push)

    pull_p = sub.add_parser("pull", help="拉取当前分支：先 git pull --ff-only，再补齐本地缺块")
    _sync_common(pull_p, "只补齐本地 CAS 块，不执行 git pull")
    pull_p.set_defaults(func=_cmd_pull)

    fetch_p = sub.add_parser("fetch", help="抓取当前分支：先 git fetch，再补齐 FETCH_HEAD 的缺块")
    _sync_common(fetch_p, "只补齐 FETCH_HEAD 的块，不执行 git fetch")
    fetch_p.set_defaults(func=_cmd_fetch)

    gc_p = sub.add_parser("gc", help="清理本地 CAS 中不被任何 ref 引用的 blob 与块")
    gc_p.add_argument("--dry-run", action="store_true", help="只统计，不删除")
    gc_p.set_defaults(func=_cmd_gc)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 0
    try:
        return int(func(args))
    except (
        RepoError,
        ValidationError,
        RegistryError,
        DriverError,
        PermissionDenied,
        LockError,
        ReviewError,
        MigrationError,
        MergeError,
        SyncError,
        CoordError,
        PluginError,
        UserStoreError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
