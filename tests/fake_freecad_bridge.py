#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""测试用 FreeCAD 桥接替身：实现 extract / execute 协议，不依赖 FreeCAD。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from zcwt.drivers.cylinder import CylinderKernel  # noqa: E402


def main() -> int:
    raw = os.environ.get("ZCWT_BRIDGE_REQUEST") or (sys.argv[1] if len(sys.argv) > 1 else "")
    req_path = Path(raw)
    response_path = req_path.with_name("response.json")
    try:
        request = json.loads(req_path.read_text(encoding="utf-8"))
        action = request.get("action")
        if action == "extract":
            response = {
                "ok": True,
                "ir": {
                    "irVersion": "0.1",
                    "asset": {
                        "id": request.get("asset_id") or "bridge",
                        "name": "via-bridge",
                        "units": "mm",
                    },
                    "nodes": [
                        {
                            "id": "n1",
                            "op": "sketch.circle",
                            "inputs": [],
                            "params": {"center": [0, 0], "radius": 10},
                        },
                        {
                            "id": "n2",
                            "op": "feature.extrude",
                            "inputs": ["n1"],
                            "params": {"depth": 20, "direction": "+Z"},
                        },
                    ],
                    "output": "n2",
                },
            }
        elif action == "execute":
            doc = request["doc"]
            if (doc.get("asset") or {}).get("id") == "boom":
                raise ValueError("simulated failure")
            snapshot = CylinderKernel().execute(doc)
            response = {"ok": True, "result": json.loads(snapshot)}
        else:
            response = {"ok": False, "error": f"unknown action {action!r}"}
    except Exception as exc:
        response = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    response_path.write_text(json.dumps(response, ensure_ascii=False), encoding="utf-8")
    return 0 if response.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
