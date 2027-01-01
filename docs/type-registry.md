# 类型注册表与 facet 接口

> 状态：v0.1 草案 · 2027-01-01

## 1. 两个正交的维度

- **类型继承（策略）**：子类型继承父类型的差异/合并策略并细化；提取失败时逐级回退。
- **facet 组合（组成）**：一个资产同时挂多个"面"，每个面有自己的语义模型与策略。

论文继承 String 的字符级 diff，这是策略继承；论文里嵌了图、公式、引用，这是 facet 组合。两者不要混成一套。

## 2. 核心对象

平台核心只有三样东西，类型体系只是挂在上面的策略集合：

```
Asset {
  recipe:   IR | null      // 配方，可重放
  snapshot: blobRef | null // 结果快照，兜底
  meta:     { typeId, facets[], identity, lineage[] }
}
```

## 3. 类型描述符

每个类型是一个插件描述符，不是代码里的类继承：

```json
{
  "id": "paper",
  "parent": "text",
  "mode": "hybrid",
  "facets": ["text", "structure", "citation"],
  "identity": ["doi", "contentHash"],
  "overrides": {
    "extract": "driver.paper.extract",
    "diff": "driver.paper.diff",
    "merge": "driver.paper.merge",
    "preview": "driver.paper.preview"
  }
}
```

| 字段 | 说明 |
| --- | --- |
| `id` | 全局唯一类型标识 |
| `parent` | 父类型 id，根为 `asset`；不得成环 |
| `mode` | `recipe` / `hybrid` / `snapshot` |
| `facets` | 该类型启用的 facet 列表 |
| `identity` | 身份计算器列表，按顺序回退 |
| `overrides` | 覆盖或细化的策略函数；未声明的继承父类型 |

## 4. 继承与回退

子类型只声明差异。任一策略失败时沿父链回退，直到能处理为止：

```
paper.diff → 失败 → text.diff → 失败 → binary.chunkDiff
paper.extract → 失败 → text.extract → 失败 → binary.snapshot
```

回退链在注册表加载时静态校验，不允许运行时才发现断链。

## 5. facet 接口

```text
Facet {
  id: string
  extract(asset) -> Model | null
  diff(a, b) -> Change[] | null
  merge(base, a, b) -> Result | Conflict[] | null   // 可选：可合并 facet
  serialize(model) -> bytes                          // 可选：与 merge 成对声明
  preview(model) -> RenderRef                        // 设计占位，尚未实现
}
```

实现上（`src/zcwt/sdk/facet.py`）把可选能力单独定义为 `MergeableFacet` 协议：
同时提供 `merge(base, ours, theirs) -> FacetMerge | None` 与 `serialize(model) -> bytes` 的 facet 才算可合并，
由 `is_mergeable(facet)` 判定。内置实现为 `text` / `dataset` / `timeline`，详见 `plugins.md`。

v0.1 内置 facet：

| facet | 语义模型 | diff 粒度 | 典型归属 |
| --- | --- | --- | --- |
| `text` | 字符串 | 字符 / 行 | 所有文本类 |
| `structure` | 章节 / 段落树 | 节点级 | 论文、文档 |
| `citation` | 引用边集合 | 边增删 | 论文 |
| `timeline` | EDL / OTIO 时间线 | 片段替换、时长变化 | 视频、音频工程 |
| `image` | 图层 / 矢量对象 | 图层级 | 设计稿、贴图源文件 |
| `dataset` | schema + 行 | schema / 行级 | 表格、数据集 |

## 6. 身份 Identity

三种身份，职责不同：

| 身份 | 来源 | 用途 |
| --- | --- | --- |
| `contentHash` | 分块哈希 | 去重、完整性 |
| `domainId` | DOI、ISRC、指纹、schema 哈希 | "是不是同一个东西" |
| `lineage` | 派生记录（源资产 + 版本） | 血缘 DAG |

## 7. 合并策略

| 类型 | 自动合并 | 冲突粒度 |
| --- | --- | --- |
| 文本 | 三方行合并 | 同一行两侧都改 |
| 论文 | 章节级 + 引用图 | 同一章节 / 同一引用条目 |
| 参数化零件 | 节点 + 参数 | 同一节点同一参数 |
| 视频 / 音频工程 | 时间线非重叠编辑 | 同一片段 / 同一音轨区间 |
| 图片 | 图层 | 同一图层 |
| 数据集 | 行级 | 同一行 |
| 快照类 | 不自动合并 | 整文件，走独占锁 |

## 8. 类型树 v0.1

```
asset
├── text                   字符级 diff
│   └── structured-doc     章节树
│       └── paper          章节 · 引用 · 公式
├── binary                 分块快照
│   ├── image              图层 · 矢量
│   ├── audio              轨道 · 波形
│   └── video              时间线 EDL
└── dataset                schema + 行
```

## 9. 注册表文件与校验

- 注册表是版本化的清单（`registry v1`），第三方可以发布插件包声明新类型。
- 加载时校验：`parent` 存在、无环、`overrides` 引用的函数已声明、`facets` 均已注册。
- 注册表变更走正常提交，同样带 `rebuild_hash` 语义（校验通过才允许上线）。

## 10. 开放问题

- 类型版本化：类型自身演进（如 paper v2 加字段）如何与资产版本对齐。
- 第三方插件的信任模型：沙箱、签名、权限范围。
- `lineage` 的存储位置：随资产走还是独立索引。

## 11. 实现对照（M3）

