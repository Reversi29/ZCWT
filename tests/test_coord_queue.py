# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""协调服务离线队列测试（M8.10）：CoordUnreachable 分类、入队、flush 重放、Repo 接入与 CLI coord 子命令。"""

import json
import os
import subprocess
import sys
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
