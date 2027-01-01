# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 ZCWT
"""M7 SDK 插件化：facet 合并协议、entry points 插件发现与加载、CLI 内核/驱动列表。"""

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from zcwt.cli.main import main
from zcwt.core.kernels import KernelRegistryError, default_kernels, kernel_for
from zcwt.core.merge import MergeConflict, merge_asset
from zcwt.core.registry import RegistryError, TypeDescriptor, TypeRegistry, default_registry
from zcwt.core.repo import Repo
from zcwt.drivers import default_drivers
from zcwt.drivers.cylinder import CylinderKernel
from zcwt.facets.dataset import DatasetFacet
from zcwt.facets.structure import StructureFacet
from zcwt.facets.text import TextFacet
from zcwt.facets.timeline import TimelineFacet
from zcwt.sdk.driver import DriverError
from zcwt.sdk.facet import AutoMergeResult, FacetMerge, is_mergeable
from zcwt.sdk.plugins import (
    PLUGIN_GROUPS,
    PLUGINS_ENV,
    PluginError,
    load_entry_points,
    materialize,
    plugins_enabled,
)

ROOT = Path(__file__).resolve().parents[1]


# ---- entry point 打桩 ----


class _EP:
    """最小 entry point 替身：load() 返回对象，或抛出预设异常。"""

    def __init__(self, name, obj=None, error: Exception | None = None):
        self.name = name
        self._obj = obj
        self._error = error

    def load(self):
        if self._error is not None:
            raise self._error
        return self._obj


class _EPs:
    def __init__(self, groups: dict[str, list[_EP]]):
        self._groups = groups

    def select(self, *, group: str):
        return list(self._groups.get(group, []))


def _install(monkeypatch, groups: dict[str, list[_EP]]) -> None:
    import zcwt.sdk.plugins as plugins

    monkeypatch.setattr(plugins, "entry_points", lambda: _EPs(groups))


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """默认不加载本机真实插件、不读外部环境变量，测试自己声明 entry points。"""
    monkeypatch.delenv(PLUGINS_ENV, raising=False)
    _install(monkeypatch, {})


# ---- 插件示例对象 ----


class _DemoKernel:
    name = "demo.kernel.demo"
    source = "demo"

    def __init__(self, ops=("demo.op",)):
        self._ops = set(ops)

    def supports(self, op: str) -> bool:
        return op in self._ops

    def execute(self, doc: dict) -> bytes:  # pragma: no cover - 仅满足协议
        return b""


class _DemoDriver:
    id = "demo"
    mode = "recipe"

    def extract(self, path: str) -> dict:
        return {
            "irVersion": "0.1",
            "asset": {"id": "demo", "units": "mm"},
            "nodes": [{"id": "n1", "op": "demo.op", "inputs": [], "params": {}}],
            "output": "n1",
        }

    def diff(self, before: dict, after: dict) -> dict:
        return {"changes": []}


class _KVFacet:
    """key=value 行文本的语义面：声明了 merge + serialize，可参与 auto 合并。"""

    id = "kv"

    def extract(self, data: bytes):
        try:
            lines = [line for line in data.decode("utf-8").splitlines() if line.strip()]
        except UnicodeDecodeError:
            return None
        if not lines or not all("=" in line for line in lines):
            return None
        return dict(line.split("=", 1) for line in lines)

    def diff(self, before, after):
        return [
            {"kind": "kv.changed", "key": key}
            for key in sorted(set(before) | set(after))
            if before.get(key) != after.get(key)
        ]

    def merge(self, base: bytes, ours: bytes, theirs: bytes):
        models = [self.extract(data) for data in (base, ours, theirs)]
        if any(m is None for m in models):
            return FacetMerge(ok=False, conflicts=({"kind": "kv.base-missing"},))
        b, o, t = models
        merged: dict = {}
        conflicts: list = []
        for key in sorted(set(b) | set(o) | set(t)):
            bv, ov, tv = b.get(key), o.get(key), t.get(key)
            if ov == tv:
                value = ov
            elif ov == bv:
                value = tv
            elif tv == bv:
                value = ov
            else:
                conflicts.append({"kind": "kv.conflict", "key": key})
                continue
            if value is not None:
                merged[key] = value
        if conflicts:
            return FacetMerge(ok=False, conflicts=tuple(conflicts))
        return FacetMerge(ok=True, model=merged)

    def serialize(self, model) -> bytes:
        return "".join(f"{key}={value}\n" for key, value in sorted(model.items())).encode("utf-8")


