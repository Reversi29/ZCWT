#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""仓库服务演示：读（JSON API、单页网页、日志 / diff / 校验 / 下载 / 预览、锁、审阅与离线队列视图）与
写（每用户登录令牌绑定操作者、RBAC、加锁 / 解锁、提交内容与配方、发起审阅、评论、结论、合并）。"""

from __future__ import annotations

import http.client
import json
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.request
import zlib
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from zcwt.core.cas_http import CasHttpServer  # noqa: E402
from zcwt.core.coord import OfflineQueue  # noqa: E402
from zcwt.core.repo import Repo  # noqa: E402
from zcwt.core.users import UserStore  # noqa: E402
from zcwt.core.web import RepoWebServer  # noqa: E402
from zcwt.drivers.cylinder import (  # noqa: E402
    CylinderDriver,
    CylinderKernel,
    box_ir,
    chamfered_box_ir,
    chamfered_cylinder_ir,
    cylinder_ir,
    filleted_box_ir,
    filleted_cylinder_ir,
    intersect_ir,
    plate_ir,
    shaft_ir,
    sphere_ir,
    stepped_box_ir,
    torus_ir,
    tube_ir,
)

READ_TOKEN = "read"  # 共享只读令牌（给只读脚本用）
WRITE_TOKEN = "write"  # 共享写令牌（兼容旧方式）


def _get(url: str, token: str | None = None, raw: bool = False):
    req = urllib.request.Request(url)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=5) as resp:
        body = resp.read()
        return resp.status, (body if raw else json.loads(body.decode("utf-8")))


def _call(server, method: str, path: str, payload: dict | None = None, data: bytes | None = None,
          token: str | None = None, actor: str | None = None):
    """写请求：带令牌，可选带 X-ZCWT-Actor；返回 (状态码, JSON)。"""
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if actor is not None:
        headers["X-ZCWT-Actor"] = actor
    body = data
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, (json.loads(raw.decode("utf-8")) if raw else None)
    finally:
        conn.close()


def _git(root, *args: str) -> None:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip())


def _last_author(root) -> str:
    proc = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%an"], capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else "?"


def _png(width: int, height: int) -> bytes:
    """纯 Python 生成一张纯色 RGB PNG（演示图片预览用，不依赖图像库）。"""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes((47, 111, 235)) * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _pdf(text: str) -> bytes:
    """纯 Python 生成单页 PDF（Helvetica 18pt 一行文字；演示 PDF 内嵌预览用，不依赖 PDF 库）。"""
    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET\n".encode("latin-1", "replace")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 420 842]"
        b" /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _head(server, path: str, token: str | None = None) -> tuple[int, dict[str, str]]:
    """HEAD 请求：返回 (状态码, 响应头小写字典)。"""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=5)
    try:
        conn.request("HEAD", path, headers=headers)
        resp = conn.getresponse()
        resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}
    finally:
        conn.close()


def main() -> None:
    base = Path(tempfile.mkdtemp(prefix="zcwt-demo-web-"))
    try:
        repo = Repo.init(base / "repo", actor="alice")
        (repo.root / "members.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "members": {"alice": "owner", "bob": "maintainer", "carol": "contributor", "dave": "viewer"},
                }
            ),
            encoding="utf-8",
        )
        # 每用户登录令牌（.zcwt/users.json）：每人一枚，令牌绑定操作者；明文只在这里出现
        store = UserStore.default(repo.root)
        tokens = {name: store.add(name) for name in ("alice", "bob", "carol", "dave")}

        driver = CylinderDriver()
        kernel = CylinderKernel()
        native = base / "cyl.json"
        native.write_text(json.dumps({"radius": 10, "height": 20}), encoding="utf-8")
        repo.commit_asset("cyl-001", driver.extract(str(native)), kernel, "feat: 初始圆柱 r=10")
        native.write_text(json.dumps({"radius": 12, "height": 20}), encoding="utf-8")
        repo.commit_asset("cyl-001", driver.extract(str(native)), kernel, "feat: 半径 10 → 12")
        repo.commit_content("paper-001", "# 标题\n\n正文。\n".encode("utf-8"), "text", "feat: 论文初稿")
        repo.commit_content("img-001", _png(8, 8), "image", "feat: 示意图")
        repo.commit_content("pdf-001", _pdf("ZCWT PDF preview"), "binary", "feat: 说明书")
        repo.commit_asset("box-001", box_ir(40, 24, 16, asset_id="box-001"), kernel, "feat: 长方体 w=40 h=24 d=16")
        repo.commit_asset("sphere-001", sphere_ir(10), kernel, "feat: 球体 r=10（圆 + 旋转）")
        repo.commit_asset("torus-001", torus_ir(20, 5), kernel, "feat: 圆环 R=20 r=5（偏心圆 + 旋转）")
        repo.commit_asset("tube-001", tube_ir(10, 6, 20), kernel, "feat: 圆管 R=10 r=6 h=20（矩形 + 旋转）")
        repo.commit_asset("shaft-001", shaft_ir(10, 20, 5, 10), kernel, "feat: 阶梯轴 r1=10 h1=20 + r2=5 h2=10（并）")
        repo.commit_asset("block-001", stepped_box_ir(30, 20, 10, 16, 12, 8), kernel, "feat: 阶梯块 30×20×10 + 16×12×8（并）")
        repo.commit_asset("plate-001", plate_ir(30, 30, 5, 6), kernel, "feat: 带孔平板 30×30×5 孔 r=6（差）")
        repo.commit_asset("chamfer-001", chamfered_cylinder_ir(10, 20, 2), kernel, "feat: 倒角圆柱 r=10 h=20 c=2（倒角）")
        repo.commit_asset("cbox-001", chamfered_box_ir(40, 24, 16, 3), kernel, "feat: 倒角长方体 40×24×16 c=3（倒角）")
        repo.commit_asset(
            "inter-001", intersect_ir(cylinder_ir(10, 20), box_ir(30, 16, 12)), kernel, "feat: 圆柱 ∩ 长方体 → 内切圆柱（交）"
        )
        repo.commit_asset("fillet-001", filleted_cylinder_ir(10, 20, 2), kernel, "feat: 圆角圆柱 r=10 h=20 f=2（圆角）")
        repo.commit_asset("fbox-001", filleted_box_ir(40, 24, 16, 3), kernel, "feat: 圆角长方体 40×24×16 f=3（圆角）")

        # 在 topic 分支上改论文并新增一个资产，在 master 上改同一篇论文的另一处，稍后经 API 三路合并
        _git(repo.root, "checkout", "-b", "topic")
        Repo(repo.root, actor="alice").commit_content("paper-001", "# 标题\n\n正文。\n\n附录。\n".encode("utf-8"), "text", "docs: 补附录")
        Repo(repo.root, actor="alice").commit_content("paper-002", "# 附录\n\n补充材料。\n".encode("utf-8"), "text", "feat: 附录")
        _git(repo.root, "checkout", "master")
        repo.commit_content("paper-001", "# 新标题\n\n正文。\n".encode("utf-8"), "text", "docs: 改标题")

        server = RepoWebServer(
            repo.root, port=0, users=store, token=READ_TOKEN, write_token=WRITE_TOKEN, actor="alice"
        ).start()
        try:
            print(f"仓库服务：{server.url}")
            status, html = _get(server.url + "/", raw=True)
            print(f"网页：HTTP {status}，{len(html)} 字节")

            status, auth = _get(server.url + "/api/auth")
            print(f"鉴权模式：需要令牌={auth['auth_required']}  每用户登录={auth['user_tokens']}"
                  f"  共享读令牌={auth['token_required']}")

            status, info = _get(server.url + "/api/repo", token=READ_TOKEN)
            print(f"概况：仓库 {info['repo']}  分支 {info['branch']}  HEAD {info['head'][:12]}  资产 {info['assets']}")

            status, data = _get(server.url + "/api/assets", token=READ_TOKEN)
            for item in data["assets"]:
                kind = item["kind"] if item["kind"] == "recipe" else item["type"]
                print(f"  资产 {item['id']:<12} {kind:<8} {item['size']} 字节")

            status, log = _get(server.url + "/api/assets/cyl-001/log", token=READ_TOKEN)

            # 资产列表：搜索（q 按 id 子串）与分页（limit / offset），kind 过滤
            status, page = _get(server.url + "/api/assets?q=paper&limit=1&offset=0", token=READ_TOKEN)
            print(f"搜索 q=paper（每页 1 条）：total={page['total']}  offset={page['offset']}  "
                  f"has_more={page['has_more']}  本页 {[item['id'] for item in page['assets']]}")
            status, page = _get(server.url + "/api/assets?kind=recipe", token=READ_TOKEN)
            print(f"过滤 kind=recipe：total={page['total']}  {[item['id'] for item in page['assets']]}")
            status, page = _get(server.url + "/api/assets?q=p&limit=1&offset=1", token=READ_TOKEN)
            print(f"搜索 q=p（每页 1 条，第 2 页）：total={page['total']}  "
                  f"本页 {[item['id'] for item in page['assets']]}")
            print("日志：", [c["message"] for c in log["commits"]])

            status, diff = _get(server.url + "/api/assets/cyl-001/diff", token=READ_TOKEN)
            d = diff["diff"]
            print(f"diff：{diff['from'][:8]} → {diff['to']}  策略 {d.get('strategy', 'ir')}  共 {d['summary']['total']} 项")
            for change in d["changes"]:
                print("   ", json.dumps(change, ensure_ascii=False))

            status, verify = _get(server.url + "/api/assets/cyl-001/verify", token=READ_TOKEN)
            print(f"校验 cyl-001：ok={verify['ok']}  重放={verify['rebuild_hash'][:23]}…")
            status, verify = _get(server.url + "/api/assets/paper-001/verify", token=READ_TOKEN)
            print(f"校验 paper-001：ok={verify['ok']}  快照={verify['stored_hash'][:23]}…")

            status, content = _get(server.url + "/api/assets/paper-001/content", token=READ_TOKEN, raw=True)
            print("下载 paper-001：", content.decode("utf-8").replace("\n", "⏎"))

            # 预览：文本取前 max 字节（截断标注），图片给出 preview 提示，内联下载按魔数识别 MIME
            status, preview = _get(server.url + "/api/assets/paper-001/preview?max=5", token=READ_TOKEN)
            print(f"预览 paper-001（max=5）：preview={preview['preview']}  size={preview['size']}  "
                  f"truncated={preview['truncated']}  text={preview['text']!r}")
            status, preview = _get(server.url + "/api/assets/img-001/preview", token=READ_TOKEN)
            print(f"预览 img-001：preview={preview['preview']}  type={preview['type']}  size={preview['size']}  "
                  f"text={preview['text']}")
            status, preview = _get(server.url + "/api/assets/cyl-001/preview", token=READ_TOKEN)
            print(f"预览 cyl-001：kind={preview['kind']}  preview={preview['preview']}  size={preview['size']}")
            status, preview = _get(server.url + "/api/assets/pdf-001/preview", token=READ_TOKEN)
            print(f"预览 pdf-001：preview={preview['preview']}  type={preview['type']}  size={preview['size']}  "
                  f"text={preview['text']}")
            status, preview = _get(server.url + "/api/assets/box-001/preview", token=READ_TOKEN)
            print(f"预览 box-001：kind={preview['kind']}  preview={preview['preview']}  size={preview['size']}"
                  "（长方体模型由网页按配方绘制）")
            for asset in ("sphere-001", "torus-001", "tube-001"):
                status, preview = _get(server.url + f"/api/assets/{asset}/preview", token=READ_TOKEN)
                status, verify = _get(server.url + f"/api/assets/{asset}/verify", token=READ_TOKEN)
                print(f"预览 {asset}：kind={preview['kind']}  preview={preview['preview']}  "
                      f"校验 ok={verify['ok']}  重放={verify['rebuild_hash'][:23]}…（回转体模型由网页按配方绘制）")
            for asset in ("shaft-001", "block-001", "plate-001", "chamfer-001", "cbox-001", "inter-001", "fillet-001", "fbox-001"):
                status, preview = _get(server.url + f"/api/assets/{asset}/preview", token=READ_TOKEN)
                status, verify = _get(server.url + f"/api/assets/{asset}/verify", token=READ_TOKEN)
                print(f"预览 {asset}：kind={preview['kind']}  preview={preview['preview']}  "
                      f"校验 ok={verify['ok']}  重放={verify['rebuild_hash'][:23]}…（多特征模型由网页按配方绘制）")
            status, headers = _head(server, "/api/assets/img-001/content?inline=1", token=READ_TOKEN)
            print(f"内联 img-001：HTTP {status}  Content-Type={headers.get('content-type')}  "
                  f"Disposition={headers.get('content-disposition')}  CSP={headers.get('content-security-policy')}")
            status, headers = _head(server, "/api/assets/pdf-001/content?inline=1", token=READ_TOKEN)
            print(f"内联 pdf-001：HTTP {status}  Content-Type={headers.get('content-type')}  "
                  f"Disposition={headers.get('content-disposition')}  CSP={headers.get('content-security-policy')}")
            status, headers = _head(server, "/api/assets/paper-001/content?inline=1", token=READ_TOKEN)
            print(f"内联 paper-001：HTTP {status}  Content-Type={headers.get('content-type')}  "
                  f"Disposition={headers.get('content-disposition')}（文本不内联）")

            status, types = _get(server.url + "/api/types", token=READ_TOKEN)
            print("类型：", [f"{t['id']}({t['mode']}/{t['merge']})" for t in types["types"]])

            print("— 每用户登录（Bearer <个人令牌>；身份由令牌决定）—")
            for name in ("alice", "bob", "carol", "dave"):
                status, me = _get(server.url + "/api/me", token=tokens[name])
                print(f"  {name:<6} 角色 {me['role']:<12} 可写={me['can_write']}  权限 {len(me['permissions'])} 项")

            # 共享只读令牌不能写
            status, err = _call(server, "POST", "/api/reviews", {"asset": "paper-001"}, token=READ_TOKEN)
            print(f"用共享只读令牌发起审阅：HTTP {status} {err['error']}")

            # 加锁：alice 的个人令牌，不带操作者头，锁持有人就是 alice
            status, data = _call(server, "PUT", "/api/locks/cyl-001", {"reason": "写第三章"}, token=tokens["alice"])
            print(f"alice 加锁 cyl-001：HTTP {status}  持有人 {data['lock']['owner']}  原因 {data['lock']['reason']}")
            status, data = _get(server.url + "/api/locks/cyl-001", token=READ_TOKEN)
            print(f"查锁：HTTP {status}  {data['source']}  {data['lock']['owner']} · {data['lock']['reason']}")
            status, err = _call(server, "PUT", "/api/locks/cyl-001", {"reason": "抢锁"}, token=tokens["carol"])
            print(f"carol 再锁 cyl-001：HTTP {status} {err['error']}（{err['message']}）")
            # 令牌与操作者绑定：alice 的令牌带 X-ZCWT-Actor: bob 会被拒绝
            status, err = _call(server, "PUT", "/api/locks/cyl-002", {}, token=tokens["alice"], actor="bob")
            print(f"alice 的令牌冒充 bob：HTTP {status} {err['error']}（{err['message']}）")

            # 提交内容（viewer 无权；contributor 的 carol 可以，作者记为 carol）
            status, err = _call(server, "POST", "/api/assets/paper-003/content?type=text", data=b"x", token=tokens["dave"])
            print(f"dave（viewer）提交内容：HTTP {status} {err['error']}")
            status, data = _call(server, "POST", f"/api/assets/paper-003/content?type=text&message={quote('feat: 第三篇')}",
                                 data="# 第三篇\n".encode("utf-8"), token=tokens["carol"])
            print(f"carol 提交内容 paper-003：HTTP {status}  → {data['commit']['sha'][:10]}  {data['size']} 字节"
                  f"  作者 {_last_author(repo.root)}")

            # 提交配方（alice）
            status, data = _call(server, "POST", "/api/assets/cyl-002/recipe",
                                 {"recipe": cylinder_ir(10, 20, asset_id="cyl-002"), "message": "feat: 新圆柱"},
                                 token=tokens["alice"])
            print(f"alice 提交配方 cyl-002：HTTP {status}  → {data['commit']['sha'][:10]}  重放 {data['rebuild_hash'][:23]}…")

            # 审阅：alice 发起 → 自己不能批 → bob 评论 → bob 批准
            status, data = _call(server, "POST", "/api/reviews",
                                 {"asset": "paper-003", "from": "HEAD~1", "to": "HEAD", "title": "第三篇审阅"},
                                 token=tokens["alice"])
            rid = data["review"]["id"]
            print(f"alice 发起审阅：HTTP {status}  {rid}  {data['review']['status']}  发起人 {data['review']['author']}")
            status, err = _call(server, "POST", f"/api/reviews/{rid}/decisions", {"verdict": "approved"}, token=tokens["alice"])
            print(f"发起人自己批准：HTTP {status} {err['error']}（{err['message']}）")
            status, data = _call(server, "POST", f"/api/reviews/{rid}/comments", {"body": "没问题"}, token=tokens["bob"])
            print(f"bob 评论：HTTP {status}  评论 {len(data['review']['comments'])} 条  "
                  f"评论人 {data['review']['comments'][0]['author']}")
            status, data = _call(server, "POST", f"/api/reviews/{rid}/decisions",
                                 {"verdict": "approved", "note": "通过"}, token=tokens["bob"])
            print(f"bob 批准：HTTP {status}  {data['review']['status']}  结论人 {data['review']['decided_by']}")

            # 合并 topic → master（文本行级三路合并）
            status, data = _call(server, "POST", "/api/assets/paper-001/merge", {"theirs": "topic", "message": "合并 topic"},
                                 token=tokens["alice"])
            if status != 200:
                print(f"合并 topic 到 master：HTTP {status}  {data}")
            else:
                print(f"合并 topic 到 master：HTTP {status}  merged={data['merged']}  策略 {data['strategy']}"
                      f"  提交 {data['commit']['sha'][:10] if data['commit'] else None}")
                status, content = _get(server.url + "/api/assets/paper-001/content", token=READ_TOKEN, raw=True)
                print("合并后 paper-001：", content.decode("utf-8").replace("\n", "⏎"))

            # 解锁（alice 自己的锁）
            status, data = _call(server, "DELETE", "/api/locks/cyl-001", token=tokens["alice"])
            print(f"alice 解锁 cyl-001：HTTP {status}  原持有人 {data['lock']['owner']}")

            status, locks = _get(server.url + "/api/locks", token=READ_TOKEN)
            print("锁：", [(item["asset"], item["owner"], item["reason"]) for item in locks["locks"]])
            status, reviews = _get(server.url + "/api/reviews", token=READ_TOKEN)
            print("审阅：", [(item["id"], item["asset"], item["status"], item["decided_by"]) for item in reviews["reviews"]])

            # 离线队列只读视图：模拟本机 CLI 在协调服务不可达时入队的两条写操作
            local = OfflineQueue(repo.root / ".zcwt" / "coord-queue.json")
            local.enqueue("lock.acquire", "alice", {"asset": "paper-001", "reason": "离线加锁"})
            local.enqueue("review.open", "bob", {"asset": "paper-001", "from": "HEAD~1", "to": "HEAD", "title": "离线审阅"})
            status, queue = _get(server.url + "/api/queue", token=READ_TOKEN)
            print(f"离线队列：HTTP {status}  待重放 {queue['pending']}  失败 {queue['failed']}  "
                  f"{[(item['id'], item['action'], item['summary']) for item in queue['entries']]}")
            print(f"  （{queue['path']}；重放在仓库所在机器上执行 zcwt coord flush）")

            # 网页端重放：另起一个配置了协调服务的仓库服务（同一仓库）；alice 用自己的个人令牌重放自己的条目，
            # bob 的条目（他人的）保持待重放
            coord = CasHttpServer(base / "coord", port=0).start()
            replay = RepoWebServer(
                repo.root, port=0, coord=coord.url, users=store, token=READ_TOKEN, write_token=WRITE_TOKEN, actor="alice"
            ).start()
            try:
                status, data = _call(replay, "POST", "/api/queue/flush", {"dry_run": True}, token=tokens["alice"])
                print(f"alice 试运行重放：HTTP {status}  将重放 {[item['id'] for item in data['items']]}  "
                      f"未重放（他人的条目或无权限）{data['deferred']}")
                status, data = _call(replay, "POST", "/api/queue/flush", {}, token=tokens["alice"])
                print(f"alice 重放我的条目：HTTP {status}  成功 {data['ok']}  已生效 {data['skipped']}  失败 {data['failed']}  "
                      f"仍待处理 {data['pending']}  未重放（他人的条目或无权限）{data['deferred']}")
                for item in data["items"]:
                    print(f"  {item['id']} · {item['action']} → {item['outcome']}  {item['detail']}")
                status, queue = _get(replay.url + "/api/queue", token=READ_TOKEN)
                print(f"重放后队列：待重放 {queue['pending']}  "
                      f"{[(item['id'], item['actor'], item['action']) for item in queue['entries']]}")
            finally:
                replay.stop()
                coord.stop()
        finally:
            server.stop()
        print("演示完成。")
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    main()
