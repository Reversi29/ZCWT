# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""协调层跨机共享测试：服务端锁 / 审阅端点、客户端 CoordRemote、远端管理器、
服务端权限、并发、跨机仓库与 CLI。"""

import hashlib
import http.client
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from zcwt.core.cas_http import CasHttpServer
from zcwt.core.coord import (
    ACTOR_HEADER,
    CoordError,
    CoordRemote,
    RemoteLockManager,
    RemoteReviewManager,
)
from zcwt.core.locks import LockError
from zcwt.core.permissions import PermissionDenied, Policy
from zcwt.core.repo import Repo, RepoError
from zcwt.core.reviews import ReviewError
from zcwt.core.users import UserStore, UserStoreError

ROOT = Path(__file__).resolve().parents[1]

MEMBERS = {
    "version": 1,
    "members": {"alice": "owner", "bob": "contributor", "carol": "maintainer", "dave": "viewer"},
}


def _raw(server: CasHttpServer, method: str, path: str, body=None, headers: dict | None = None):
    """发一个原始 HTTP 请求，返回 (状态码, 响应体, 响应头)。"""
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        return resp.status, resp.read(), dict(resp.getheaders())
    finally:
        conn.close()


def _err(payload: bytes) -> dict:
    return json.loads(payload.decode("utf-8"))


@pytest.fixture()
def server(workdir):
    """无服务端权限表（单用户模式）的协调服务。"""
    srv = CasHttpServer(workdir / "remote", port=0).start()
    yield srv
    srv.stop()


@pytest.fixture()
def governed(workdir):
    """带服务端成员策略的协调服务：alice owner、bob contributor、carol maintainer、dave viewer。"""
    members = workdir / "members.json"
    members.write_text(json.dumps(MEMBERS, ensure_ascii=False), encoding="utf-8")
    srv = CasHttpServer(workdir / "remote-gov", port=0, members=members).start()
    yield srv
    srv.stop()


@pytest.fixture()
def remote(server):
    return CoordRemote(server.url)


# ---- 客户端基础 ----


def test_client_rejects_bad_url():
    with pytest.raises(ValueError):
        CoordRemote("ftp://example.com/coord")
    with pytest.raises(ValueError):
        CoordRemote("127.0.0.1:8787")


def test_client_unreachable_raises_coord_error():
    dead = CoordRemote("http://127.0.0.1:1", timeout=1.0)
    with pytest.raises(CoordError) as excinfo:
        dead.locks()
    assert "无法连接协调服务" in str(excinfo.value)


# ---- 锁 ----


def test_lock_lifecycle(server, remote):
    assert remote.locks() == []
    assert remote.get_lock("doc") is None

    lock = remote.acquire("doc", "alice", "写第二章")
    assert (lock.asset, lock.owner, lock.reason) == ("doc", "alice", "写第二章")
    assert lock.created
    assert remote.get_lock("doc").owner == "alice"

    # 同一持有人重复加锁：刷新原因与时间
    again = remote.acquire("doc", "alice", "续写")
    assert again.owner == "alice" and again.reason == "续写"

    # 他人持锁时不能再加锁
    with pytest.raises(LockError, match="已被 alice 锁定"):
        remote.acquire("doc", "bob")

    assert [item.asset for item in remote.locks()] == ["doc"]

    released = remote.release("doc", "alice")
    assert released.owner == "alice"
    assert remote.get_lock("doc") is None
    with pytest.raises(LockError, match="未锁定"):
        remote.release("doc", "alice")


def test_lock_state_lives_in_coord_root(server, remote):
    remote.acquire("doc", "alice", "编辑")
    assert server.coord_root == server.store.root / "coord"
    data = json.loads((server.coord_root / "locks.json").read_text(encoding="utf-8"))
    assert data["doc"]["owner"] == "alice" and data["doc"]["reason"] == "编辑"
    remote.release("doc", "alice")
    assert json.loads((server.coord_root / "locks.json").read_text(encoding="utf-8")) == {}


def test_lock_permissions_on_server(governed):
    remote = CoordRemote(governed.url)
    remote.acquire("doc", "alice", "编辑中")

    with pytest.raises(LockError, match="已被 alice 锁定"):
        remote.acquire("doc", "bob")
    # contributor 不能解别人的锁
    with pytest.raises(PermissionDenied, match="unlock.any"):
        remote.release("doc", "bob")
    # viewer 与未登记用户不能加锁
    with pytest.raises(PermissionDenied):
        remote.acquire("other", "dave")
    with pytest.raises(PermissionDenied):
        remote.acquire("other", "mallory")
    # maintainer 可以解别人的锁
    assert remote.release("doc", "carol").owner == "alice"
    assert remote.get_lock("doc") is None
    # 锁释放后 bob 可以加锁
    assert remote.acquire("doc", "bob").owner == "bob"


# ---- 审阅 ----


def test_review_lifecycle(server, remote):
    first = remote.open_review("alice", "doc", "HEAD~1", "HEAD", "初审")
    assert first.id == "r-0001" and first.status == "open" and first.author == "alice"
    second = remote.open_review("bob", "doc2")
    assert second.id == "r-0002"
    assert second.rev_from == "HEAD~1" and second.rev_to == "HEAD"

    commented = remote.comment_review("bob", first.id, "引用需要核对")
    assert len(commented.comments) == 1
    assert commented.comments[0].author == "bob" and commented.comments[0].body == "引用需要核对"
    assert remote.get_review(first.id).comments[0].body == "引用需要核对"

    assert [r.id for r in remote.list_reviews()] == ["r-0001", "r-0002"]
    assert [r.id for r in remote.list_reviews("open")] == ["r-0001", "r-0002"]
    assert remote.list_reviews("approved") == []

    decided = remote.decide_review("carol", first.id, "approved", "LGTM")
    assert decided.status == "approved" and decided.decided_by == "carol"
    assert decided.decision_note == "LGTM" and decided.decided_at
    assert [r.id for r in remote.list_reviews("approved")] == ["r-0001"]
    assert [r.id for r in remote.list_reviews("open")] == ["r-0002"]

    # 已结束的审阅不能再评论或改判
    with pytest.raises(ReviewError, match="已结束"):
        remote.comment_review("bob", first.id, "补充")
    with pytest.raises(ReviewError, match="已结束"):
        remote.decide_review("carol", first.id, "rejected")

    # 不存在的审阅
    with pytest.raises(ReviewError, match="不存在"):
        remote.get_review("r-9999")
    with pytest.raises(ReviewError, match="不存在"):
        remote.comment_review("bob", "r-9999", "x")
    with pytest.raises(ReviewError, match="不存在"):
        remote.decide_review("carol", "r-9999", "approved")

    stored = json.loads((server.coord_root / "reviews.json").read_text(encoding="utf-8"))
    assert stored["version"] == 1 and stored["reviews"]["r-0001"]["status"] == "approved"


def test_review_permissions_on_server(governed):
    remote = CoordRemote(governed.url)
    with pytest.raises(PermissionDenied):
        remote.open_review("dave", "doc")
    with pytest.raises(PermissionDenied):
        remote.open_review("mallory", "doc")

    review = remote.open_review("bob", "doc", title="初审")
    with pytest.raises(PermissionDenied):
        remote.decide_review("bob", review.id, "approved")  # contributor 无 review.decide
    assert remote.decide_review("carol", review.id, "approved").status == "approved"

    # 多用户模式：审阅人不得是发起人本人
    own = remote.open_review("carol", "doc", title="自审")
    with pytest.raises(ReviewError, match="发起人"):
        remote.decide_review("carol", own.id, "approved")
    assert remote.get_review(own.id).status == "open"
    assert remote.comment_review("bob", own.id, "看过了").comments[0].author == "bob"


# ---- 远端管理器（与本地管理器同接口） ----


def test_remote_lock_manager(server, remote):
    mgr = RemoteLockManager(remote, "alice")
    assert mgr.get("doc") is None and mgr.all() == []
    lock = mgr.acquire("doc", "alice", "why")
    assert mgr.get("doc").reason == "why"
    assert mgr.acquire("doc", "alice").owner == "alice"
    assert [item.asset for item in mgr.all()] == ["doc"]
    mgr.release("doc")
    assert lock.owner == "alice" and mgr.get("doc") is None
    mgr.acquire("doc", "alice")
    with pytest.raises(LockError, match="已被 alice 锁定"):
        mgr.acquire("doc", "bob")


def test_remote_review_manager_with_local_policy(server, remote, workdir):
    policy_root = workdir / "policy-repo"
    policy_root.mkdir()
    policy = Policy(policy_root)
    policy.add_member("alice", "bob", "contributor")
    policy.add_member("alice", "carol", "maintainer")
    manager = RemoteReviewManager(remote, policy)

    with pytest.raises(PermissionDenied):
        manager.open("mallory", "doc")
    review = manager.open("bob", "doc", "HEAD~1", "HEAD", "初审")
    with pytest.raises(PermissionDenied):
        manager.decide("bob", review.id, "approved")
    own = manager.open("carol", "doc2")
    with pytest.raises(ReviewError, match="发起人"):
        manager.decide("carol", own.id, "approved")
    # 自审被拒后状态未变
    assert manager.get(own.id).status == "open"
    manager.comment("carol", review.id, "补充说明")
    done = manager.decide("carol", review.id, "approved", "LGTM")
    assert done.status == "approved" and manager.get(review.id).decision_note == "LGTM"
    assert [r.id for r in manager.list("approved")] == [review.id]
    with pytest.raises(ReviewError):
        manager.comment("carol", review.id, "已结束")
    with pytest.raises(ReviewError):
        manager.open("bob", "")


def test_remote_review_manager_single_user_can_self_decide(server, remote):
    manager = RemoteReviewManager(remote)  # 没有 policy：单用户模式
    review = manager.open("alice", "doc", title="自审")
    assert manager.decide("alice", review.id, "rejected", "不需要").status == "rejected"
    with pytest.raises(ReviewError):
        manager.decide("alice", review.id, "maybe")


# ---- HTTP 协议与错误码 ----


def test_lock_http_errors(server, remote):
    status, body, _ = _raw(server, "PUT", "/v1/locks/doc", body=b'{"reason": "x"}')
    assert status == 400 and _err(body)["error"] == "actor_required"

    status, body, _ = _raw(server, "PUT", "/v1/locks/doc", body=b'{"reason": 1}', headers={ACTOR_HEADER: "alice"})
    assert status == 400 and _err(body)["error"] == "invalid_request"

    status, body, _ = _raw(server, "PUT", "/v1/locks/doc", body=b"not-json", headers={ACTOR_HEADER: "alice"})
    assert status == 400 and _err(body)["error"] == "invalid_json"

    status, body, _ = _raw(server, "PUT", "/v1/locks/doc", body=b"[1, 2]", headers={ACTOR_HEADER: "alice"})
    assert status == 400 and _err(body)["error"] == "invalid_request"

    for bad in ("..", "a/b", "-bad", "a%20b"):
        status, body, _ = _raw(server, "GET", f"/v1/locks/{bad}")
        assert status == 400 and _err(body)["error"] == "invalid_asset", bad

    status, body, _ = _raw(server, "PUT", "/v1/locks/doc", body=b"{}", headers={ACTOR_HEADER: "x" * 200})
    assert status == 400 and _err(body)["error"] == "invalid_actor"

    status, body, _ = _raw(server, "GET", "/v1/locks/doc")
    assert status == 404 and _err(body)["error"] == "lock_not_found"

    status, body, _ = _raw(server, "DELETE", "/v1/locks/doc")
    assert status == 400 and _err(body)["error"] == "actor_required"
    status, body, _ = _raw(server, "DELETE", "/v1/locks/doc", headers={ACTOR_HEADER: "alice"})
    assert status == 404 and _err(body)["error"] == "lock_not_found"

    # 集合路径只允许 GET；资产路径只允许 GET / PUT / DELETE
    status, _, headers = _raw(server, "POST", "/v1/locks", body=b"{}", headers={ACTOR_HEADER: "alice"})
    assert status == 405 and headers["Allow"] == "GET"
    status, _, headers = _raw(server, "PATCH", "/v1/locks/doc", body=b"{}", headers={ACTOR_HEADER: "alice"})
    assert status == 405 and headers["Allow"] == "GET, PUT, DELETE"

    # PUT 新建 201、同人刷新 200
    status, body, _ = _raw(server, "PUT", "/v1/locks/doc", body=b"", headers={ACTOR_HEADER: "alice"})
    assert status == 201 and _err(body)["owner"] == "alice"
    status, body, _ = _raw(server, "PUT", "/v1/locks/doc", body=b"{}", headers={ACTOR_HEADER: "alice"})
    assert status == 200 and _err(body)["owner"] == "alice"
    # 他人加锁 409
    status, body, _ = _raw(server, "PUT", "/v1/locks/doc", body=b"{}", headers={ACTOR_HEADER: "bob"})
    assert status == 409 and _err(body)["error"] == "lock_held"


def test_review_http_errors(server, remote):
    actor = {ACTOR_HEADER: "alice"}
    status, body, _ = _raw(server, "POST", "/v1/reviews", body=b'{"asset": "doc"}', headers=actor)
    assert status == 400 and _err(body)["error"] == "review_invalid"
    status, body, _ = _raw(server, "POST", "/v1/reviews", body=b'{"asset": "bad/id", "from": "a", "to": "b"}', headers=actor)
    assert status == 400 and _err(body)["error"] == "invalid_asset"
    status, body, _ = _raw(server, "POST", "/v1/reviews", body=b'{"asset": "doc", "from": "a", "to": "b"}')
    assert status == 400 and _err(body)["error"] == "actor_required"
    status, _, headers = _raw(server, "DELETE", "/v1/reviews", headers=actor)
    assert status == 405 and headers["Allow"] == "GET, POST"

    review = remote.open_review("alice", "doc")
    status, body, _ = _raw(server, "GET", "/v1/reviews/r-9999")
    assert status == 404 and _err(body)["error"] == "review_not_found"
    status, body, _ = _raw(server, "GET", f"/v1/reviews/{review.id}/unknown")
    assert status == 404 and _err(body)["error"] == "not_found"
    status, _, headers = _raw(server, "DELETE", f"/v1/reviews/{review.id}", headers=actor)
    assert status == 405 and headers["Allow"] == "GET"
    status, _, headers = _raw(server, "GET", f"/v1/reviews/{review.id}/comments")
    assert status == 405 and headers["Allow"] == "POST"

    status, body, _ = _raw(server, "POST", f"/v1/reviews/{review.id}/comments", body=b'{"body": "  "}', headers=actor)
    assert status == 400 and _err(body)["error"] == "review_invalid"
    status, body, _ = _raw(server, "POST", f"/v1/reviews/{review.id}/comments", body=b'{"body": 1}', headers=actor)
    assert status == 400 and _err(body)["error"] == "review_invalid"
    status, body, _ = _raw(server, "POST", f"/v1/reviews/{review.id}/decisions", body=b'{"verdict": "maybe"}', headers=actor)
    assert status == 400 and _err(body)["error"] == "review_invalid"
    status, body, _ = _raw(server, "POST", f"/v1/reviews/{review.id}/decisions", body=b'{"verdict": "approved", "note": 1}', headers=actor)
    assert status == 400 and _err(body)["error"] == "review_invalid"
    status, body, _ = _raw(server, "POST", "/v1/reviews/r-9999/comments", body=b'{"body": "x"}', headers=actor)
    assert status == 404 and _err(body)["error"] == "review_not_found"
    status, body, _ = _raw(server, "POST", f"/v1/reviews/{review.id}/comments", body=b'{"body": "x"}')
    assert status == 400 and _err(body)["error"] == "actor_required"


def test_coord_body_too_large(workdir):
    srv = CasHttpServer(workdir / "small", port=0, max_coord_bytes=64).start()
    try:
        big = json.dumps({"asset": "doc", "from": "a", "to": "b", "title": "x" * 200}).encode("utf-8")
        status, body, _ = _raw(srv, "POST", "/v1/reviews", body=big, headers={ACTOR_HEADER: "alice"})
        assert status == 413 and _err(body)["error"] == "too_large"
        # 未超限的请求仍正常
        assert CoordRemote(srv.url).open_review("alice", "doc").id == "r-0001"
    finally:
        srv.stop()


def test_coord_token_auth(workdir):
    srv = CasHttpServer(workdir / "auth", port=0, token="tok-123").start()
    try:
        with pytest.raises(CoordError) as excinfo:
            CoordRemote(srv.url).acquire("doc", "alice")
        assert "401" in str(excinfo.value)
        status, body, headers = _raw(srv, "GET", "/v1/locks")
        assert status == 401 and _err(body)["error"] == "unauthorized"
        assert headers.get("WWW-Authenticate") == "Bearer"
        # 错误 token 同样被拒
        with pytest.raises(CoordError):
            CoordRemote(srv.url, token="wrong").locks()
        authed = CoordRemote(srv.url, token="tok-123")
        assert authed.acquire("doc", "alice").owner == "alice"
        assert [item.asset for item in authed.locks()] == ["doc"]
    finally:
        srv.stop()


def test_coord_serializes_concurrent_requests(server):
    results: list[object] = []
    lock = threading.Lock()

    def _try_acquire(index: int) -> None:
        try:
            outcome: object = CoordRemote(server.url).acquire("doc", f"user{index}", "")
        except LockError as exc:
            outcome = exc
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=_try_acquire, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    winners = [r for r in results if not isinstance(r, Exception)]
    losers = [r for r in results if isinstance(r, LockError)]
    assert len(winners) == 1 and len(losers) == 7
    assert CoordRemote(server.url).locks()[0].owner == winners[0].owner  # type: ignore[union-attr]

    ids: list[str] = []

    def _open(index: int) -> None:
        review = CoordRemote(server.url).open_review("alice", "doc", title=f"t{index}")
        with lock:
            ids.append(review.id)

    threads = [threading.Thread(target=_open, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(ids) == [f"r-{i:04d}" for i in range(1, 9)]


# ---- 跨机仓库 ----


def _git(path: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True).stdout


def _setup(workdir: Path):
    alice = Repo.init(workdir / "alice", actor="alice")
    branch = _git(alice.root, "symbolic-ref", "--short", "HEAD").strip()
    origin = workdir / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", branch, str(origin)], check=True)
    _git(alice.root, "remote", "add", "origin", str(origin))
    return origin, alice, branch


def _clone(origin: Path, workdir: Path, name: str, coord: str | None = None) -> Repo:
    target = workdir / name
    subprocess.run(["git", "clone", "-q", str(origin), str(target)], check=True)
    return Repo(target, actor=name, coord=coord)


def _shared_setup(workdir: Path):
    """alice 建仓库与成员策略（members.json 一并入库），提交一个内容资产并推到 origin。"""
    origin, alice_local, branch = _setup(workdir)
    alice_local.policy.add_member("alice", "bob", "contributor")
    alice_local.policy.add_member("alice", "carol", "maintainer")
    alice_local.policy.add_member("alice", "dave", "viewer")
    _git(alice_local.root, "add", "members.json")
    _git(
        alice_local.root,
        "-c", "user.name=alice", "-c", "user.email=alice@zcwt.local",
        "commit", "-q", "-m", "members",
    )
    alice_local.commit_content("doc", b"v1", "text", "v1")
    _git(alice_local.root, "push", "-q", "origin", branch)
    return origin, alice_local, branch


def test_two_machines_share_locks(workdir, server):
    origin, alice_local, _branch = _shared_setup(workdir)
    alice = Repo(alice_local.root, actor="alice", coord=server.url)
    bob = _clone(origin, workdir, "bob", coord=server.url)
    carol = _clone(origin, workdir, "carol", coord=server.url)

    lock = alice.lock_asset("doc", "改第二章")
    assert lock.owner == "alice"
    # bob 在另一台机器上看到 alice 的锁
    assert [(item.asset, item.owner) for item in bob.locks()] == [("doc", "alice")]

    # bob 的提交被锁挡住；加锁也被拒
    with pytest.raises(RepoError, match="已被 alice 锁定"):
        bob.commit_content("doc", b"v2", "text", "bob 改")
    with pytest.raises(LockError):
        bob.lock_asset("doc")
    # contributor 不能解别人的锁；maintainer 可以
    with pytest.raises(PermissionDenied):
        bob.unlock_asset("doc")
    assert carol.unlock_asset("doc").owner == "alice"
    assert bob.locks() == []

    # 锁释放后 bob 可以提交
    info = bob.commit_content("doc", b"v2", "text", "bob 改")
    assert info.content_hash
    # 锁表只在服务端，仓库本地不再生成 locks.json
    assert not (bob.root / ".zcwt" / "locks.json").exists()
    assert not (alice.root / ".zcwt" / "locks.json").exists()
    assert (server.coord_root / "locks.json").is_file()


def test_two_machines_share_reviews(workdir, server):
    origin, alice_local, _branch = _shared_setup(workdir)
    alice = Repo(alice_local.root, actor="alice", coord=server.url)
    bob = _clone(origin, workdir, "bob", coord=server.url)
    carol = _clone(origin, workdir, "carol", coord=server.url)

    review = alice.reviews().open("alice", "doc", "HEAD~1", "HEAD", "初审")
    assert review.id == "r-0001"
    # 另一台机器看到同一份审阅
    assert bob.reviews().get(review.id).status == "open"
    commented = bob.reviews().comment("bob", review.id, "看过了")
    assert len(commented.comments) == 1
    with pytest.raises(PermissionDenied):
        bob.reviews().decide("bob", review.id, "approved")
    decided = carol.reviews().decide("carol", review.id, "approved", "LGTM")
    assert decided.status == "approved"
    assert alice.reviews().get(review.id).decided_by == "carol"
    assert [r.id for r in alice.reviews().list("approved")] == ["r-0001"]

    assert not (bob.root / ".zcwt" / "reviews.json").exists()
    assert (server.coord_root / "reviews.json").is_file()


def test_repo_reads_coord_from_env(workdir, server, monkeypatch):
    repo = Repo.init(workdir / "repo", actor="alice")
    monkeypatch.setenv("ZCWT_COORD_REMOTE", server.url)
    remote_repo = Repo(repo.root, actor="alice")
    assert remote_repo.coord_remote is not None
    assert remote_repo.lock_asset("doc").owner == "alice"
    assert [item.asset for item in CoordRemote(server.url).locks()] == ["doc"]
    monkeypatch.delenv("ZCWT_COORD_REMOTE")
    local_repo = Repo(repo.root, actor="alice")
    assert local_repo.coord_remote is None
    assert local_repo.locks() == []  # 回到本地锁表（空）


def test_repo_coord_token_from_env(workdir, monkeypatch):
    srv = CasHttpServer(workdir / "auth", port=0, token="tok-9").start()
    try:
        repo = Repo.init(workdir / "repo", actor="alice")
        monkeypatch.setenv("ZCWT_CAS_TOKEN", "tok-9")
        authed = Repo(repo.root, actor="alice", coord=srv.url)
        assert authed.lock_asset("doc").owner == "alice"
        monkeypatch.setenv("ZCWT_CAS_TOKEN", "wrong")
        with pytest.raises(CoordError):
            Repo(repo.root, actor="alice", coord=srv.url).locks()
    finally:
        srv.stop()


# ---- CLI ----


def _run(*args: str, user: str | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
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


def test_cli_lock_and_review_with_coord(workdir, server):
    repo_dir = workdir / "repo"
    assert _run("init", str(repo_dir)).returncode == 0
    assert _run("-C", str(repo_dir), "member", "add", "bob", "--role", "maintainer", user="alice").returncode == 0

    r = _run("--coord", server.url, "-C", str(repo_dir), "lock", "acquire", "doc", "--reason", "编辑中", user="bob")
    assert r.returncode == 0, r.stderr
    assert "bob" in r.stdout

    r = _run("--coord", server.url, "-C", str(repo_dir), "lock", "list")
    assert r.returncode == 0 and "bob" in r.stdout and "编辑中" in r.stdout
    # 不带协调服务时看到的是本地锁表（空）
    r = _run("-C", str(repo_dir), "lock", "list")
    assert r.returncode == 0 and "没有锁" in r.stdout

    r = _run("--coord", server.url, "-C", str(repo_dir), "lock", "acquire", "doc", user="alice")
    assert r.returncode == 1 and "锁定" in r.stderr

    # 环境变量方式指定协调服务
    r = _run(
        "-C", str(repo_dir), "lock", "release", "doc", user="alice",
        env={"ZCWT_COORD_REMOTE": server.url},
    )
    assert r.returncode == 0, r.stderr

    r = _run("--coord", server.url, "-C", str(repo_dir), "review", "open", "--asset", "doc", "--title", "初审", user="bob")
    assert r.returncode == 0 and "r-0001" in r.stdout
    r = _run("--coord", server.url, "-C", str(repo_dir), "review", "comment", "r-0001", "看起来不错", user="bob")
    assert r.returncode == 0
    r = _run("--coord", server.url, "-C", str(repo_dir), "review", "decide", "r-0001", "--verdict", "approved", user="bob")
    assert r.returncode == 1 and "发起人" in r.stderr
    r = _run("--coord", server.url, "-C", str(repo_dir), "review", "decide", "r-0001", "--verdict", "approved", "--note", "ok", user="alice")
    assert r.returncode == 0, r.stderr
    r = _run("--coord", server.url, "-C", str(repo_dir), "review", "show", "r-0001")
    assert r.returncode == 0
    info = json.loads(r.stdout)
    assert info["status"] == "approved" and info["decided_by"] == "alice"
    assert len(info["comments"]) == 1
    r = _run("--coord", server.url, "-C", str(repo_dir), "review", "list", "--status", "open")
    assert r.returncode == 0 and "暂无审阅" in r.stdout

    assert not (Path(repo_dir) / ".zcwt" / "locks.json").exists()
    assert not (Path(repo_dir) / ".zcwt" / "reviews.json").exists()


def test_cli_coord_unreachable(workdir):
    repo_dir = workdir / "repo"
    assert _run("init", str(repo_dir)).returncode == 0
    r = _run("--coord", "http://127.0.0.1:1", "-C", str(repo_dir), "lock", "list")
    assert r.returncode == 1 and "无法连接协调服务" in r.stderr


# ---- 每用户登录令牌（令牌绑定操作者） ----


def _users_file(workdir: Path) -> tuple[UserStore, dict[str, str]]:
    store = UserStore(workdir / "coord-users.json")
    return store, {name: store.add(name) for name in ("alice", "bob", "carol", "dave")}


@pytest.fixture()
def personal(workdir):
    """带服务端成员策略 + 每用户令牌的协调服务（没有共享令牌）。"""
    members = workdir / "members.json"
    members.write_text(json.dumps(MEMBERS, ensure_ascii=False), encoding="utf-8")
    store, tokens = _users_file(workdir)
    srv = CasHttpServer(workdir / "remote-users", port=0, members=members, users=store).start()
    yield srv, tokens
    srv.stop()


def test_coord_auth_info_and_me(personal):
    srv, tokens = personal
    # /v1/auth 免鉴权，只说明鉴权模式
    status, body, _ = _raw(srv, "GET", "/v1/auth")
    assert status == 200
    auth = _err(body)
    assert auth["service"] == "zcwt-cas" and auth["version"]
    assert (auth["auth_required"], auth["token_required"], auth["user_tokens"]) == (True, False, True)
    # /v1/me：身份即令牌绑定的人，角色与权限来自服务端 members.json
    me = CoordRemote(srv.url, token=tokens["alice"]).me()
    assert (me["actor"], me["kind"], me["role"], me["single_user"]) == ("alice", "user", "owner", False)
    assert len(me["permissions"]) == 8 and "admin" in me["permissions"]
    me = CoordRemote(srv.url, token=tokens["dave"]).me()
    assert (me["actor"], me["role"], me["permissions"]) == ("dave", "viewer", ["read"])
    # 没带 / 带错令牌 → 401
    status, body, headers = _raw(srv, "GET", "/v1/me")
    assert status == 401 and _err(body)["error"] == "unauthorized"
    assert headers.get("WWW-Authenticate") == "Bearer"
    with pytest.raises(CoordError, match="401"):
        CoordRemote(srv.url).me()
    with pytest.raises(CoordError, match="401"):
        CoordRemote(srv.url, token=tokens["alice"] + "x").me()


def test_coord_user_tokens_bind_actor(personal):
    srv, tokens = personal
    alice = CoordRemote(srv.url, token=tokens["alice"])
    bob = CoordRemote(srv.url, token=tokens["bob"])
    carol = CoordRemote(srv.url, token=tokens["carol"])
    dave = CoordRemote(srv.url, token=tokens["dave"])

    lock = alice.acquire("doc", "alice", "编辑中")
    assert lock.owner == "alice"
    assert alice.me()["actor"] == "alice"

    # 令牌绑定操作者：带别人的 X-ZCWT-Actor → 403 actor_mismatch；与令牌一致则放行
    payload = json.dumps({"reason": ""}).encode("utf-8")
    status, body, _ = _raw(
        srv, "PUT", "/v1/locks/doc2", body=payload,
        headers={"Authorization": "Bearer " + tokens["alice"], ACTOR_HEADER: "bob"},
    )
    assert status == 403 and _err(body)["error"] == "actor_mismatch"
    assert "alice" in _err(body)["message"] and "bob" in _err(body)["message"]
    status, body, _ = _raw(
        srv, "PUT", "/v1/locks/doc2", body=payload,
        headers={"Authorization": "Bearer " + tokens["alice"], ACTOR_HEADER: "alice"},
    )
    assert status == 201 and _err(body)["owner"] == "alice"
    with pytest.raises(PermissionDenied, match="令牌绑定用户"):
        bob.acquire("doc3", "alice")

    # 权限仍按服务端成员策略：viewer 不能加锁、contributor 不能解别人的锁、maintainer 可以
    with pytest.raises(PermissionDenied):
        dave.acquire("doc3", "dave")
    with pytest.raises(PermissionDenied):
        bob.release("doc", "bob")
    assert carol.release("doc", "carol").owner == "alice"

    # 未登记的令牌与共享令牌（未配置）都被拒
    for bad in ("not-a-token", "shared-token"):
        with pytest.raises(CoordError, match="401"):
            CoordRemote(srv.url, token=bad).locks()

    # 个人令牌也能访问 CAS 端点（块读写）
    data = b"hello"
    digest = hashlib.sha256(data).hexdigest()
    status, body, _ = _raw(srv, "PUT", f"/v1/chunks/{digest}", body=data,
                           headers={"Authorization": "Bearer " + tokens["dave"]})
    assert status == 201
    status, body, _ = _raw(srv, "GET", f"/v1/chunks/{digest}",
                           headers={"Authorization": "Bearer " + tokens["dave"]})
    assert status == 200 and body == data

    # 审阅：发起人 / 评论人 / 结论人都取令牌主人；发起人不能自批
    review = alice.open_review("alice", "doc", title="初审")
    assert review.author == "alice"
    with pytest.raises(ReviewError, match="发起人"):
        alice.decide_review("alice", review.id, "approved")
    assert bob.comment_review("bob", review.id, "看过了").comments[0].author == "bob"
    decided = carol.decide_review("carol", review.id, "approved", "LGTM")
    assert decided.status == "approved" and decided.decided_by == "carol"


def test_coord_user_tokens_coexist_with_shared_token(workdir):
    members = workdir / "members.json"
    members.write_text(json.dumps(MEMBERS, ensure_ascii=False), encoding="utf-8")
    store, tokens = _users_file(workdir)
    srv = CasHttpServer(workdir / "both", port=0, token="tok-123", users=store, members=members).start()
    try:
        auth = CoordRemote(srv.url).auth_info()
        assert (auth["auth_required"], auth["token_required"], auth["user_tokens"]) == (True, True, True)
        # 共享令牌沿用旧规则：操作者取 X-ZCWT-Actor
        shared = CoordRemote(srv.url, token="tok-123")
        me = shared.me(actor="bob")
        assert (me["actor"], me["kind"], me["role"]) == ("bob", "shared", "contributor")
        assert shared.acquire("doc", "bob").owner == "bob"
        # 个人令牌绑定操作者
        personal = CoordRemote(srv.url, token=tokens["alice"])
        me = personal.me()
        assert (me["actor"], me["kind"], me["role"]) == ("alice", "user", "owner")
        with pytest.raises(PermissionDenied, match="令牌绑定用户"):
            personal.acquire("doc2", "bob")
        # 两种凭证看到同一份锁表
        assert [item.asset for item in personal.locks()] == ["doc"]
        # 无成员策略时按单用户模式：共享令牌无操作者也可用，权限为空
        plain = CasHttpServer(workdir / "plain", port=0, token="t", users=store).start()
        try:
            me = CoordRemote(plain.url, token="t").me()
            assert (me["actor"], me["kind"], me["single_user"]) == (None, "shared", True)
            assert len(me["permissions"]) == 0
            assert CoordRemote(plain.url, token="t").acquire("doc", "alice").owner == "alice"
        finally:
            plain.stop()
    finally:
        srv.stop()


def test_coord_users_file_auto_and_validation(workdir):
    # 缺省位置 <coord-root>/users.json 存在时自动启用每用户登录
    coord_root = workdir / "coord"
    store = UserStore(coord_root / "users.json")
    token = store.add("alice")
    srv = CasHttpServer(workdir / "auto", port=0, coord_root=coord_root).start()
    try:
        assert srv.user_tokens and srv.users_store is not None and srv.auth_required
        assert CoordRemote(srv.url).auth_info()["user_tokens"] is True
        assert CoordRemote(srv.url, token=token).me()["actor"] == "alice"
        assert CoordRemote(srv.url, token=token).acquire("doc", "alice").owner == "alice"
    finally:
        srv.stop()
    # 未配置任何凭证 → 不鉴权
    plain = CasHttpServer(workdir / "plain", port=0)
    assert plain.user_tokens is False and plain.auth_required is False
    # 显式 --users 指向不存在的文件 → ValueError；文件内容不合法 → UserStoreError
    with pytest.raises(ValueError):
        CasHttpServer(workdir / "x1", port=0, users=workdir / "nope.json")
    bad = workdir / "bad-users.json"
    bad.write_text('{"version": 1, "users": {"alice": {"hash": 1}}}', encoding="utf-8")
    with pytest.raises(UserStoreError):
        CasHttpServer(workdir / "x2", port=0, users=bad)


def test_cli_cas_serve_with_users(workdir):
    root = workdir / "served"
    coord_root = workdir / "shared-coord"
    members = workdir / "members.json"
    members.write_text(json.dumps(MEMBERS, ensure_ascii=False), encoding="utf-8")
    store, tokens = _users_file(workdir)
    repo_dir = workdir / "repo"
    assert _run("init", str(repo_dir)).returncode == 0
    assert _run("-C", str(repo_dir), "member", "add", "bob", "--role", "maintainer", user="alice").returncode == 0
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "zcwt.cli", "cas", "serve",
            "--root", str(root), "--port", "0",
            "--coord-root", str(coord_root), "--members", str(members),
            "--users", str(store.path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "ZCWT_CAS_TOKEN": ""},
        cwd=ROOT,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        match = re.search(r"http://127\.0\.0\.1:\d+", line)
        assert match, f"未从输出中解析到地址：{line!r}"
        assert "每用户登录（4 个用户" in line
        url = match.group(0)
        client = CoordRemote(url, token=tokens["alice"])
        deadline = time.time() + 5
        while True:
            try:
                client.locks()
                break
            except CoordError:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        # CLI：ZCWT_CAS_TOKEN 放个人令牌，ZCWT_USER 与令牌主人一致 → 操作者由令牌决定
        r = _run(
            "--coord", url, "-C", str(repo_dir), "lock", "acquire", "doc", "--reason", "编辑中",
            user="alice", env={"ZCWT_CAS_TOKEN": tokens["alice"]},
        )
        assert r.returncode == 0, r.stderr
        assert "已锁定 doc（alice）" in r.stdout
        # 令牌主人与 ZCWT_USER 不一致 → 403 actor_mismatch
        r = _run(
            "--coord", url, "-C", str(repo_dir), "lock", "acquire", "doc2",
            user="bob", env={"ZCWT_CAS_TOKEN": tokens["alice"]},
        )
        assert r.returncode == 1 and "令牌绑定用户" in r.stderr
        # 未配置共享令牌：旧客户端带共享令牌 → 401
        r = _run("--coord", url, "-C", str(repo_dir), "lock", "list", env={"ZCWT_CAS_TOKEN": "read"})
        assert r.returncode == 1 and "401" in r.stderr
        assert [item.owner for item in client.locks()] == ["alice"]
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
            proc.wait(timeout=5)


def test_cli_cas_serve_coord_root_and_members(workdir):
    root = workdir / "served"
    coord_root = workdir / "shared-coord"
    members = workdir / "members.json"
    members.write_text(json.dumps(MEMBERS, ensure_ascii=False), encoding="utf-8")
    proc = subprocess.Popen(
        [
            sys.executable, "-m", "zcwt.cli", "cas", "serve",
            "--root", str(root), "--port", "0",
            "--coord-root", str(coord_root), "--members", str(members),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src"), "ZCWT_CAS_TOKEN": ""},
        cwd=ROOT,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        match = re.search(r"http://127\.0\.0\.1:\d+", line)
        assert match, f"未从输出中解析到地址：{line!r}"
        assert "鉴权关闭" in line and "协调" in line
        url = match.group(0)
        client = CoordRemote(url)
        deadline = time.time() + 5
        while True:
            try:
                client.locks()
                break
            except CoordError:
                if time.time() > deadline:
                    raise
                time.sleep(0.05)
        assert client.acquire("doc", "alice", "编辑中").owner == "alice"
        assert (coord_root / "locks.json").is_file()
        # --members 生效：viewer 不能加锁，maintainer 可以解别人的锁
        with pytest.raises(PermissionDenied):
            client.acquire("other", "dave")
        assert client.release("doc", "carol").owner == "alice"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()
            proc.wait(timeout=5)
