# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""资产级三路合并：把 theirs 版本的变更并入当前 HEAD（ours）。

按资产种类与类型策略分流：
- 配方资产：IR 三路语义合并（zcwt.ir.merge），重放通过才提交；
- 内容资产按类型的 merge 策略：
  - auto   ：含 text facet 的类型做行级三路合并；冲突则整体拒绝；
  - manual ：需要一条已批准、且版本对得上的审阅（--review）；
  - lock   ：只能由该资产的锁持有人执行合并，结果采纳 theirs；
- 快进（ours 等于基线）：直接采纳 theirs，不需要审阅；
- theirs 等于基线：无需合并（up-to-date）。
冲突时不做任何提交，由调用方给出冲突明细后手工解决再提交。
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from typing import Any

from zcwt.core.kernels import kernel_for
from zcwt.core.repo import CommitInfo, Repo, RepoError
from zcwt.core.reviews import ReviewManager
from zcwt.facets.dataset import merge_dataset, serialize_dataset
from zcwt.facets.text import merge_text
from zcwt.facets.timeline import merge_timeline, serialize_timeline
from zcwt.ir.merge import merge_documents
from zcwt.sdk.kernel import Kernel


class MergeError(RuntimeError):
    """合并失败。"""


class MergeConflict(MergeError):
    """存在无法自动消解的冲突。"""

    def __init__(self, conflicts: list[dict[str, Any]] | tuple[dict[str, Any], ...]) -> None:
        self.conflicts = list(conflicts)
        super().__init__(f"合并冲突 {len(self.conflicts)} 处")


@dataclass(frozen=True)
class MergeOutcome:
    asset: str
    base: str | None
    ours: str
    theirs: str
    kind: str  # recipe | content
    strategy: str  # identical | fast-forward | up-to-date | ir | text | manual | lock
    commit: CommitInfo | None = None
    conflicts: tuple[dict[str, Any], ...] = ()

    @property
    def merged(self) -> bool:
        return self.commit is not None


def _merge_base(repo: Repo, ours: str, theirs: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo.root), "merge-base", ours, theirs],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _resolve(repo: Repo, rev: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo.root), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def _has_asset(repo: Repo, asset_id: str, rev: str) -> bool:
    try:
        repo.kind(asset_id, rev)
    except RepoError:
        return False
    return True


def merge_asset(
    repo: Repo,
    asset_id: str,
    theirs: str,
    message: str,
    kernel: Kernel | None = None,
    base: str | None = None,
    review_id: str | None = None,
) -> MergeOutcome:
    """把 theirs 版本合并进 HEAD（ours）。"""
    repo.policy.require(repo.actor, "commit")
    repo._require_rev(theirs)
    ours = "HEAD"
    repo._ensure_unlocked(asset_id)

    kind_ours = repo.kind(asset_id, ours)
    kind_theirs = repo.kind(asset_id, theirs)
    if kind_ours != kind_theirs:
        raise MergeError(f"资产 {asset_id} 在两版中的种类不同（{kind_ours} / {kind_theirs}），无法合并")
    kind = kind_ours

    if base is not None:
        repo._require_rev(base)
    else:
        base = _merge_base(repo, ours, theirs)

    ptr_ours = repo.read_pointer(asset_id, ours)["oid"]
    ptr_theirs = repo.read_pointer(asset_id, theirs)["oid"]
    has_base = base is not None and _has_asset(repo, asset_id, base)
    ptr_base = repo.read_pointer(asset_id, base)["oid"] if has_base else None

    if ptr_ours == ptr_theirs:
        return MergeOutcome(asset_id, base, ours, theirs, kind, "identical")
    if ptr_base is not None and ptr_ours == ptr_base:
        info = _adopt_theirs(repo, asset_id, theirs, kind, kernel, message)
        return MergeOutcome(asset_id, base, ours, theirs, kind, "fast-forward", commit=info)
    if ptr_base is not None and ptr_theirs == ptr_base:
        return MergeOutcome(asset_id, base, ours, theirs, kind, "up-to-date")

    if base is None:
        raise MergeError("没有共同祖先，无法三路合并；请用 --base 指定基线")

    if kind == "recipe":
        return _merge_recipe(repo, asset_id, base, ours, theirs, kernel, message)

    meta = repo.read_meta(asset_id, ours) or repo.read_meta(asset_id, theirs)
    if meta is None:
        raise MergeError(f"资产 {asset_id} 缺少类型元数据")
    type_id = meta["type"]
    strategy = repo.registry.effective_merge(type_id)
    has_base_asset = has_base

    if strategy == "auto":
        merged_bytes, strategy_name = _merge_auto(
            repo, asset_id, type_id, base, ours, theirs, has_base_asset
        )
        info = repo.commit_content(asset_id, merged_bytes, type_id, message)
        return MergeOutcome(asset_id, base, ours, theirs, kind, strategy_name, commit=info)

    if strategy == "manual":
        _require_approved_review(repo, review_id, asset_id, ours, theirs)
        data = repo.read_snapshot(asset_id, theirs)
        info = repo.commit_content(asset_id, data, type_id, message)
        return MergeOutcome(asset_id, base, ours, theirs, kind, "manual", commit=info)

    if strategy == "lock":
        lock = repo.locks_store.get(asset_id)
        if lock is None or lock.owner != repo.actor:
            raise MergeError(
                f"类型 {type_id} 的合并策略为 lock，需由锁持有人合并（当前持有人："
                f"{lock.owner if lock else '无'}）"
            )
        data = repo.read_snapshot(asset_id, theirs)
        info = repo.commit_content(asset_id, data, type_id, message)
        return MergeOutcome(asset_id, base, ours, theirs, kind, "lock", commit=info)

    raise MergeError(f"未知合并策略：{strategy!r}")


