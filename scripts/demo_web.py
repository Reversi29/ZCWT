#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""仓库浏览服务演示：只读 JSON API、单页网页、日志 / diff / 校验 / 下载、锁与审阅。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from zcwt.core.repo import Repo  # noqa: E402
from zcwt.core.web import RepoWebServer  # noqa: E402
from zcwt.drivers.cylinder import CylinderDriver, CylinderKernel  # noqa: E402


def _get(url: str, raw: bool = False):
    with urllib.request.urlopen(url, timeout=5) as resp:
        body = resp.read()
        return resp.status, (body if raw else json.loads(body.decode("utf-8")))


def main() -> None:
    base = Path(tempfile.mkdtemp(prefix="zcwt-demo-web-"))
    try:
        repo = Repo.init(base / "repo", actor="alice")
        driver = CylinderDriver()
        kernel = CylinderKernel()
        native = base / "cyl.json"
        native.write_text(json.dumps({"radius": 10, "height": 20}), encoding="utf-8")
        repo.commit_asset("cyl-001", driver.extract(str(native)), kernel, "feat: 初始圆柱 r=10")
        native.write_text(json.dumps({"radius": 12, "height": 20}), encoding="utf-8")
        repo.commit_asset("cyl-001", driver.extract(str(native)), kernel, "feat: 半径 10 → 12")
        repo.commit_content("paper-001", "# 标题\n\n正文。\n".encode("utf-8"), "text", "feat: 论文初稿")
        repo.lock_asset("cyl-001", "改半径")
        repo.reviews().open("alice", "cyl-001", "HEAD~1", "HEAD", "初审")

        server = RepoWebServer(repo.root, port=0).start()
        try:
            print(f"浏览服务：{server.url}")
            status, html = _get(server.url + "/", raw=True)
            print(f"网页：HTTP {status}，{len(html)} 字节")

            status, info = _get(server.url + "/api/repo")
            print(f"概况：仓库 {info['repo']}  分支 {info['branch']}  HEAD {info['head'][:12]}  资产 {info['assets']}")

            status, data = _get(server.url + "/api/assets")
            for item in data["assets"]:
                kind = item["kind"] if item["kind"] == "recipe" else item["type"]
                print(f"  资产 {item['id']:<12} {kind:<8} {item['size']} 字节")

            status, log = _get(server.url + "/api/assets/cyl-001/log")
            print("日志：", [c["message"] for c in log["commits"]])

            status, diff = _get(server.url + "/api/assets/cyl-001/diff")
            d = diff["diff"]
            print(f"diff：{diff['from'][:8]} → {diff['to']}  策略 {d.get('strategy', 'ir')}  共 {d['summary']['total']} 项")
            for change in d["changes"]:
                print("   ", json.dumps(change, ensure_ascii=False))

            status, verify = _get(server.url + "/api/assets/cyl-001/verify")
            print(f"校验 cyl-001：ok={verify['ok']}  重放={verify['rebuild_hash'][:23]}…")
            status, verify = _get(server.url + "/api/assets/paper-001/verify")
            print(f"校验 paper-001：ok={verify['ok']}  快照={verify['stored_hash'][:23]}…")

            status, content = _get(server.url + "/api/assets/paper-001/content", raw=True)
            print("下载 paper-001：", content.decode("utf-8").replace("\n", "⏎"))

            status, locks = _get(server.url + "/api/locks")
            print("锁：", [(item["asset"], item["owner"], item["reason"]) for item in locks["locks"]])
            status, reviews = _get(server.url + "/api/reviews")
            print("审阅：", [(item["id"], item["asset"], item["status"]) for item in reviews["reviews"]])
        finally:
            server.stop()
        print("演示完成。")
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    main()