KV_DOC = TypeDescriptor(id="kv-doc", parent="asset", mode="recipe", facets=("kv",), merge="auto")


# ---- 插件加载原语 ----


def test_plugin_groups():
    assert PLUGIN_GROUPS == ("zcwt.kernels", "zcwt.drivers", "zcwt.facets", "zcwt.types")


def test_plugins_enabled_default_and_false_values(monkeypatch):
    assert plugins_enabled() is True
    for value in ("0", "false", "FALSE", "no", "off", " off "):
        monkeypatch.setenv(PLUGINS_ENV, value)
        assert plugins_enabled() is False, value
    for value in ("1", "true", "yes", ""):
        monkeypatch.setenv(PLUGINS_ENV, value)
        assert plugins_enabled() is True, value


def test_materialize_factory_and_instance():
    instance = _DemoKernel()
    assert materialize(instance) is instance
    assert isinstance(materialize(_DemoKernel), _DemoKernel)
    assert materialize(lambda: instance) is instance


def test_load_entry_points_returns_name_and_object(monkeypatch):
    kernel = _DemoKernel()
    _install(monkeypatch, {"zcwt.kernels": [_EP("demo", kernel)], "zcwt.drivers": [_EP("d", _DemoDriver())]})
    loaded = load_entry_points("zcwt.kernels")
    assert loaded == [("demo", kernel)]
    assert [name for name, _ in load_entry_points("zcwt.drivers")] == ["d"]
    assert load_entry_points("zcwt.facets") == []


def test_load_entry_points_wraps_load_error(monkeypatch):
    _install(monkeypatch, {"zcwt.kernels": [_EP("broken", error=ImportError("no module"))]})
    with pytest.raises(PluginError) as excinfo:
        load_entry_points("zcwt.kernels")
    assert "zcwt.kernels:broken" in str(excinfo.value)
    assert "no module" in str(excinfo.value)


def test_load_entry_points_legacy_interface(monkeypatch):
    """旧版 importlib.metadata 没有 select()，走 eps.get(group) 回退。"""

    class _Legacy:
        def get(self, group, default=None):
            return [_EP("legacy", "obj")] if group == "zcwt.kernels" else default or []

    import zcwt.sdk.plugins as plugins

    monkeypatch.setattr(plugins, "entry_points", lambda: _Legacy())
    assert load_entry_points("zcwt.kernels") == [("legacy", "obj")]
    assert load_entry_points("zcwt.drivers") == []


def test_plugins_disabled_skips_loading(monkeypatch):
    called: list[str] = []

    class _Boom:
        name = "boom"

        def load(self):
            called.append(self.name)
            raise AssertionError("不应加载")

    _install(monkeypatch, {"zcwt.kernels": [_Boom()]})
    monkeypatch.setenv(PLUGINS_ENV, "0")
    assert load_entry_points("zcwt.kernels") == []
    assert called == []


# ---- facet 合并协议 ----


def test_is_mergeable():
    assert is_mergeable(TextFacet()) and is_mergeable(DatasetFacet()) and is_mergeable(TimelineFacet())
    assert not is_mergeable(StructureFacet())
    assert not is_mergeable(object())


def test_text_facet_merge_serialize_roundtrip():
    facet = TextFacet()
    result = facet.merge(b"a\nb\nc\n", b"a\nB\nc\n", b"a\nb\nC\n")
    assert isinstance(result, FacetMerge) and result.ok
    assert result.model == "a\nB\nC\n"
    data = facet.serialize(result.model)
    assert data == b"a\nB\nC\n"
    assert facet.extract(data) == result.model


def test_text_facet_merge_conflict():
    result = TextFacet().merge(b"a\nb\nc\n", b"a\nB1\nc\n", b"a\nB2\nc\n")
    assert not result.ok and result.model is None
    assert result.conflicts[0]["kind"] == "text.conflict"


