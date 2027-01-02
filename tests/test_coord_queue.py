# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""协调服务离线队列测试（M8.10 / M8.12）：CoordUnreachable 分类、入队与去重、flush 幂等重放、
Repo 接入与 CLI coord 子命令。"""

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from zcwt.core.cas_http import CasHttpServer
from zcwt.core.coord import (
    CoordError,
    CoordRemote,
    CoordUnreachable,
    OfflineQueue,
    OfflineQueued,
    RemoteLockManager,
    RemoteReviewManager,
)
from zcwt.core.locks import LockError
from zcwt.core.permissions import PermissionDenied, Policy
from zcwt.core.repo import Repo
from zcwt.core.reviews import ReviewError

ROOT = Path(__file__).resolve().parents[1]
DEAD_URL = "http://127.0.0.1:1"


def _dead() -> CoordRemote:
    return CoordRemote(DEAD_URL, timeout=1.0)


def _run(*args: str, user: str | None = None, env: dict[str, str] | None = None):
    merged = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    for key in ("ZCWT_USER", "ZCWT_COORD_REMOTE", "ZCWT_CAS_REMOTE", "ZCWT_CAS_TOKEN"):
        merged.pop(key, None)
    if user is not None:
        merged["ZCWT_USER"] = user
    merged.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=merged,
        cwd=ROOT,
    )


def _stop(server: CasHttpServer) -> tuple[str, int]:
    """停掉协调服务，返回 (原地址, 端口)——之后可在同一端口重启。"""
    url, port = server.url, server.port
    server.stop()
    return url, port


def _restart(server: CasHttpServer, port: int) -> CasHttpServer:
    """在同一端口重启协调服务（同一协调目录，模拟服务恢复）。"""
    return CasHttpServer(server.store.root, port=port).start()


def _queue_file(repo_dir: str | Path) -> list[dict]:
    path = Path(repo_dir) / ".zcwt" / "coord-queue.json"
    return json.loads(path.read_text(encoding="utf-8"))["entries"]


def _post(url: str, path: str, payload: dict, actor: str = "alice") -> tuple[int, dict]:
    """直接向协调服务发 POST（不走 CoordRemote，用来验证原始响应里的 replayed / 状态码）。"""
    req = urllib.request.Request(
        url + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", "X-ZCWT-Actor": actor},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


@pytest.fixture()
def server(workdir):
    srv = CasHttpServer(workdir / "remote", port=0).start()
    yield srv
    srv.stop()


# ---- 不可达与 HTTP 错误的区分 ----


def test_unreachable_is_distinct_from_http_errors(server):
    dead = _dead()
    with pytest.raises(CoordUnreachable) as excinfo:
        dead.locks()
    assert isinstance(excinfo.value, CoordError)
    assert "无法连接协调服务" in str(excinfo.value)

    remote = CoordRemote(server.url)
    remote.acquire("doc", "alice")
    # HTTP 业务错误（404 / 409）不是「不可达」，不会被当成可重试的写操作入队
    with pytest.raises(ReviewError) as review_err:
        remote.get_review("r-9999")
    assert not isinstance(review_err.value, CoordUnreachable)
    with pytest.raises(LockError) as lock_err:
        remote.acquire("doc", "bob")
    assert not isinstance(lock_err.value, CoordUnreachable)


# ---- 队列文件本身 ----


def test_queue_enqueue_persist_and_clear(workdir):
    path = workdir / "repo" / ".zcwt" / "coord-queue.json"
    queue = OfflineQueue(path)
    assert queue.entries() == [] and queue.pending() == []

    first = queue.enqueue("lock.acquire", "alice", {"asset": "doc", "reason": "编辑中"})
    assert (first.id, first.status, first.attempts) == ("q-0001", "pending", 0)
    assert first.summary() == "doc（编辑中）" and first.target() == "doc"
    second = queue.enqueue(
        "review.open", "bob", {"asset": "paper", "from": "HEAD~1", "to": "HEAD", "title": "初审"}
    )
    assert second.id == "q-0002" and second.summary() == "paper（初审）"
    third = queue.enqueue("review.comment", "bob", {"review_id": "r-0001", "body": "看起来不错"})
    assert third.summary() == "r-0001" and third.target() == "r-0001"

    # 落盘：重新打开仍能读到同样的条目
    reloaded = OfflineQueue(path)
    entries = reloaded.entries()
    assert [entry.id for entry in entries] == ["q-0001", "q-0002", "q-0003"]
    assert entries[0].params == {"asset": "doc", "reason": "编辑中"}
    assert entries[1].params["from"] == "HEAD~1" and entries[1].actor == "bob"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == 1 and data["next_id"] == 4

    with pytest.raises(CoordError, match="未知的离线队列操作"):
        queue.enqueue("lock.steal", "alice", {})

    # 清空后 id 继续递增
    assert queue.clear() == 3
    assert queue.entries() == []
    assert queue.enqueue("lock.release", "alice", {"asset": "doc"}).id == "q-0004"


def test_queue_rejects_corrupt_file(workdir):
    path = workdir / "coord-queue.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(CoordError, match="无法读取"):
        OfflineQueue(path).entries()
    path.write_text(json.dumps({"entries": "oops"}), encoding="utf-8")
    with pytest.raises(CoordError, match="格式不合法"):
        OfflineQueue(path).entries()


def test_queue_dedupes_pending_entries(workdir):
    path = workdir / "q.json"
    queue = OfflineQueue(path)
    first = queue.enqueue("lock.acquire", "alice", {"asset": "doc", "reason": "编辑中"})
    assert len(first.key) == 24  # 随机幂等键，随条目落盘
    again, created = queue.enqueue_or_get("lock.acquire", "alice", {"asset": "doc", "reason": "编辑中"})
    assert created is False and again.id == first.id and again.key == first.key
    assert len(queue.entries()) == 1

    # 参数 / 操作者 / 操作对象不同都不算重复（params 按排序后的 JSON 比较）
    other_reason = queue.enqueue("lock.acquire", "alice", {"asset": "doc", "reason": "另一个原因"})
    other_actor = queue.enqueue("lock.acquire", "bob", {"asset": "doc", "reason": "编辑中"})
    other_asset = queue.enqueue("lock.acquire", "alice", {"asset": "doc2", "reason": "编辑中"})
    assert [other_reason.id, other_actor.id, other_asset.id] == ["q-0002", "q-0003", "q-0004"]
    assert len({first.key, other_reason.key, other_actor.key, other_asset.key}) == 4

    # 重新打开后仍能去重（key 在文件里）
    reloaded = OfflineQueue(path)
    dup, created = reloaded.enqueue_or_get("lock.acquire", "alice", {"asset": "doc", "reason": "编辑中"})
    assert created is False and dup.id == "q-0001" and dup.key == first.key
    assert len(reloaded.entries()) == 4

    # failed 条目不算重复：失败后允许重新发起
    assert reloaded.clear() == 4
    failed = reloaded.enqueue("lock.acquire", "alice", {"asset": "doc", "reason": "x"})
    data = json.loads(path.read_text(encoding="utf-8"))
    data["entries"][0]["status"] = "failed"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    retry, created = reloaded.enqueue_or_get("lock.acquire", "alice", {"asset": "doc", "reason": "x"})
    # clear 不重置 next_id：清空后 id 继续递增（q-0005 / q-0006）
    assert created is True and retry.id == "q-0006" and retry.key != failed.key
    assert failed.id == "q-0005"
    assert [entry.id for entry in reloaded.entries()] == ["q-0005", "q-0006"]


def test_remote_manager_dedupes_repeated_offline_writes(workdir):
    queue = OfflineQueue(workdir / "q.json")
    locks = RemoteLockManager(_dead(), "alice", queue)
    with pytest.raises(OfflineQueued) as excinfo:
        locks.acquire("doc", "alice", "编辑中")
    assert "已加入离线队列 q-0001" in str(excinfo.value)
    # 相同操作再次入队：不追加条目，消息注明已在队列中
    with pytest.raises(OfflineQueued) as excinfo:
        locks.acquire("doc", "alice", "编辑中")
    assert excinfo.value.entry.id == "q-0001" and excinfo.value.entry.action == "lock.acquire"
    assert "已在离线队列 q-0001 中（相同操作不重复入队）" in str(excinfo.value)
    assert "zcwt coord flush" in str(excinfo.value)
    assert [entry.id for entry in queue.entries()] == ["q-0001"]

    reviews = RemoteReviewManager(_dead(), None, queue)
    with pytest.raises(OfflineQueued) as excinfo:
        reviews.open("bob", "doc", "HEAD~1", "HEAD", "初审")
    assert excinfo.value.entry.id == "q-0002"
    with pytest.raises(OfflineQueued) as excinfo:
        reviews.open("bob", "doc", "HEAD~1", "HEAD", "初审")
    assert excinfo.value.entry.id == "q-0002"
    assert "已在离线队列 q-0002 中" in str(excinfo.value)
    with pytest.raises(OfflineQueued) as excinfo:
        reviews.comment("bob", "r-0001", "看起来不错")
    assert excinfo.value.entry.id == "q-0003"
    with pytest.raises(OfflineQueued) as excinfo:
        reviews.comment("bob", "r-0001", "看起来不错")
    assert excinfo.value.entry.id == "q-0003"
    with pytest.raises(OfflineQueued) as excinfo:
        reviews.decide("carol", "r-0001", "approved", "ok")
    assert excinfo.value.entry.id == "q-0004"
    with pytest.raises(OfflineQueued) as excinfo:
        reviews.decide("carol", "r-0001", "approved", "ok")
    assert excinfo.value.entry.id == "q-0004"
    assert [entry.id for entry in queue.entries()] == ["q-0001", "q-0002", "q-0003", "q-0004"]


# ---- 远端管理器：只排写操作 ----


def test_remote_lock_manager_queues_only_writes(workdir):
    queue = OfflineQueue(workdir / "q.json")
    plain = RemoteLockManager(_dead(), "alice")
    with pytest.raises(CoordUnreachable):
        plain.acquire("doc", "alice", "x")
    with pytest.raises(CoordUnreachable):
        plain.release("doc")

    manager = RemoteLockManager(_dead(), "alice", queue)
    with pytest.raises(OfflineQueued) as excinfo:
        manager.acquire("doc", "alice", "编辑中")
    assert "已加入离线队列 q-0001" in str(excinfo.value)
    assert "zcwt coord flush" in str(excinfo.value)
    assert excinfo.value.entry.action == "lock.acquire" and excinfo.value.entry.actor == "alice"
    with pytest.raises(OfflineQueued) as excinfo:
        manager.release("doc")
    assert excinfo.value.entry.id == "q-0002" and excinfo.value.entry.action == "lock.release"
    # 读操作不入队，直接报不可达
    with pytest.raises(CoordUnreachable):
        manager.get("doc")
    with pytest.raises(CoordUnreachable):
        manager.all()
    assert [entry.id for entry in queue.entries()] == ["q-0001", "q-0002"]


def test_remote_review_manager_queues_writes_and_keeps_validation(workdir):
    queue = OfflineQueue(workdir / "q.json")
    manager = RemoteReviewManager(_dead(), None, queue)
    with pytest.raises(OfflineQueued) as excinfo:
        manager.open("bob", "doc", "HEAD~1", "HEAD", "初审")
    assert excinfo.value.entry.action == "review.open"
    assert excinfo.value.entry.params == {"asset": "doc", "from": "HEAD~1", "to": "HEAD", "title": "初审"}
    with pytest.raises(OfflineQueued) as excinfo:
        manager.comment("bob", "r-0001", "看起来不错")
    assert excinfo.value.entry.params == {"review_id": "r-0001", "body": "看起来不错"}
    with pytest.raises(OfflineQueued) as excinfo:
        manager.decide("carol", "r-0001", "approved", "ok")
    assert excinfo.value.entry.action == "review.decide"
    assert excinfo.value.entry.params == {"review_id": "r-0001", "verdict": "approved", "note": "ok"}

    # 本地校验仍在入队之前：非法结论、空评论、缺字段不入队
    with pytest.raises(ReviewError):
        manager.decide("carol", "r-0001", "maybe")
    with pytest.raises(ReviewError):
        manager.comment("bob", "r-0001", "  ")
    with pytest.raises(ReviewError):
        manager.open("bob", "", "HEAD~1", "HEAD")
    assert len(queue.entries()) == 3

    # 未配置队列时原样抛不可达
    with pytest.raises(CoordUnreachable):
        RemoteReviewManager(_dead(), None).open("bob", "doc")


def test_remote_review_manager_offline_decide_skips_local_precheck(workdir):
    members = {"version": 1, "members": {"alice": "owner", "bob": "contributor", "carol": "maintainer"}}
    (workdir / "members.json").write_text(json.dumps(members, ensure_ascii=False), encoding="utf-8")
    queue = OfflineQueue(workdir / "q.json")
    manager = RemoteReviewManager(_dead(), Policy(workdir), queue)
    # 离线读不到审阅：跳过「审阅人不得是发起人」的本地预检，由服务端重放时校验
    with pytest.raises(OfflineQueued) as excinfo:
        manager.decide("carol", "r-0001", "approved", "ok")
    assert excinfo.value.entry.actor == "carol"
    # 本地权限仍先判定：contributor 没有 review.decide
    with pytest.raises(PermissionDenied):
        manager.decide("bob", "r-0001", "approved")
    assert len(queue.entries()) == 1


# ---- flush ----


def test_flush_replays_in_order_after_recovery(server, workdir):
    url, port = _stop(server)
    repo_dir = workdir / "repo"
    Repo.init(repo_dir)
    repo = Repo(repo_dir, actor="alice", coord=url)
    with pytest.raises(OfflineQueued):
        repo.lock_asset("doc", "编辑中")
    with pytest.raises(OfflineQueued):
        repo.reviews().open("alice", "doc", "HEAD~1", "HEAD", "初审")
    queue = repo.offline_queue
    assert queue is not None and [entry.id for entry in queue.entries()] == ["q-0001", "q-0002"]

    fresh = _restart(server, port)
    try:
        result = queue.flush(repo.coord_remote)
        assert (result.ok, result.failed, result.pending, result.stopped) == (2, 0, 0, False)
        assert [item.outcome for item in result.items] == ["ok", "ok"]
        assert result.items[0].detail == "锁 doc 持有人 alice"
        assert result.items[1].detail == "审阅 r-0001（open）"
        assert queue.entries() == []

        remote = CoordRemote(fresh.url)
        assert remote.get_lock("doc").owner == "alice" and remote.get_lock("doc").reason == "编辑中"
        review = remote.get_review("r-0001")
        assert (review.asset, review.author, review.title) == ("doc", "alice", "初审")
    finally:
        fresh.stop()


def test_flush_business_rejection_marks_failed_and_continues(server, workdir):
    CoordRemote(server.url).acquire("doc", "alice", "先到")
    url, port = _stop(server)
    repo_dir = workdir / "repo"
    Repo.init(repo_dir)
    repo = Repo(repo_dir, actor="bob", coord=url)
    with pytest.raises(OfflineQueued):
        repo.lock_asset("doc")
    with pytest.raises(OfflineQueued):
        repo.lock_asset("other", "备用")
    queue = repo.offline_queue

    fresh = _restart(server, port)
    try:
        result = queue.flush(repo.coord_remote)
        assert (result.ok, result.failed, result.pending, result.stopped) == (1, 1, 0, False)
        assert [item.outcome for item in result.items] == ["failed", "ok"]
        assert "已被 alice 锁定" in result.items[0].detail

        entries = queue.entries()
        assert [entry.id for entry in entries] == ["q-0001"]
        failed = entries[0]
        assert failed.status == "failed" and failed.attempts == 1 and failed.failed_at
        assert "已被 alice 锁定" in failed.last_error
        # 后续条目不受失败影响
        assert CoordRemote(fresh.url).get_lock("other").owner == "bob"

        # 失败条目不再重放；clear(failed_only=True) 只清失败条目
        again = queue.flush(repo.coord_remote)
        assert again.items == [] and again.ok == 0 and again.failed == 0 and again.pending == 0
        assert queue.clear(failed_only=True) == 1
        assert queue.entries() == []
    finally:
        fresh.stop()


def test_flush_scoped_to_actor_and_allowed_actions(server, workdir):
    """限定范围重放（M8.15）：只重放指定操作者、指定动作的 pending 条目，其余保留并计入 deferred。"""
    queue = OfflineQueue(workdir / "q.json")
    queue.enqueue("lock.acquire", "alice", {"asset": "a-1", "reason": "alice 的"})  # q-0001
    queue.enqueue("lock.acquire", "bob", {"asset": "b-1", "reason": "bob 的"})  # q-0002
    queue.enqueue("review.open", "alice", {"asset": "a-1", "from": "HEAD~1", "to": "HEAD", "title": "初审"})  # q-0003
    remote = CoordRemote(server.url)

    # dry-run 也按范围列出：只有 alice 的 pending 条目；不在范围（carol）时为空
    preview = queue.flush(remote, dry_run=True, actor="alice")
    assert preview.dry_run and preview.pending == 3 and preview.deferred == 1
    assert [item.entry.id for item in preview.items] == ["q-0001", "q-0003"]
    empty = queue.flush(remote, dry_run=True, actor="carol")
    assert empty.items == [] and empty.pending == 3 and empty.deferred == 3
    assert len(queue.pending()) == 3

    # 只重放 alice 的 lock.acquire：bob 的条目与 alice 的 review.open（不在 allowed 里）都保留
    first = queue.flush(remote, actor="alice", allowed={"lock.acquire"})
    assert (first.ok, first.skipped, first.failed, first.pending, first.deferred, first.stopped) == (1, 0, 0, 2, 2, False)
    assert [item.entry.id for item in first.items] == ["q-0001"]
    assert [entry.id for entry in queue.pending()] == ["q-0002", "q-0003"]
    assert remote.get_lock("a-1").owner == "alice" and remote.get_lock("b-1") is None

    # 只重放 bob：alice 的 review.open 仍不动
    second = queue.flush(remote, actor="bob", allowed={"lock.acquire", "review.open"})
    assert (second.ok, second.pending, second.deferred) == (1, 1, 1)
    assert [entry.id for entry in queue.pending()] == ["q-0003"]
    assert remote.get_lock("b-1").owner == "bob"

    # 不带范围时行为不变：全部重放
    third = queue.flush(remote)
    assert (third.ok, third.pending, third.deferred) == (1, 0, 0)
    assert queue.entries() == []


def test_flush_stops_when_unreachable_and_dry_run(workdir):
    queue = OfflineQueue(workdir / "q.json")
    queue.enqueue("lock.acquire", "alice", {"asset": "doc", "reason": ""})
    queue.enqueue("lock.release", "alice", {"asset": "doc"})

    preview = queue.flush(_dead(), dry_run=True)
    assert preview.dry_run and preview.pending == 2 and preview.ok == 0
    assert [item.outcome for item in preview.items] == ["pending", "pending"]
    assert len(queue.pending()) == 2

    result = queue.flush(_dead())
    assert result.stopped and result.ok == 0 and result.failed == 0 and result.pending == 2
    assert [item.outcome for item in result.items] == ["pending"]
    assert "无法连接协调服务" in result.reason
    assert [entry.id for entry in queue.pending()] == ["q-0001", "q-0002"]


def test_flush_stops_on_auth_error_and_keeps_pending(workdir):
    srv = CasHttpServer(workdir / "remote-token", port=0, token="s3cret").start()
    try:
        queue = OfflineQueue(workdir / "q.json")
        queue.enqueue("lock.acquire", "alice", {"asset": "doc"})
        # 不带令牌 → 401：环境问题，停止并保留 pending（不是把条目判为失败）
        result = queue.flush(CoordRemote(srv.url))
        assert result.stopped and result.pending == 1 and "401" in result.reason
        assert [entry.id for entry in queue.pending()] == ["q-0001"]
        # 带上正确令牌后可重放
        fixed = queue.flush(CoordRemote(srv.url, token="s3cret"))
        assert (fixed.ok, fixed.pending, fixed.stopped) == (1, 0, False)
        assert CoordRemote(srv.url, token="s3cret").get_lock("doc").owner == "alice"
    finally:
        srv.stop()


# ---- flush 幂等：重放前先查状态（M8.12） ----


def test_flush_skips_already_applied_effects(server, workdir):
    """上次请求已被服务端执行、只是响应丢失：重放前查得效果已在，跳过并移除（不重复执行）。"""
    remote = CoordRemote(server.url)
    remote.acquire("doc", "alice", "先到")
    review = remote.open_review("alice", "doc", "HEAD~1", "HEAD", "初审")
    remote.decide_review("bob", review.id, "approved", "LGTM")
    url, port = _stop(server)

    queue = OfflineQueue(workdir / "q.json")
    queue.enqueue("lock.acquire", "alice", {"asset": "doc", "reason": "先到"})          # 锁已在
    queue.enqueue("lock.release", "alice", {"asset": "free"})                            # 锁本来就不存在
    queue.enqueue("review.decide", "bob", {"review_id": review.id, "verdict": "approved", "note": "LGTM"})
    queue.enqueue("lock.acquire", "alice", {"asset": "fresh", "reason": ""})             # 真正要执行的

    fresh = _restart(server, port)
    try:
        result = queue.flush(CoordRemote(fresh.url))
        assert [item.outcome for item in result.items] == ["skipped", "skipped", "skipped", "ok"]
        assert (result.ok, result.skipped, result.failed, result.pending, result.stopped) == (1, 3, 0, 0, False)
        assert "已生效，跳过重放" in result.items[0].detail and "alice" in result.items[0].detail
        assert "已不存在" in result.items[1].detail
        assert "approved" in result.items[2].detail
        assert result.items[3].detail == "锁 fresh 持有人 alice"
        assert queue.entries() == []
        # 服务端状态：没有多出审阅，锁仍是原来那些
        reviews = CoordRemote(fresh.url).list_reviews()
        assert [item.id for item in reviews] == [review.id] and reviews[0].status == "approved"
        assert CoordRemote(fresh.url).get_lock("doc").reason == "先到"
        assert CoordRemote(fresh.url).get_lock("fresh").owner == "alice"
        # 再 flush 一次：没有待重放的操作，不会重复执行任何写操作
        again = queue.flush(CoordRemote(fresh.url))
        assert again.items == [] and (again.ok, again.skipped, again.failed, again.pending) == (0, 0, 0, 0)
    finally:
        fresh.stop()


def test_flush_precheck_business_conflicts_still_fail(server, workdir):
    """效果没有生效、但服务端会拒绝的条目：照常重放并标记 failed（跳过只针对「已生效」）。"""
    remote = CoordRemote(server.url)
    remote.acquire("doc", "alice", "先到")
    review = remote.open_review("alice", "doc", "HEAD~1", "HEAD", "初审")
    remote.decide_review("bob", review.id, "approved", "LGTM")
    url, port = _stop(server)

    queue = OfflineQueue(workdir / "q.json")
    queue.enqueue("lock.acquire", "bob", {"asset": "doc", "reason": ""})                 # 锁在 alice 手里
    queue.enqueue("review.decide", "bob", {"review_id": review.id, "verdict": "rejected", "note": ""})  # 已批准
    queue.enqueue("review.decide", "bob", {"review_id": "r-9999", "verdict": "approved", "note": ""})   # 审阅不存在

    fresh = _restart(server, port)
    try:
        result = queue.flush(CoordRemote(fresh.url))
        assert [item.outcome for item in result.items] == ["failed", "failed", "failed"]
        assert (result.ok, result.skipped, result.failed, result.pending) == (0, 0, 3, 0)
        assert "已被 alice 锁定" in result.items[0].detail
        assert "已结束" in result.items[1].detail
        assert "不存在" in result.items[2].detail
        assert [entry.status for entry in queue.entries()] == ["failed", "failed", "failed"]
        assert CoordRemote(fresh.url).get_review(review.id).status == "approved"
    finally:
        fresh.stop()


def test_flush_review_open_and_comment_idempotent_after_lost_response(server, workdir):
    """review.open / review.comment：第一次重放已被服务端执行、只是响应丢失——带同一幂等键再重放，
    服务端按幂等键去重（返回已有审阅、replayed=True），不会多出一条审阅或一条评论。"""
    remote = CoordRemote(server.url)
    first = remote.open_review("alice", "doc", "HEAD~1", "HEAD", "已有审阅")  # r-0001（没有幂等键）
    url, port = _stop(server)

    queue = OfflineQueue(workdir / "q.json")
    opening = queue.enqueue("review.open", "alice", {"asset": "doc", "from": "HEAD~1", "to": "HEAD", "title": "初审"})
    comment = queue.enqueue("review.comment", "alice", {"review_id": first.id, "body": "看起来不错"})
    assert opening.key and comment.key and opening.key != comment.key

    fresh = _restart(server, port)
    try:
        # 模拟「上次重放已经成功、但响应丢失」：直接用条目的幂等键把两个请求发给服务端
        client = CoordRemote(fresh.url)
        lost_review, replayed = client._open_review("alice", "doc", "HEAD~1", "HEAD", "初审", opening.key)
        assert replayed is False and lost_review.id == "r-0002"
        lost_comment, replayed = client._comment_review("alice", first.id, "看起来不错", comment.key)
        assert replayed is False and len(lost_comment.comments) == 1

        # 再 flush：两条都带同一幂等键重放 → 服务端识别为重复，不新增审阅 / 评论
        result = queue.flush(client)
        assert [item.outcome for item in result.items] == ["ok", "ok"]
        assert (result.ok, result.skipped, result.failed, result.pending) == (2, 0, 0, 0)
        assert result.items[0].detail == "审阅 r-0002（open）（幂等重放，未重复发起）"
        assert result.items[1].detail == "审阅 r-0001（open）（幂等重放，未重复评论）"
        assert queue.entries() == []

        reviews = client.list_reviews()
        assert [item.id for item in reviews] == ["r-0001", "r-0002"]  # 没有 r-0003
        by_id = {item.id: item for item in reviews}
        assert by_id["r-0002"].title == "初审" and by_id["r-0002"].author == "alice"
        # 评论挂在 first（r-0001）上，幂等重放没有多出一条
        assert len(by_id["r-0001"].comments) == 1 and by_id["r-0001"].comments[0].body == "看起来不错"
        assert by_id["r-0002"].comments == ()
    finally:
        fresh.stop()


def test_idempotency_keys_server_side_and_persist(server, workdir):
    """服务端幂等键：同一键重复 POST 不重复生效（发起审阅 200 + replayed，首次 201）；键表持久化。"""
    client = CoordRemote(server.url)
    first, replayed = client._open_review("alice", "doc", "HEAD~1", "HEAD", "初审", "open-key-1")
    assert replayed is False and first.id == "r-0001"
    again, replayed = client._open_review("alice", "doc", "HEAD~1", "HEAD", "初审", "open-key-1")
    assert replayed is True and again.id == "r-0001"
    other, replayed = client._open_review("alice", "doc", "HEAD~1", "HEAD", "初审", "open-key-2")
    assert replayed is False and other.id == "r-0002"
    assert len(client.list_reviews()) == 2

    commented, replayed = client._comment_review("bob", "r-0001", "没问题", "comment-key-1")
    assert replayed is False and len(commented.comments) == 1
    commented, replayed = client._comment_review("bob", "r-0001", "没问题", "comment-key-1")
    assert replayed is True and len(commented.comments) == 1
    commented, replayed = client._comment_review("bob", "r-0001", "没问题", "comment-key-2")
    assert replayed is False and len(commented.comments) == 2

    # 原始 HTTP：首次创建 201 且不带 replayed；重复请求 200 且带 replayed: true；非法 idem 400
    status, body = _post(server.url, "/v1/reviews", {"asset": "doc", "from": "HEAD~1", "to": "HEAD", "title": "x", "idem": "http-key-1"})
    assert status == 201 and body["id"] == "r-0003" and "replayed" not in body
    status, body = _post(server.url, "/v1/reviews", {"asset": "doc", "from": "HEAD~1", "to": "HEAD", "title": "x", "idem": "http-key-1"})
    assert status == 200 and body["id"] == "r-0003" and body["replayed"] is True
    status, body = _post(server.url, "/v1/reviews/r-0001/comments", {"body": "再评", "idem": "comment-key-1"})
    assert status == 200 and body["replayed"] is True and len(body["comments"]) == 2
    status, body = _post(server.url, "/v1/reviews", {"asset": "doc", "from": "HEAD~1", "to": "HEAD", "idem": "bad key!"})
    assert status == 400 and body["error"] == "invalid_request"
    status, body = _post(server.url, "/v1/reviews/r-0001/comments", {"body": "x", "idem": "bad key!"})
    assert status == 400 and body["error"] == "invalid_request"
    assert (Path(server.store.root) / "coord" / "idempotency.json").is_file()

    # 键表落盘：同一协调目录重启服务后，同一幂等键仍被识别为重复请求
    port = server.port
    server.stop()
    fresh = CasHttpServer(server.store.root, port=port).start()
    try:
        restored, replayed = CoordRemote(fresh.url)._open_review("alice", "doc", "HEAD~1", "HEAD", "初审", "open-key-1")
        assert replayed is True and restored.id == "r-0001"
        assert len(CoordRemote(fresh.url).list_reviews()) == 3
    finally:
        fresh.stop()


# ---- Repo 接入 ----


def test_repo_offline_queue_wiring(workdir):
    repo_dir = workdir / "repo"
    Repo.init(repo_dir)
    # 本地模式没有协调服务，也没有离线队列
    local = Repo(repo_dir, actor="alice")
    assert local.coord_remote is None and local.offline_queue is None
    with pytest.raises(LockError):
        local.unlock_asset("doc")

    # 协调模式默认启用离线队列：锁 / 审阅写操作入队，读操作不入队
    repo = Repo(repo_dir, actor="alice", coord=DEAD_URL)
    queue = repo.offline_queue
    assert queue is not None
    assert queue.path == (repo_dir / ".zcwt" / "coord-queue.json").resolve()
    with pytest.raises(OfflineQueued) as excinfo:
        repo.lock_asset("doc", "编辑中")
    assert excinfo.value.entry.action == "lock.acquire"
    with pytest.raises(OfflineQueued) as excinfo:
        repo.unlock_asset("doc")
    assert excinfo.value.entry.action == "lock.release"
    with pytest.raises(OfflineQueued):
        repo.reviews().open("alice", "doc", "HEAD~1", "HEAD", "初审")
    with pytest.raises(OfflineQueued):
        repo.reviews().comment("alice", "r-0001", "备注")
    with pytest.raises(OfflineQueued):
        repo.reviews().decide("alice", "r-0001", "approved", "ok")
    assert [entry.action for entry in queue.entries()] == [
        "lock.acquire",
        "lock.release",
        "review.open",
        "review.comment",
        "review.decide",
    ]
    with pytest.raises(CoordUnreachable):
        repo.locks()
    assert len(queue.entries()) == 5

    # offline=False（仓库服务等共享进程）：不入队，直接报不可达
    shared = Repo(repo_dir, actor="alice", coord=DEAD_URL, offline=False)
    assert shared.offline_queue is None
    with pytest.raises(CoordUnreachable):
        shared.lock_asset("doc2")
    with pytest.raises(CoordUnreachable):
        shared.reviews().open("alice", "doc2", "HEAD~1", "HEAD")
    assert len(queue.entries()) == 5


# ---- CLI ----


def test_cli_offline_queue_flush_and_clear(server, workdir):
    url, port = _stop(server)
    repo_dir = workdir / "repo"
    assert _run("init", str(repo_dir)).returncode == 0

    r = _run("--coord", url, "-C", str(repo_dir), "lock", "acquire", "doc", "--reason", "编辑中", user="alice")
    assert r.returncode == 0, r.stderr
    assert "已加入离线队列 q-0001" in r.stdout and "lock.acquire" in r.stdout and "编辑中" in r.stdout
    r = _run("--coord", url, "-C", str(repo_dir), "review", "open", "--asset", "doc", "--title", "初审", user="alice")
    assert r.returncode == 0, r.stderr
    assert "已加入离线队列 q-0002" in r.stdout
    r = _run("--coord", url, "-C", str(repo_dir), "review", "comment", "r-0001", "看起来不错", user="alice")
    assert r.returncode == 0 and "已加入离线队列 q-0003" in r.stdout

    # 读操作离线时仍直接失败
    r = _run("--coord", url, "-C", str(repo_dir), "lock", "list")
    assert r.returncode == 1 and "无法连接协调服务" in r.stderr

    # 本地模式也能查看队列
    r = _run("-C", str(repo_dir), "coord", "queue")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.strip().splitlines()
    assert len(lines) == 3
    assert "q-0001" in lines[0] and "pending" in lines[0] and "lock.acquire" in lines[0]
    assert "alice" in lines[0] and "编辑中" in lines[0]
    assert "q-0003" in lines[2] and "review.comment" in lines[2]

    # flush 需要协调服务地址
    r = _run("-C", str(repo_dir), "coord", "flush")
    assert r.returncode == 1 and "需要指定协调服务" in r.stderr

    # dry-run 只列出，不改队列
    r = _run("--coord", url, "-C", str(repo_dir), "coord", "flush", "--dry-run")
    assert r.returncode == 0 and "将重放 3 条" in r.stdout and "q-0003" in r.stdout
    assert len(_queue_file(repo_dir)) == 3

    fresh = _restart(server, port)
    try:
        r = _run("--coord", url, "-C", str(repo_dir), "coord", "flush")
        assert r.returncode == 0, r.stderr
        assert "成功 3，失败 0，仍待处理 0" in r.stdout
        assert "锁 doc 持有人 alice" in r.stdout
        r = _run("--coord", url, "-C", str(repo_dir), "lock", "list")
        assert r.returncode == 0 and "doc" in r.stdout and "alice" in r.stdout and "编辑中" in r.stdout
        r = _run("--coord", url, "-C", str(repo_dir), "review", "show", "r-0001")
        assert r.returncode == 0
        info = json.loads(r.stdout)
        assert info["title"] == "初审" and info["comments"][0]["body"] == "看起来不错"
        r = _run("-C", str(repo_dir), "coord", "queue")
        assert r.returncode == 0 and "离线队列为空" in r.stdout
        r = _run("--coord", url, "-C", str(repo_dir), "coord", "flush")
        assert r.returncode == 0 and "没有待重放的操作" in r.stdout
    finally:
        fresh.stop()


def test_cli_flush_reports_already_applied_and_dedupes(server, workdir):
    repo_dir = workdir / "repo"
    assert _run("init", str(repo_dir)).returncode == 0
    # alice 在线先锁住 doc
    r = _run("--coord", server.url, "-C", str(repo_dir), "lock", "acquire", "doc", "--reason", "编辑中", user="alice")
    assert r.returncode == 0, r.stderr
    url, port = _stop(server)
    # 离线时再要求锁 doc（相同操作）：入队；重复一次不再追加
    r = _run("--coord", url, "-C", str(repo_dir), "lock", "acquire", "doc", "--reason", "编辑中", user="alice")
    assert r.returncode == 0 and "已加入离线队列 q-0001" in r.stdout
    r = _run("--coord", url, "-C", str(repo_dir), "lock", "acquire", "doc", "--reason", "编辑中", user="alice")
    assert r.returncode == 0 and "已在离线队列 q-0001 中（相同操作不重复入队）" in r.stdout
    assert len(_queue_file(repo_dir)) == 1

    fresh = _restart(server, port)
    try:
        # 恢复后 flush：锁已在服务端（上次请求其实成功了）→ 跳过重放，不重复执行
        r = _run("--coord", url, "-C", str(repo_dir), "coord", "flush")
        assert r.returncode == 0, r.stderr
        assert "→ 已生效：锁 doc 已由 alice 持有（已生效，跳过重放）" in r.stdout
        assert "重放结果：成功 0（已生效跳过 1），失败 0，仍待处理 0" in r.stdout
        assert _run("-C", str(repo_dir), "coord", "queue").stdout.strip() == "离线队列为空"
    finally:
        fresh.stop()


def test_cli_coord_failed_entries_and_clear(server, workdir):
    repo_dir = workdir / "repo"
    assert _run("init", str(repo_dir)).returncode == 0
    # alice 在线先锁住 doc
    r = _run("--coord", server.url, "-C", str(repo_dir), "lock", "acquire", "doc", "--reason", "先到", user="alice")
    assert r.returncode == 0, r.stderr
    url, port = _stop(server)
    # bob 离线时也要求锁 doc → 入队
    r = _run("--coord", url, "-C", str(repo_dir), "lock", "acquire", "doc", user="bob")
    assert r.returncode == 0 and "已加入离线队列 q-0001" in r.stdout

    fresh = _restart(server, port)
    try:
        r = _run("--coord", url, "-C", str(repo_dir), "coord", "flush")
        assert r.returncode == 1
        assert "失败：资产 doc 已被 alice 锁定" in r.stdout
        assert "成功 0，失败 1，仍待处理 0" in r.stdout
        r = _run("-C", str(repo_dir), "coord", "queue")
        assert r.returncode == 0 and "failed" in r.stdout and "已被 alice 锁定" in r.stdout
        r = _run("--coord", url, "-C", str(repo_dir), "coord", "flush")
        assert r.returncode == 0 and "没有待重放的操作" in r.stdout and "失败条目" in r.stdout
        r = _run("-C", str(repo_dir), "coord", "clear", "--failed")
        assert r.returncode == 0 and "已清除 1 条" in r.stdout and "仅失败条目" in r.stdout
        assert _run("-C", str(repo_dir), "coord", "queue").stdout.strip() == "离线队列为空"
    finally:
        fresh.stop()