def _merge_auto(
    repo: Repo,
    asset_id: str,
    type_id: str,
    base: str,
    ours: str,
    theirs: str,
    has_base_asset: bool,
) -> tuple[bytes, str]:
    """auto 策略：按类型的生效 facet 选择语义合并器，返回（合并后的字节, 策略名）。"""
    facets = repo.registry.effective_facets(type_id)
    base_data = repo.read_snapshot(asset_id, base) if has_base_asset else b""
    ours_data = repo.read_snapshot(asset_id, ours)
    theirs_data = repo.read_snapshot(asset_id, theirs)

    if "text" in facets:
        try:
            base_text = base_data.decode("utf-8")
            ours_text = ours_data.decode("utf-8")
            theirs_text = theirs_data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise MergeError(f"内容不是合法 UTF-8，无法自动合并：{exc}") from exc
        result = merge_text(base_text, ours_text, theirs_text)
        if not result.ok:
            raise MergeConflict(result.conflicts)
        return (result.text or "").encode("utf-8"), "text"

    if "dataset" in facets:
        facet = repo.registry.facet("dataset")
        models = [facet.extract(data) for data in (base_data, ours_data, theirs_data)]
        if any(m is None for m in models):
            raise MergeConflict(
                [
                    {
                        "kind": "dataset.base-missing",
                        "message": "三版内容中至少一版无法解析为 dataset 语义模型（基线缺失或格式不合法），无法自动合并",
                    }
                ]
            )
        result = merge_dataset(*models)  # type: ignore[arg-type]
        if not result.ok:
            raise MergeConflict(result.conflicts)
        return serialize_dataset(result.model), "dataset"

    if "timeline" in facets:
        facet = repo.registry.facet("timeline")
        models = [facet.extract(data) for data in (base_data, ours_data, theirs_data)]
        if any(m is None for m in models):
            raise MergeConflict(
                [
                    {
                        "kind": "timeline.base-missing",
                        "message": "三版内容中至少一版无法解析为 timeline 语义模型（基线缺失或格式不合法），无法自动合并",
                    }
                ]
            )
        result = merge_timeline(*models)  # type: ignore[arg-type]
        if not result.ok:
            raise MergeConflict(result.conflicts)
        return serialize_timeline(result.model), "timeline"

    raise MergeError(
        f"类型 {type_id} 的合并策略为 auto，但暂不支持该类型的语义合并，请手工合并后提交"
    )


def _adopt_theirs(
    repo: Repo,
    asset_id: str,
    theirs: str,
    kind: str,
    kernel: Kernel | None,
    message: str,
) -> CommitInfo:
    if kind == "recipe":
        recipe = repo.read_recipe(asset_id, theirs)
        if kernel is None:
            kernel = kernel_for(recipe)
        return repo.commit_asset(asset_id, recipe, kernel, message)
    meta = repo.read_meta(asset_id, theirs)
    if meta is None:
        raise MergeError(f"资产 {asset_id} 缺少类型元数据")
    return repo.commit_content(asset_id, repo.read_snapshot(asset_id, theirs), meta["type"], message)


def _merge_recipe(
    repo: Repo,
    asset_id: str,
    base: str,
    ours: str,
    theirs: str,
    kernel: Kernel | None,
    message: str,
) -> MergeOutcome:
    base_doc = repo.read_recipe(asset_id, base) if _has_asset(repo, asset_id, base) else {"nodes": []}
    result = merge_documents(
        base_doc,
        repo.read_recipe(asset_id, ours),
        repo.read_recipe(asset_id, theirs),
    )
    if not result.ok:
        raise MergeConflict(result.conflicts)
    assert result.doc is not None
    if kernel is None:
        kernel = kernel_for(result.doc)
    info = repo.commit_asset(asset_id, result.doc, kernel, message)
    return MergeOutcome(asset_id, base, ours, theirs, "recipe", "ir", commit=info)


def _require_approved_review(
    repo: Repo, review_id: str | None, asset_id: str, ours: str, theirs: str
) -> None:
    if not review_id:
        raise MergeError("该类型的合并策略为 manual，需要提供已批准的审阅（--review）")
    manager = ReviewManager(repo.root / ".zcwt" / "reviews.json", repo.policy)
    try:
        review = manager.get(review_id)
    except Exception as exc:  # ReviewError
        raise MergeError(str(exc)) from exc
    if review.asset != asset_id:
        raise MergeError(f"审阅 {review_id} 针对的是资产 {review.asset}，与 {asset_id} 不符")
    if review.status != "approved":
        raise MergeError(f"审阅 {review_id} 尚未批准（当前状态：{review.status}）")
    ours_sha, theirs_sha = _resolve(repo, ours), _resolve(repo, theirs)
    from_sha, to_sha = _resolve(repo, review.rev_from), _resolve(repo, review.rev_to)
    pair = {ours_sha, theirs_sha}
    if pair != {from_sha, to_sha}:
        raise MergeError(
            f"审阅 {review_id} 的版本范围（{review.rev_from}..{review.rev_to}）与待合并版本（{ours}..{theirs}）不匹配"
        )
