# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""每用户访问令牌：UserStore（.zcwt/users.json）的读写、摘要、热重载与 zcwt user 子命令。"""

import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from zcwt.core.repo import Repo
from zcwt.core.users import (
    HASH_PREFIX,
    USERS_FILE,
    UserStore,
    UserStoreError,
    generate_token,
    hash_token,
    valid_name,
)

ROOT = Path(__file__).resolve().parents[1]


def _run(*args: str, user: str | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    if user is not None:
        env["ZCWT_USER"] = user
    else:
        env.pop("ZCWT_USER", None)
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
    )


def _printed_token(stdout: str) -> str:
    for line in stdout.splitlines():
        if line.startswith("令牌（只显示一次"):
            return line.split("：", 1)[1].strip()
    raise AssertionError(f"输出里没有令牌：{stdout!r}")


@pytest.fixture()
def store(workdir):
    return UserStore(workdir / "users.json")


def test_helpers(store, workdir):
    assert valid_name("alice") and valid_name("张三")
    assert not valid_name("") and not valid_name("a" * 129) and not valid_name("a\nb")
    token = generate_token()
    assert token.startswith("zcwt_") and len(token) > 24
    assert generate_token() != token
    assert hash_token(token).startswith(HASH_PREFIX) and len(hash_token(token)) == len(HASH_PREFIX) + 64
    assert store.path == store.path.parent / USERS_FILE
    assert UserStore.default(workdir).path == workdir / ".zcwt" / "users.json"


def test_empty_store(store):
    assert not store.has_users()
    assert store.names() == []
    assert store.resolve("zcwt_whatever") is None
    assert store.resolve("") is None
    assert store.error is None
    assert not store.path.exists()


def test_add_and_resolve(store):
    token = store.add("alice")
    assert token.startswith("zcwt_")
    assert store.has_users() and store.names() == ["alice"]
    assert store.resolve(token) == "alice"
    assert store.resolve(token + "x") is None
    assert store.resolve("zcwt_wrong") is None
    # 文件里只有摘要（无令牌明文），权限仅属主可读写
    raw = store.path.read_text(encoding="utf-8")
    assert token not in raw
    data = json.loads(raw)
    assert data["version"] == 1
    assert data["users"]["alice"]["hash"] == hash_token(token)
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    # 多用户：各自令牌互不通用、名字按字母排序
    bob = store.add("bob", "b" * 16)
    assert store.resolve(bob) == "bob" and store.resolve(token) == "alice"
    assert store.names() == ["alice", "bob"]
    # 摘要不泄露原始令牌
    assert "b" * 16 not in store.path.read_text(encoding="utf-8")


def test_add_rejects_bad_input(store):
    store.add("alice", "a" * 16)
    with pytest.raises(UserStoreError):
        store.add("alice", "b" * 16)  # 重名
    with pytest.raises(UserStoreError):
        store.add("bob", "short")  # 太短
    with pytest.raises(UserStoreError):
        store.add("bob", "a" * 16)  # 与 alice 相同
    with pytest.raises(UserStoreError):
        store.add("bob", "has space in token")
    with pytest.raises(UserStoreError):
        store.add("bob", "中文令牌令牌令牌令牌")  # 非可见 ASCII
    for bad in ("", " ", "a" * 129, "a\nb", " alice"):
        with pytest.raises(UserStoreError):
            store.add(bad, "c" * 16)
    assert store.names() == ["alice"]
    assert store.resolve("a" * 16) == "alice"


def test_rotate_and_remove(store):
    old = store.add("alice")
    new = store.rotate("alice")
    assert new != old
    assert store.resolve(old) is None and store.resolve(new) == "alice"
    fixed = store.rotate("alice", "z" * 20)
    assert fixed == "z" * 20 and store.resolve(fixed) == "alice"
    with pytest.raises(UserStoreError):
        store.rotate("nobody")
    game = store.add("bob")
    with pytest.raises(UserStoreError):
        store.rotate("bob", fixed)  # 不能轮换成别人的令牌
    assert store.resolve(game) == "bob"
    store.remove("alice")
    assert store.names() == ["bob"] and store.resolve(fixed) is None
    with pytest.raises(UserStoreError):
        store.remove("alice")
    assert store.resolve(game) == "bob"


