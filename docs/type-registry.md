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
  merge(base, a, b) -> Result | Conflict[]
  preview(model) -> RenderRef
}
```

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
