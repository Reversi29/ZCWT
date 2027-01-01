# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""迁移导入：把已有的普通目录或 Git 仓库导入为 ZCWT 仓库中的内容资产。

v0.1 规则：
- 扫描源目录（跳过 .git / .zcwt），按扩展名映射到内置类型（可用 type_map 覆盖）；
- 每个文件导入为一个内容资产，asset id 由相对路径派生（路径分隔符换成 __）；
- 全部文件写入工作区与 CAS 后合并为一个提交，提交信息即导入说明；
- 原仓库的提交历史不保留（需要保留历史时可逐文件重复导入）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from zcwt.core.repo import Repo, RepoError

SKIP_DIRS = frozenset({".git", ".zcwt", "__pycache__", "node_modules", ".venv", "venv"})

DEFAULT_TYPE_MAP: dict[str, str] = {
    ".md": "text",
    ".markdown": "text",
    ".txt": "text",
    ".rst": "text",
    ".tex": "text",
    ".json": "text",
    ".yaml": "text",
    ".yml": "text",
    ".toml": "text",
    ".xml": "text",
    ".html": "text",
    ".htm": "text",
    ".csv": "dataset",
    ".tsv": "dataset",
    ".jsonl": "dataset",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".svg": "image",
    ".bmp": "image",
    ".mp4": "video",
    ".mov": "video",
    ".mkv": "video",
    ".webm": "video",
    ".mp3": "audio",
    ".wav": "audio",
    ".flac": "audio",
    ".ogg": "audio",
    ".m4a": "audio",
}

DEFAULT_FALLBACK_TYPE = "binary"

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


class MigrationError(RuntimeError):
    """迁移导入失败。"""


@dataclass(frozen=True)
class ImportItem:
    source: str
    asset: str
    type: str
    content_hash: str
    sha: str = ""


def guess_type(relpath: str, type_map: dict[str, str] | None = None) -> str:
    mapping = dict(DEFAULT_TYPE_MAP)
    if type_map:
        mapping.update({k.lower(): v for k, v in type_map.items()})
    suffix = Path(relpath).suffix.lower()
    return mapping.get(suffix, DEFAULT_FALLBACK_TYPE)


def asset_id_for(relpath: str) -> str:
    """相对路径 → asset id：分隔符与非安全字符折叠为下划线，分隔符段用 __ 连接。"""
    parts = [p for p in Path(relpath).as_posix().split("/") if p not in ("", ".")]
    cleaned = [_SAFE_RE.sub("_", p).strip("._-") or "file" for p in parts]
    ident = "__".join(cleaned)
    if not ident or not ident[0].isalnum():
        ident = "a_" + ident
    return ident


def scan_tree(source: str | Path) -> list[Path]:
    """列出源目录下待导入的文件（相对路径排序，跳过忽略目录）。"""
    root = Path(source)
    if not root.is_dir():
        raise MigrationError(f"源目录不存在：{source}")
    out: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_DIRS for part in rel.parts):
            continue
        out.append(rel)
    return out


def import_tree(
    repo: Repo,
    source: str | Path,
    message: str,
    type_map: dict[str, str] | None = None,
    fallback_type: str = DEFAULT_FALLBACK_TYPE,
) -> list[ImportItem]:
    """把 source 目录导入为 repo 的内容资产（合并为一个提交）。"""
    root = Path(source)
    rels = scan_tree(root)
    if not rels:
        raise MigrationError(f"源目录没有可导入的文件：{source}")

    existing = set()
    assets_dir = repo.root / "assets"
    if assets_dir.is_dir():
        existing = {p.name for p in assets_dir.iterdir() if p.is_dir()}

    items: list[tuple[str, bytes, str]] = []
    used: set[str] = set()
    for rel in rels:
        asset = asset_id_for(rel.as_posix())
        if asset in used or asset in existing:
            base, n = asset, 2
            while f"{base}-{n}" in used or f"{base}-{n}" in existing:
                n += 1
            asset = f"{base}-{n}"
        used.add(asset)
        type_id = guess_type(rel.as_posix(), type_map)
        if type_id == DEFAULT_FALLBACK_TYPE and fallback_type != DEFAULT_FALLBACK_TYPE:
            type_id = fallback_type
        data = (root / rel).read_bytes()
        items.append((asset, data, type_id))

    infos = repo.commit_contents(items, message)
    return [
        ImportItem(
            source=rels[i].as_posix(),
            asset=infos[i].asset or "",
            type=infos[i].type or "",
            content_hash=infos[i].content_hash or "",
            sha=infos[i].sha,
        )
        for i in range(len(infos))
    ]