def test_reloads_after_file_change(store):
    other = UserStore(store.path)
    token = other.add("alice")
    assert store.resolve(token) == "alice"  # 另一个实例改文件后，旧实例按 mtime 重载
    time.sleep(0.01)
    other.rotate("alice", "q" * 18)
    assert store.resolve(token) is None and store.resolve("q" * 18) == "alice"
    time.sleep(0.01)
    other.remove("alice")
    assert store.names() == []
    time.sleep(0.01)
    later = store.add("bob")
    assert other.resolve(later) == "bob"


def test_malformed_file_keeps_last_good(store):
    token = store.add("alice")
    time.sleep(0.01)
    store.path.write_text("{not json", encoding="utf-8")
    assert store.error and "无法读取" in store.error
    assert store.resolve(token) == "alice"  # 保留上次成功加载的快照
    time.sleep(0.01)
    store.path.write_text(json.dumps({"version": 1, "users": {"bob": {"hash": "md5:xx"}}}), encoding="utf-8")
    assert store.error is not None and "摘要不合法" in (store.error or "")
    time.sleep(0.01)
    store.path.write_text(json.dumps({"version": 1, "users": {"bob": {"hash": hash_token("b" * 16)}}}), encoding="utf-8")
    assert store.error is None
    assert store.resolve("b" * 16) == "bob"
    assert store.resolve(token) is None


def test_cli_user_commands(workdir):
    repo = Repo.init(workdir / "repo", actor="alice")

    # 空列表
    r = _run("-C", str(repo.root), "user", "list")
    assert r.returncode == 0 and "还没有用户令牌" in r.stdout

    # 添加用户：令牌只打印一次，落盘的是摘要
    r = _run("-C", str(repo.root), "user", "add", "zoe")
    assert r.returncode == 0, r.stderr
    token = _printed_token(r.stdout)
    assert token.startswith("zcwt_")
    assert "已添加用户 zoe" in r.stdout
    store = UserStore.default(repo.root)
    assert store.resolve(token) == "zoe"
    assert token not in store.path.read_text(encoding="utf-8")

    # 单用户模式下列表显示「单用户模式」
    r = _run("-C", str(repo.root), "user", "list")
    assert r.returncode == 0 and "zoe" in r.stdout and "单用户模式" in r.stdout

    # 重名 → 报错退出
    r = _run("-C", str(repo.root), "user", "add", "zoe")
    assert r.returncode == 1 and "error:" in r.stderr and "已存在" in r.stderr

    # 指定令牌 + 同时登记成员角色（alice 成为 owner，bob 为 maintainer）
    r = _run("-C", str(repo.root), "user", "add", "bob", "--token", "b" * 16, "--role", "maintainer", user="alice")
    assert r.returncode == 0, r.stderr
    assert "已登记成员 bob → maintainer" in r.stdout
    assert store.resolve("b" * 16) == "bob"
    assert repo.policy.role_of("bob") == "maintainer" and repo.policy.role_of("alice") == "owner"

    # 已有 members.json 时，未指定角色的新用户提示按 viewer 处理
    r = _run("-C", str(repo.root), "user", "add", "carol")
    assert r.returncode == 0 and "按 viewer（只读）处理" in r.stdout
    assert store.resolve(_printed_token(r.stdout)) == "carol"

    # 列表显示角色
    r = _run("-C", str(repo.root), "user", "list")
    assert r.returncode == 0 and "maintainer" in r.stdout and "未登记（只读）" in r.stdout

    # 轮换：旧令牌立即失效
    r = _run("-C", str(repo.root), "user", "rotate", "bob", "--token", "c" * 16)
    assert r.returncode == 0, r.stderr
    assert store.resolve("b" * 16) is None and store.resolve("c" * 16) == "bob"

    # 移除后令牌失效；重复移除报错
    r = _run("-C", str(repo.root), "user", "remove", "carol")
    assert r.returncode == 0 and "carol" not in store.names()
    r = _run("-C", str(repo.root), "user", "remove", "carol")
    assert r.returncode == 1 and "用户不存在" in r.stderr

    # 令牌文件在 .zcwt/ 下，不入库
    status = subprocess.run(
        ["git", "-C", str(repo.root), "status", "--porcelain"], capture_output=True, text=True
    ).stdout
    assert USERS_FILE not in status.split() and ".zcwt" not in status

    # 令牌文件被改坏时 CLI 报错而不是静默
    store.path.write_text("{broken", encoding="utf-8")
    r = _run("-C", str(repo.root), "user", "list")
    assert r.returncode == 1 and "无法读取用户令牌文件" in r.stderr
