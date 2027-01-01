# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""zcwt 命令行。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from zcwt import __version__
from zcwt.ir.validate import validate_document


def _cmd_ir_validate(path: str) -> int:
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"error: 无法读取 {path}：{exc}", file=sys.stderr)
        return 2
    errors = validate_document(doc)
    if errors:
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
        return 1
    print(f"ok: {path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zcwt", description="ZCWT 命令行")
    parser.add_argument("--version", action="version", version=f"zcwt {__version__}")
    sub = parser.add_subparsers(dest="command")

    ir = sub.add_parser("ir", help="配方 IR 工具")
    ir_sub = ir.add_subparsers(dest="ir_command")
    validate = ir_sub.add_parser("validate", help="校验一份 IR 文档")
    validate.add_argument("file", help="IR 文档路径（JSON）")
    validate.set_defaults(func=lambda args: _cmd_ir_validate(args.file))

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if func is None:
        parser.print_help()
        return 0
    return int(func(args))