def test_text_facet_merge_invalid_utf8():
    result = TextFacet().merge(b"\xff\xfe", b"a", b"b")
    assert not result.ok
    assert result.conflicts[0]["kind"] == "text.invalid"


def test_dataset_facet_merge_serialize_roundtrip():
    facet = DatasetFacet()
    base = b"id,name\n1,a\n2,b\n3,c\n"
    result = facet.merge(base, b"id,name\n1,a\n2,b\n3,c\n4,d\n", b"id,name\n1,a\n2,B\n3,c\n")
    assert result.ok
    data = facet.serialize(result.model)
    assert data == b"id,name\n1,a\n2,B\n3,c\n4,d\n"
    assert facet.extract(data) == result.model


def test_dataset_facet_merge_base_missing():
    result = DatasetFacet().merge(b"", b"id,name\n1,a\n", b"id,name\n1,b\n")
    assert not result.ok
    assert result.conflicts[0]["kind"] == "dataset.base-missing"


def _tl(ours_duration: int, theirs_duration: int) -> tuple[bytes, bytes, bytes]:
    base = {"tracks": [{"name": "V1", "clips": [{"id": "c1", "start": 0, "duration": 5, "source": "a.mov"}]}]}
    ours = {"tracks": [{"name": "V1", "clips": [{"id": "c1", "start": 0, "duration": ours_duration, "source": "a.mov"}]}]}
    theirs = {
        "tracks": [
            {
                "name": "V1",
                "clips": [
                    {"id": "c1", "start": 0, "duration": 5, "source": "a.mov"},
                    {"id": "c2", "start": 5, "duration": theirs_duration, "source": "b.mov"},
                ],
            }
        ]
    }
    dump = lambda doc: (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")  # noqa: E731
    return dump(base), dump(ours), dump(theirs)


def test_timeline_facet_merge_serialize_roundtrip():
    facet = TimelineFacet()
    result = facet.merge(*_tl(8, 4))
    assert result.ok
    clips = {c["id"]: c for t in result.model["tracks"] for c in t["clips"]}
    assert clips["c1"]["duration"] == 8 and clips["c2"]["duration"] == 4
    data = facet.serialize(result.model)
    assert facet.extract(data) == result.model


def test_timeline_facet_merge_base_missing():
    result = TimelineFacet().merge(b"not json", b"{}", b"{}")
    assert not result.ok
    assert result.conflicts[0]["kind"] == "timeline.base-missing"


def test_registry_mergeable_facets():
    reg = default_registry()
    assert reg.mergeable_facets("text") == ("text",)
    assert reg.mergeable_facets("paper") == ("text",)  # structure / citation 未声明 merge
    assert reg.mergeable_facets("dataset") == ("dataset",)
    assert reg.mergeable_facets("time-based") == ("timeline",)
    assert reg.mergeable_facets("image") == ()
    assert reg.mergeable_facets("asset") == ()


def test_registry_merge_auto_text_clean():
    reg = default_registry()
    result = reg.merge_auto("text", b"a\nb\nc\n", b"a\nB\nc\n", b"a\nb\nC\n")
    assert isinstance(result, AutoMergeResult)
    assert (result.facet, result.ok, result.data, result.conflicts) == ("text", True, b"a\nB\nC\n", ())


def test_registry_merge_auto_text_conflict():
    result = default_registry().merge_auto("text", b"a\nb\n", b"a\nB1\n", b"a\nB2\n")
    assert result is not None and not result.ok and result.data is None
    assert result.facet == "text"
    assert result.conflicts[0]["kind"] == "text.conflict"


def test_registry_merge_auto_without_mergeable_facet_returns_none():
    assert default_registry().merge_auto("image", b"x", b"y", b"z") is None
    assert default_registry().merge_auto("asset", b"x", b"y", b"z") is None


def test_registry_merge_auto_skips_facet_returning_none():
    class _SkipFacet:
        id = "skip"

        def extract(self, data):
            return None

        def diff(self, before, after):
            return None

        def merge(self, base, ours, theirs):
            return None

        def serialize(self, model):
            return b""

    reg = TypeRegistry()
    reg.register_facet(_SkipFacet())
    reg.register_facet(TextFacet())
    reg.register_type(TypeDescriptor(id="asset", mode="snapshot", merge="manual", identity=("contentHash",)))
    reg.register_type(TypeDescriptor(id="doc", parent="asset", mode="recipe", facets=("skip", "text"), merge="auto"))
    assert reg.mergeable_facets("doc") == ("skip", "text")
    result = reg.merge_auto("doc", b"a\nb\nc\n", b"a\nB\nc\n", b"a\nb\nC\n")
    assert result is not None and result.ok and result.facet == "text"
    assert result.data == b"a\nB\nC\n"


def test_registry_merge_auto_uses_plugin_facet():
    reg = TypeRegistry()
    reg.register_facet(_KVFacet())
    reg.register_type(TypeDescriptor(id="asset", mode="snapshot", merge="manual", identity=("contentHash",)))
    reg.register_type(KV_DOC)
    assert reg.mergeable_facets("kv-doc") == ("kv",)
    result = reg.merge_auto("kv-doc", b"a=1\nb=2\nc=3\n", b"a=1\nb=20\nc=3\n", b"a=1\nb=2\nc=30\n")
    assert result is not None and result.ok and result.facet == "kv"
    assert result.data == b"a=1\nb=20\nc=30\n"
    conflict = reg.merge_auto("kv-doc", b"a=1\n", b"a=2\n", b"a=3\n")
    assert conflict is not None and not conflict.ok and conflict.conflicts[0]["kind"] == "kv.conflict"


# ---- entry point 插件：内核 / 驱动 / facet / 类型 ----


def test_plugin_kernel_instance_registered(monkeypatch):
    kernel = _DemoKernel()
    _install(monkeypatch, {"zcwt.kernels": [_EP("demo", kernel)]})
    reg = default_kernels()
    assert reg.ids() == ("cylinder", "freecad", "demo")
    assert reg.create("demo") is kernel
    assert reg.entries()[-1].source == "demo"
    assert kernel_for(None).name == CylinderKernel.name  # 默认内核不受影响


def test_plugin_kernel_factory_materialized_once(monkeypatch):
    """工厂（类 / 函数）在加载插件时调用一次，之后 create 返回同一实例。"""
    calls: list[int] = []

    def factory():
        calls.append(1)
        return _DemoKernel()

    _install(monkeypatch, {"zcwt.kernels": [_EP("demo", factory)]})
    reg = default_kernels()
    assert len(calls) == 1
    first, second = reg.create("demo"), reg.create("demo")
    assert isinstance(first, _DemoKernel) and first is second


def test_plugin_kernel_selected_by_source(monkeypatch):
    kernel = _DemoKernel()
    _install(monkeypatch, {"zcwt.kernels": [_EP("demo", kernel)]})
    recipe = {
        "irVersion": "0.1",
        "asset": {"id": "a", "units": "mm"},
        "nodes": [{"id": "n1", "op": "demo.op", "inputs": [], "params": {}, "meta": {"source": "demo"}}],
        "output": "n1",
    }
    assert kernel_for(recipe) is kernel


def test_plugin_kernel_invalid_raises(monkeypatch):
    _install(monkeypatch, {"zcwt.kernels": [_EP("bad", object())]})
    with pytest.raises(KernelRegistryError) as excinfo:
        default_kernels()
    assert "zcwt.kernels:bad" in str(excinfo.value)


def test_plugin_kernel_duplicate_id_raises(monkeypatch):
    _install(monkeypatch, {"zcwt.kernels": [_EP("cylinder", _DemoKernel())]})
    with pytest.raises(KernelRegistryError) as excinfo:
        default_kernels()
    assert "内核已注册" in str(excinfo.value)


def test_plugin_kernel_load_error_raises_plugin_error(monkeypatch):
    _install(monkeypatch, {"zcwt.kernels": [_EP("broken", error=RuntimeError("boom"))]})
    with pytest.raises(PluginError):
        default_kernels()


def test_plugin_driver_instance_registered(monkeypatch):
    driver = _DemoDriver()
    _install(monkeypatch, {"zcwt.drivers": [_EP("demo", driver)]})
    reg = default_drivers()
    assert reg.ids() == ["cylinder", "demo", "freecad"]
    assert reg.get("demo") is driver


def test_plugin_driver_factory_returns_instance(monkeypatch):
    class _FactoryDriver(_DemoDriver):
        id = "factory-demo"

        def __init__(self):
            self.id = "factory-demo"

    _install(monkeypatch, {"zcwt.drivers": [_EP("factory-demo", lambda: _FactoryDriver())]})
    reg = default_drivers()
    assert "factory-demo" in reg.ids()
    assert isinstance(reg.get("factory-demo"), _FactoryDriver)


def test_plugin_driver_invalid_raises(monkeypatch):
    _install(monkeypatch, {"zcwt.drivers": [_EP("bad", object())]})
    with pytest.raises(DriverError) as excinfo:
        default_drivers()
    assert "zcwt.drivers:bad" in str(excinfo.value)


def test_plugin_driver_duplicate_id_raises(monkeypatch):
    """两个插件产出同一驱动 id（含与内置 cylinder 撞名）都报重复。"""
    _install(monkeypatch, {"zcwt.drivers": [_EP("a", _DemoDriver()), _EP("b", _DemoDriver())]})
    with pytest.raises(ValueError) as excinfo:
        default_drivers()
    assert "驱动 id 重复：demo" in str(excinfo.value)

    class _CylinderClone(_DemoDriver):
        id = "cylinder"

    _install(monkeypatch, {"zcwt.drivers": [_EP("clone", _CylinderClone())]})
    with pytest.raises(ValueError) as excinfo:
        default_drivers()
    assert "驱动 id 重复：cylinder" in str(excinfo.value)


def test_plugin_facet_registered(monkeypatch):
    facet = _KVFacet()
    _install(monkeypatch, {"zcwt.facets": [_EP("kv", facet)]})
    reg = default_registry()
    assert reg.facet("kv") is facet
    assert "kv" in reg.facets()


def test_plugin_facet_invalid_raises(monkeypatch):
    _install(monkeypatch, {"zcwt.facets": [_EP("bad", object())]})
    with pytest.raises(RegistryError) as excinfo:
        default_registry()
    assert "zcwt.facets:bad" in str(excinfo.value)


def test_plugin_facet_duplicate_id_raises(monkeypatch):
    _install(monkeypatch, {"zcwt.facets": [_EP("dup", TextFacet())]})
    with pytest.raises(RegistryError) as excinfo:
        default_registry()
    assert "facet 重复注册" in str(excinfo.value)


def test_plugin_type_single_and_iterable(monkeypatch):
    _install(
        monkeypatch,
        {
            "zcwt.facets": [_EP("kv", _KVFacet())],
            "zcwt.types": [
                _EP("kv-doc", KV_DOC),
                _EP("pair", (TypeDescriptor(id="kv-child", parent="kv-doc"), TypeDescriptor(id="kv-child2", parent="kv-doc"))),
            ],
        },
    )
    reg = default_registry()
    assert reg.get("kv-doc").facets == ("kv",)
    assert reg.chain("kv-child") == ("kv-child", "kv-doc", "asset")
    assert reg.effective_facets("kv-child2") == ("kv",)
    assert reg.effective_merge("kv-child") == "auto"


def test_plugin_type_order_is_respected(monkeypatch):
    """可迭代对象按给定顺序注册：子类型排在父类型前面会因父类型不存在而失败。"""
    _install(
        monkeypatch,
        {
            "zcwt.facets": [_EP("kv", _KVFacet())],
            "zcwt.types": [_EP("reversed", (TypeDescriptor(id="kv-child", parent="kv-doc"), KV_DOC))],
        },
    )
    with pytest.raises(RegistryError) as excinfo:
        default_registry()
    assert "父类型不存在" in str(excinfo.value)


def test_plugin_type_invalid_raises(monkeypatch):
    _install(monkeypatch, {"zcwt.types": [_EP("bad", "not-a-descriptor")]})
    with pytest.raises(RegistryError) as excinfo:
        default_registry()
    assert "zcwt.types:bad" in str(excinfo.value)


def test_plugin_type_duplicate_raises(monkeypatch):
    _install(monkeypatch, {"zcwt.types": [_EP("dup", TypeDescriptor(id="text", parent="asset"))]})
    with pytest.raises(RegistryError) as excinfo:
        default_registry()
    assert "类型重复注册" in str(excinfo.value)


def test_plugins_disabled_ignores_all_groups(monkeypatch):
    _install(
        monkeypatch,
        {
            "zcwt.kernels": [_EP("demo", _DemoKernel())],
            "zcwt.drivers": [_EP("demo", _DemoDriver())],
            "zcwt.facets": [_EP("kv", _KVFacet())],
            "zcwt.types": [_EP("kv-doc", KV_DOC)],
        },
    )
    monkeypatch.setenv(PLUGINS_ENV, "0")
    assert default_kernels().ids() == ("cylinder", "freecad")
    assert default_drivers().ids() == ["cylinder", "freecad"]
    reg = default_registry()
    assert "kv" not in reg.facets() and "kv-doc" not in reg.types()


# ---- 仓库层：插件 facet 驱动的 auto 合并 ----


def test_repo_merge_auto_uses_plugin_facet(monkeypatch, workdir):
    _install(monkeypatch, {"zcwt.facets": [_EP("kv", _KVFacet())], "zcwt.types": [_EP("kv-doc", KV_DOC)]})
    repo = Repo.init(workdir / "repo", actor="alice")
    repo.commit_content("settings", b"a=1\nb=2\nc=3\n", "kv-doc", "base")
    subprocess.run(["git", "-C", str(repo.root), "checkout", "-q", "-b", "theirs"], check=True)
    repo.commit_content("settings", b"a=1\nb=2\nc=30\n", "kv-doc", "theirs")
    subprocess.run(["git", "-C", str(repo.root), "checkout", "-q", "-"], check=True)
    repo.commit_content("settings", b"a=1\nb=20\nc=3\n", "kv-doc", "ours")

    outcome = merge_asset(repo, "settings", "theirs", "合并")
    assert outcome.strategy == "kv"
    assert repo.read_snapshot("settings") == b"a=1\nb=20\nc=30\n"

    # 同一 key 两侧改成不同值 → 冲突且不提交
    repo.commit_content("settings", b"a=1\nb=2\n", "kv-doc", "base2")
    subprocess.run(["git", "-C", str(repo.root), "checkout", "-q", "-b", "theirs2"], check=True)
    repo.commit_content("settings", b"a=1\nb=3\n", "kv-doc", "theirs2")
    subprocess.run(["git", "-C", str(repo.root), "checkout", "-q", "-"], check=True)
    repo.commit_content("settings", b"a=1\nb=4\n", "kv-doc", "ours2")
    with pytest.raises(MergeConflict) as excinfo:
        merge_asset(repo, "settings", "theirs2", "合并")
    assert excinfo.value.conflicts[0]["kind"] == "kv.conflict"


# ---- CLI ----


def _run(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    merged = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "ZCWT_PLUGINS": "0"}
    merged.pop("ZCWT_KERNEL", None)
    merged.update(env or {})
    return subprocess.run(
        [sys.executable, "-m", "zcwt.cli", *args],
        capture_output=True,
        text=True,
        env=merged,
        cwd=ROOT,
    )


def test_cli_kernels_lists_builtins():
    proc = _run("kernels")
    assert proc.returncode == 0, proc.stderr
    assert "cylinder" in proc.stdout and "source=-" in proc.stdout
    assert "freecad" in proc.stdout and "source=freecad" in proc.stdout


def test_cli_drivers_lists_builtins():
    proc = _run("drivers")
    assert proc.returncode == 0, proc.stderr
    assert "cylinder" in proc.stdout and "mode=recipe" in proc.stdout and "CylinderDriver" in proc.stdout
    assert "freecad" in proc.stdout and "FreeCADDriver" in proc.stdout


def test_cli_extract_unknown_driver_lists_available(workdir):
    path = workdir / "model.txt"
    path.write_text("hello", encoding="utf-8")
    proc = _run("extract", str(path), "--driver", "nope")
    assert proc.returncode == 1
    assert "未知驱动：nope" in proc.stderr
    assert "cylinder" in proc.stderr and "freecad" in proc.stderr


def test_cli_plugin_error_returns_one(monkeypatch, capsys):
    _install(monkeypatch, {"zcwt.kernels": [_EP("broken", error=RuntimeError("boom"))]})
    rc = main(["kernels"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "加载插件 zcwt.kernels:broken 失败" in captured.err


def _write_plugin_package(root: Path) -> None:
    """在临时目录写一个可被 importlib.metadata 发现的插件包（模块 + dist-info/entry_points.txt）。"""
    (root / "demo_plugin.py").write_text(
        '''
class DemoKernel:
    name = "demo.kernel.demo"
    source = "demo"

    def supports(self, op):
        return op == "demo.op"

    def execute(self, doc):
        raise NotImplementedError


class DemoDriver:
    id = "demo"
    mode = "recipe"

    def extract(self, path):
        return {
            "irVersion": "0.1",
            "asset": {"id": "demo", "units": "mm"},
            "nodes": [{"id": "n1", "op": "demo.op", "inputs": [], "params": {}}],
            "output": "n1",
        }

    def diff(self, before, after):
        return {"changes": []}


kernel = DemoKernel()
driver = DemoDriver()
''',
        encoding="utf-8",
    )
    dist = root / "demo_plugin-0.1.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: demo-plugin\nVersion: 0.1\n", encoding="utf-8")
    (dist / "entry_points.txt").write_text(
        "[zcwt.kernels]\n"
        "demo-kernel = demo_plugin:kernel\n"
        "\n"
        "[zcwt.drivers]\n"
        "demo = demo_plugin:DemoDriver\n",
        encoding="utf-8",
    )


def test_cli_discovers_installed_plugin_package(workdir):
    _write_plugin_package(workdir)
    env = {"ZCWT_PLUGINS": "1", "PYTHONPATH": f"{workdir}{os.pathsep}{ROOT / 'src'}"}

    kernels = _run("kernels", env=env)
    assert kernels.returncode == 0, kernels.stderr
    assert "demo-kernel" in kernels.stdout and "source=demo" in kernels.stdout
    assert "cylinder" in kernels.stdout

    drivers = _run("drivers", env=env)
    assert drivers.returncode == 0, drivers.stderr
    assert "demo" in drivers.stdout and "DemoDriver" in drivers.stdout

    model = workdir / "model.txt"
    model.write_text("hello", encoding="utf-8")
    extracted = _run("extract", str(model), "--driver", "demo", env=env)
    assert extracted.returncode == 0, extracted.stderr
    ir = json.loads(extracted.stdout)
    assert ir["nodes"][0]["op"] == "demo.op"

    # ZCWT_PLUGINS=0 时不加载插件：kernels 不列 demo-kernel，extract 找不到 demo 驱动
    disabled_env = {**env, "ZCWT_PLUGINS": "0"}
    disabled = _run("kernels", env=disabled_env)
    assert disabled.returncode == 0 and "demo-kernel" not in disabled.stdout
    missing = _run("extract", str(model), "--driver", "demo", env=disabled_env)
    assert missing.returncode == 1 and "未知驱动：demo" in missing.stderr


def test_cli_plugin_driver_extract_roundtrip_in_process(monkeypatch, capsys, workdir):
    """进程内验证 CLI extract 走 default_drivers() 的插件驱动。"""
    _install(monkeypatch, {"zcwt.drivers": [_EP("demo", _DemoDriver())]})
    path = workdir / "model.txt"
    path.write_text("hello", encoding="utf-8")
    assert main(["extract", str(path), "--driver", "demo"]) == 0
    ir = json.loads(capsys.readouterr().out)
    assert ir["nodes"][0]["op"] == "demo.op"


# ---- 打包入口 ----


def test_pyproject_scripts_entry_point():
    with (ROOT / "pyproject.toml").open("rb") as fh:
        data = tomllib.load(fh)
    assert data["project"]["scripts"] == {"zcwt": "zcwt.cli.main:main"}
    from zcwt.cli import main as cli_main

    assert callable(cli_main.main)
