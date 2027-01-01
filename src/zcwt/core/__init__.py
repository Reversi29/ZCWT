# SPDX-License-Identifier: AGPL-3.0-or-later
# SPDX-FileCopyrightText: 2026 ZCWT
"""平台核心对象。类型体系只是挂在 Asset 上的策略集合。"""

from zcwt.core.asset import Asset, AssetMeta
from zcwt.core.cas import BlobRef, CasStore
from zcwt.core.cas_http import CasHttpServer, HttpCasRemote
from zcwt.core.kernels import KernelRegistry, KernelRegistryError, default_kernels, kernel_for
from zcwt.core.merge import MergeConflict, MergeError, MergeOutcome, merge_asset
from zcwt.core.registry import RegistryError, TypeDescriptor, TypeRegistry, default_registry
from zcwt.core.replay import ReplayResult, rebuild_hash, replay
from zcwt.core.repo import CommitInfo, Repo, RepoError, VerifyResult
from zcwt.core.sync import (
    CasRemote,
    FetchResult,
    GcStats,
    PullResult,
    PushResult,
    SyncError,
    TransferStats,
    fetch,
    gc,
    pull,
    push,
)

__all__ = [
    "Asset",
    "AssetMeta",
    "BlobRef",
    "CasHttpServer",
    "CasRemote",
    "CasStore",
    "CommitInfo",
    "FetchResult",
    "GcStats",
    "HttpCasRemote",
    "KernelRegistry",
    "KernelRegistryError",
    "MergeConflict",
    "MergeError",
    "MergeOutcome",
    "PullResult",
    "PushResult",
    "RegistryError",
    "Repo",
    "RepoError",
    "ReplayResult",
    "SyncError",
    "TransferStats",
    "TypeDescriptor",
    "TypeRegistry",
    "VerifyResult",
    "default_kernels",
    "fetch",
    "gc",
    "default_registry",
    "kernel_for",
    "merge_asset",
    "pull",
    "push",
    "rebuild_hash",
    "replay",
]