| 内容 | 位置 |
| --- | --- |
| 描述符与注册表（继承、校验、提取、差异、身份） | `src/zcwt/core/registry.py` |
| facet 接口 | `src/zcwt/sdk/facet.py` |
| 内置 facet：text / structure / citation / timeline / dataset | `src/zcwt/facets/` |
| 内置类型与 `default_registry()` | `src/zcwt/core/registry.py` |
| 命令行 `zcwt types [list|show <id>]` | `src/zcwt/cli/main.py` |

实现约定：

- `mode` / `merge` 缺省为 `None`，表示继承父类型；`effective_mode` / `effective_merge` 沿继承链取第一个非空值。
- `effective_facets` 自根向下累计，`effective_identity` 自身在前、父类型在后，末尾总带 `contentHash`。
- `extract` 逐个运行生效 facet，任一返回 `None` 即视为该面不可用；全部不可用时整体返回 `None`，资产退化为快照。
- `diff` 汇总所有可用 facet 的变更；不可用的 facet 记入 `degraded_facets`；全部不可用时退回内容级比较（`strategy: "content"`，变更类型 `content.changed`）。
- facet 可选实现 `identity(model) -> dict`，返回领域身份（如 `doi`），由 `registry.identity()` 合并。
- facet 可选实现 `merge(base, ours, theirs) -> FacetMerge | None` 与 `serialize(model) -> bytes`：
  `merge` 返回 `FacetMerge(ok=True, model=...)` 表示合并成功，`ok=False` 表示冲突，`None` 表示该面不适用、交给下一个可合并 facet。
  `TypeRegistry.mergeable_facets(type_id)` 列出生效 facet 中可合并的（按生效顺序），
  `TypeRegistry.merge_auto(type_id, base, ours, theirs)` 依次尝试并返回 `AutoMergeResult(facet, ok, data, conflicts)`；
  全部不适用时返回 `None`。`auto` 合并策略即委托给 `merge_auto`。
- 类型只能引用已注册的父类型，因此注册阶段天然无环；自指或不存在的父类型直接拒绝。

## 12. 实现对照（M3.5 仓库层接入）

仓库层（`src/zcwt/core/repo.py`）现在支持两类资产，共用同一套 Git + CAS 存储：

| 种类 | 工作区文件 | 提交入口 | diff 策略 |
| --- | --- | --- | --- |
| 配方资产 | `recipe.json` + `snapshot.zcwt` | `Repo.commit_asset()` | IR 语义 diff（`ir.diff`） |
| 内容资产 | `meta.json` + `snapshot.zcwt` | `Repo.commit_content()` | 类型注册表 facet 语义 diff |

内容资产约定：

- `meta.json` 记录 `{type, facets, identity, lineage}`：`type` 为类型 id，`facets` 为该类型生效 facet，`identity` 由 `registry.identity()` 计算（`contentHash` 形如 `sha256:<hex>`，facet 提供领域身份时一并写入），`lineage` 为派生记录占位。
- 内容入 CAS 后以内容哈希作为快照指针 `oid`；`Repo.registry` 默认 `default_registry()`，可在构造仓库时注入自定义注册表。
- `Repo.diff()`：先按 `Repo.kind()` 判断种类；配方资产走 IR diff；内容资产从 CAS 读两版快照、按类型 `extract` 出模型后走 `registry.diff`。
- 回退：任一侧 `extract` 返回 `None`（或 `registry.diff` 给出 `strategy: "content"`）时，按两版快照哈希做内容级比较，变更类型 `content.changed`，`degraded_facets` 列出该类型全部生效 facet。
- 跨种类（配方 ↔ 内容）的两次提交之间，diff 退化为快照级 `content.changed`；同一资产的两种元数据文件互斥，切换时旧文件会被删除。
- `Repo.verify()`：内容资产重读 CAS 并校验整份 sha256 与指针一致，返回 `kind="content"`；配方资产仍走重放校验，返回 `kind="recipe"`。
- 命令行：`zcwt commit <file> --asset <id> --type <type_id> -m <msg>` 提交内容资产；`zcwt meta --asset <id> [rev]` 查看元数据；`zcwt diff` / `zcwt verify` 自动识别种类。

| 内容 | 位置 |
| --- | --- |
| 仓库层类型感知（`kind` / `read_meta` / `commit_content` / facet diff / 快照校验） | `src/zcwt/core/repo.py` |
| 内容资产端到端演示 | `scripts/demo_typed.py` |
| 仓库层类型测试 | `tests/test_repo_typed.py` |

## 13. 实现对照（M7：facet 合并协议与插件注册）

| 内容 | 位置 |
| --- | --- |
| `FacetMerge` / `AutoMergeResult` / `MergeableFacet` / `is_mergeable` | `src/zcwt/sdk/facet.py`（SDK 统一导出） |
| 内置可合并 facet：`text` / `dataset` / `timeline` | `src/zcwt/facets/` |
| `mergeable_facets` / `merge_auto` | `src/zcwt/core/registry.py` |
| `auto` 策略委托注册表 | `src/zcwt/core/merge.py` |
| 插件发现与加载（entry points） | `src/zcwt/sdk/plugins.py` |
| `zcwt.facets` / `zcwt.types` 插件加载 | `src/zcwt/core/registry.py` 的 `default_registry()` |
| 插件文档 | `docs/plugins.md` |

- 注册表加载插件：`default_registry()` 先注册内置 facet，再加载 `zcwt.facets`（校验 `extract` / `diff` 可调用）；
  内置类型注册完毕后再加载 `zcwt.types`（`TypeDescriptor` 或可迭代对象，按顺序注册）。
- 插件对象的 id 与内置重名、不符合协议、类型引用未注册的父类型或 facet，都在加载时直接抛错（`PluginError` / `RegistryError`）。
- `ZCWT_PLUGINS=0` 可禁用全部插件加载。
