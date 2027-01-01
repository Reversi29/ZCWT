# 插件与扩展（M7）

> 状态：v0.1 · 2027-01-01

ZCWT 的扩展点不靠修改核心代码，而是通过 Python 的 **entry points** 发布插件包：
装上插件包，内核、驱动、facet、类型就会出现在对应注册表里。

## 1. 扩展点

| entry point 组 | 扩展的东西 | 对象 | 注册到 |
| --- | --- | --- | --- |
| `zcwt.kernels` | 重放内核（`Kernel`：`supports` / `execute`） | 内核实例或无参工厂 | `default_kernels()` |
| `zcwt.drivers` | 文件类型驱动（`Driver`：`id` / `mode` / `extract` / `diff`） | 驱动实例或无参工厂 | `default_drivers()` |
| `zcwt.facets` | 语义面（`Facet`：`id` / `extract` / `diff`，可选 `merge` / `serialize`） | facet 实例或无参工厂 | `default_registry()` |
| `zcwt.types` | 类型描述符（`TypeDescriptor`） | 一个描述符，或描述符的可迭代对象（list / tuple） | `default_registry()` |

加载入口在 `src/zcwt/sdk/plugins.py`（Apache-2.0）：`PLUGIN_GROUPS`、`load_entry_points(group)`、
`materialize(obj)`、`plugins_enabled()`、`PluginError`。

## 2. 发布插件包

在插件包自己的 `pyproject.toml` 里声明 entry points，名称就是插件 id（`zcwt.types` 例外，类型 id 以描述符自身 `id` 为准）：

```toml
[project]
name = "zcwt-demo-plugin"
version = "0.1.0"
dependencies = ["zcwt"]

[project.entry-points."zcwt.kernels"]
demo-kernel = "demo_plugin:kernel"          # 实例
# 也可以指向无参工厂：demo-kernel = "demo_plugin:DemoKernel"

[project.entry-points."zcwt.drivers"]
demo = "demo_plugin:DemoDriver"

[project.entry-points."zcwt.facets"]
kv = "demo_plugin:kv_facet"

[project.entry-points."zcwt.types"]
kv-doc = "demo_plugin:KV_DOC"
```

`pip install -e .`（或把包与 `*.dist-info/entry_points.txt` 放进 `PYTHONPATH`）之后即生效，无需重新配置。

## 3. 对象约定

- **实例或无参工厂**：`materialize(obj)` 遇到可调用对象（类、函数、lambda）就调用一次；实例直接使用。
  因此 `demo-kernel = "demo_plugin:DemoKernel"`（类）与 `= "demo_plugin:kernel"`（实例）等价。
- **物化时机**：加载插件时调用一次，之后同一进程内所有 `default_*()` 重建都复用该结果。
- **校验不通过直接报错，不静默跳过**：

| 组 | 校验 | 失败时异常 |
| --- | --- | --- |
| 任意 | `ep.load()` 抛错 | `PluginError`（消息含 `组:名称` 与原始异常） |
| `zcwt.kernels` | `supports` / `execute` 均可调用；id 非空且不与内置重名 | `KernelRegistryError` |
| `zcwt.drivers` | `extract` / `diff` 均可调用；`mode ∈ recipe/hybrid/snapshot`；id 不与内置重名 | `DriverError` / `ValueError` |
| `zcwt.facets` | `extract` / `diff` 均可调用；`id` 匹配 `^[a-z][a-z0-9-]*$` 且不重名 | `RegistryError` |
| `zcwt.types` | 每个元素都是 `TypeDescriptor`；`parent` 已注册、`facets` 已注册、继承无环 | `RegistryError` |

- **注册顺序**：先内置，后插件（`zcwt.facets` 先于 `zcwt.types`，所以类型可以引用插件 facet）。
  `zcwt.types` 的可迭代对象按给定顺序注册，子类型必须排在父类型之后。
- **内核来源标记**：插件内核若带 `source` 属性（如 `source = "blender"`），节点 `meta.source` 命中时会自动选中它，
  参与内核选择优先级（见 `drivers.md`）。`zcwt kernels` 的输出里显示为 `source=<值>`。
- **驱动列表**：`zcwt extract <file>` 未指定 `--driver` 时，`.fcstd` 走 `freecad`，其余走 `cylinder`；
  其他扩展名请显式 `--driver <id>`，未知驱动报错并列出可用 id。

## 4. 排障开关

设置 `ZCWT_PLUGINS=0`（也接受 `false` / `no` / `off`，不区分大小写）可临时禁用全部插件加载，
用于排障与测试隔离；此时 `default_kernels()` / `default_drivers()` / `default_registry()` 只剩内置项。

## 5. 示例：可自动合并的插件 facet

`kv` facet 把 `key=value` 行文本当作语义模型，并声明合并能力；`kv-doc` 类型只挂这一个 facet、策略为 `auto`：

