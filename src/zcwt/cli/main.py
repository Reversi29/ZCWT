# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""zcwt 命令行。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from zcwt import __version__
from zcwt.core.kernels import kernel_for
from zcwt.core.locks import LockError
from zcwt.core.merge import MergeConflict, MergeError, merge_asset
from zcwt.core.migrate import MigrationError, import_tree
from zcwt.core.permissions import PermissionDenied, ROLES
from zcwt.core.registry import RegistryError, default_registry
from zcwt.core.repo import Repo, RepoError
from zcwt.core.reviews import ReviewError, ReviewManager
from zcwt.drivers.cylinder import CylinderDriver
from zcwt.drivers.freecad import FreeCADDriver
from zcwt.core.replay import replay
from zcwt.ir.validate import ValidationError, validate_document
from zcwt.sdk.driver import DriverError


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
    driver_id = args.driver or ("freecad" if path.suffix.lower() == ".fcstd" else "cylinder")
    if driver_id == "freecad":
        ir = FreeCADDriver().extract(str(path))
    elif driver_id == "cylinder":
        ir = CylinderDriver().extract(str(path))
    else:
        raise DriverError(f"未知驱动：{driver_id}")
    text = json.dumps(ir, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"已提取配方：{args.out}")
    else:
        print(text, end="")
    return 0


def _cmd_commit(args: argparse.Namespace) -> int:
    repo = Repo(args.repo)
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
    repo = Repo(args.repo)
    infos = repo.log(args.asset)
    if not infos:
        print("（暂无提交）")
        return 0
    for info in infos:
        print(f"{info.sha[:8]}  {info.message}")
    return 0


def _cmd_diff(args: argparse.Namespace) -> int:
    repo = Repo(args.repo)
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
    repo = Repo(args.repo)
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
    repo = Repo(args.repo)
    kind = repo.kind(args.asset, args.rev)
    if kind == "content":
        info = repo.read_meta(args.asset, args.rev)
    else:
        info = {"kind": "recipe", "snapshot": repo.read_pointer(args.asset, args.rev)}
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def _cmd_cas_stats(args: argparse.Namespace) -> int:
    repo = Repo(args.repo)
    print(json.dumps(repo.cas.stats(), ensure_ascii=False, indent=2))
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


def _cmd_member(args: argparse.Namespace) -> int:
    repo = Repo(args.repo)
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


def _cmd_lock(args: argparse.Namespace) -> int:
    repo = Repo(args.repo)
    if args.lock_command == "acquire":
        lock = repo.lock_asset(args.asset, args.reason or "")
        print(f"已锁定 {lock.asset}（{lock.owner}）")
        return 0
    if args.lock_command == "release":
        lock = repo.unlock_asset(args.asset)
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


def _reviews(repo: Repo) -> ReviewManager:
    return ReviewManager(repo.root / ".zcwt" / "reviews.json", repo.policy)


def _cmd_review(args: argparse.Namespace) -> int:
    repo = Repo(args.repo)
    manager = _reviews(repo)
    if args.review_command == "open":
        review = manager.open(repo.actor, args.asset, args.rev_from, args.rev_to, args.title or "")
        print(f"审阅已发起：{review.id}  {review.asset}  {review.rev_from} → {review.rev_to}")
        return 0
    if args.review_command == "comment":
        review = manager.comment(repo.actor, args.review_id, args.body)
        print(f"评论已添加：{review.id}（共 {len(review.comments)} 条）")
        return 0
    if args.review_command == "decide":
        review = manager.decide(repo.actor, args.review_id, args.verdict, args.note or "")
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


def _cmd_import(args: argparse.Namespace) -> int:
    repo = Repo(args.repo)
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
    repo = Repo(args.repo)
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zcwt", description="ZCWT 命令行")
    parser.add_argument("--version", action="version", version=f"zcwt {__version__}")
    parser.add_argument("-C", "--repo", default=".", help="仓库路径（默认当前目录）")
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
    extract_p.add_argument("--driver", choices=["freecad", "cylinder"], help="驱动（默认按扩展名推断）")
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

    cas_p = sub.add_parser("cas", help="CAS 工具")
    cas_sub = cas_p.add_subparsers(dest="cas_command")
    stats = cas_sub.add_parser("stats", help="CAS 统计")
    stats.set_defaults(func=_cmd_cas_stats)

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
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
