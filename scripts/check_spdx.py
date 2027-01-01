# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""检查源文件的 SPDX 许可证标识。

用法：python3 scripts/check_spdx.py

规则：
- 只检查需要标识的文件（.py / .sh / .ts / .rs / .js / .mjs）。
- 期望许可证按路径前缀映射：
    src/zcwt/core/ -> AGPL-3.0-or-later
    src/zcwt/      -> Apache-2.0（sdk / cli / ir 及根 __init__）
    scripts/       -> Apache-2.0
    tests/         -> Apache-2.0
- 文件前 10 行内必须出现 SPDX-License-Identifier 与 SPDX-FileCopyrightText。
- 退出码 0 通过，1 存在违规。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

CHECKED_SUFFIXES = {".py", ".sh", ".ts", ".rs", ".js", ".mjs"}
HEADER_LINES = 10

RULES: list[tuple[str, str]] = [
    ("src/zcwt/core/", "AGPL-3.0-or-later"),
    ("src/zcwt/", "Apache-2.0"),
    ("scripts/", "Apache-2.0"),
    ("tests/", "Apache-2.0"),
]


def expected_license(rel_path: str) -> str | None:
    """按路径前缀返回期望的许可证；返回 None 表示不检查。"""
    for prefix, lic in RULES:
        if rel_path.startswith(prefix):
            return lic
    return None


def candidate_files(root: Path) -> list[str]:
    """列出仓库内未被忽略的文件（含未跟踪文件，便于提交前检查）。"""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            check=True,
        ).stdout.decode("utf-8")
        return [p for p in out.split("\0") if p]
    except (OSError, subprocess.CalledProcessError):
        return [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]


def check(root: Path) -> list[str]:
    problems: list[str] = []
    for rel in sorted(candidate_files(root)):
        path = root / rel
        if path.suffix not in CHECKED_SUFFIXES or not path.is_file():
            continue
        exp = expected_license(rel)
        if exp is None:
            continue
        try:
            head = path.read_text(encoding="utf-8").splitlines()[:HEADER_LINES]
        except UnicodeDecodeError:
            continue
        lic_line = next((line for line in head if "SPDX-License-Identifier:" in line), None)
        if lic_line is None:
            problems.append(f"{rel}: 缺少 SPDX-License-Identifier（期望 {exp}）")
            continue
        actual = lic_line.split("SPDX-License-Identifier:", 1)[1].strip()
        if actual != exp:
            problems.append(f"{rel}: 许可证为 {actual}，期望 {exp}")
        if not any("SPDX-FileCopyrightText:" in line for line in head):
            problems.append(f"{rel}: 缺少 SPDX-FileCopyrightText")
    return problems


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    problems = check(root)
    if problems:
        print("SPDX 检查失败：", file=sys.stderr)
        for item in problems:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print("SPDX 检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