```python
from zcwt.core.registry import TypeDescriptor
from zcwt.sdk.facet import FacetMerge


class KVFacet:
    id = "kv"

    def extract(self, data: bytes):
        try:
            lines = [l for l in data.decode("utf-8").splitlines() if l.strip()]
        except UnicodeDecodeError:
            return None
        if not lines or not all("=" in l for l in lines):
            return None
        return dict(l.split("=", 1) for l in lines)

    def diff(self, before, after):
        return [{"kind": "kv.changed", "key": k} for k in sorted(set(before) | set(after)) if before.get(k) != after.get(k)]

    def merge(self, base: bytes, ours: bytes, theirs: bytes):
        models = [self.extract(d) for d in (base, ours, theirs)]
        if any(m is None for m in models):
            return FacetMerge(ok=False, conflicts=({"kind": "kv.base-missing"},))
        b, o, t = models
        merged, conflicts = {}, []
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
        return "".join(f"{k}={v}\n" for k, v in sorted(model.items())).encode("utf-8")


kv_facet = KVFacet()
KV_DOC = TypeDescriptor(id="kv-doc", parent="asset", mode="recipe", facets=("kv",), merge="auto")
```

挂上之后：

- `zcwt types show kv-doc` 的输出中可见 `"mode": "recipe"`、`"merge": "auto"`、`"facets": ["kv"]`；
- `repo.registry.mergeable_facets("kv-doc") == ("kv",)`；
- 以 `--type kv-doc` 提交的内容资产在 `zcwt merge` 时走 `kv` facet 的三路合并，
  干净的合并结果写回 `key=value` 文本，冲突报 `kv.conflict` 且不提交（与内置 facet 行为一致）。

## 6. facet 合并协议

`src/zcwt/sdk/facet.py` 定义了可选能力 `MergeableFacet`（协议继承 `Facet`）：

```text
merge(base: bytes, ours: bytes, theirs: bytes) -> FacetMerge | None
serialize(model) -> bytes
```

- `merge` 返回 `FacetMerge(ok=True, model=...)`：合并成功，核心调用 `serialize(model)` 写回字节；
- 返回 `FacetMerge(ok=False, conflicts=...)`：该面判定冲突，`auto` 立即以该 facet 的冲突结束（不再尝试后面的 facet）；
- 返回 `None`：该面不适用（例如内容不是它的语义模型），交给下一个可合并 facet；
- `serialize` 负责把合并后的模型写回资产字节，应保证 `facet.extract(serialize(model)) == model`（至少能再次解析）。

`is_mergeable(facet)` 判断 facet 是否同时具备可调用的 `merge` 与 `serialize`。内置 `text` / `dataset` / `timeline`
三个 facet 已实现该协议（`structure` / `citation` 未实现，不参与 `auto` 合并）。

`TypeRegistry` 的对应接口：

| 方法 | 行为 |
| --- | --- |
| `mergeable_facets(type_id)` | 生效 facet 中 `is_mergeable` 为真的，按生效顺序（自根向下） |
| `merge_auto(type_id, base, ours, theirs)` | 依次尝试 `mergeable_facets`；首个非 `None` 结果生效；全部返回 `None` 时返回 `None` |

`merge_auto` 返回 `AutoMergeResult(facet, ok, data=None, conflicts=())`：`facet` 为实际生效的 facet id，
`ok=True` 时 `data` 为写回字节。仓库层 `auto` 策略（`core/merge.py`）直接委托 `repo.registry.merge_auto`；
返回 `None` 时抛 `MergeError` 提示手工合并。

## 7. 命令行

```sh
zcwt kernels            # 列出重放内核（内置 + 插件），含 source 标记
zcwt drivers            # 列出驱动（内置 + 插件），含 mode 与实现类名
zcwt extract <file> --driver <id>   # 指定插件驱动提取配方 IR
```

`pyproject.toml` 声明了 `[project.scripts] zcwt = "zcwt.cli.main:main"`，`pip install -e .` 后可直接用 `zcwt` 命令
（未安装时用 `python3 -m zcwt.cli`，效果相同）。`ZCWT_PLUGINS=0 zcwt kernels` 可只看内置项。

## 8. 限制（v0.1）

- 只从**已安装发行版**的 entry points 发现插件（`pip install` / `pip install -e .`，或 `PYTHONPATH` 上带
  `*.dist-info/entry_points.txt` 的目录）；不支持从仓库内某个目录自动扫描。
- 插件与平台核心同进程运行，没有沙箱、签名与权限范围；第三方插件的信任模型仍是开放问题（见 `type-registry.md`）。
- `zcwt.types` 只支持 `TypeDescriptor` 的现有字段（`id` / `parent` / `mode` / `facets` / `identity` / `merge`）；
  设计文档里的 `overrides`、`preview` 尚未实现。
- 内核插件只需满足 `Kernel` 协议（`name`、`supports(op)`、`execute(doc) -> bytes`，见 `src/zcwt/sdk/kernel.py`）；
  快照格式由内核自己决定，平台只比对 `rebuild_hash`，不做格式协商。
- 插件升级、类型版本化、插件间依赖顺序未处理；插件名与内置重名会在加载时直接报错。
