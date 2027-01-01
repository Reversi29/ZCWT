# 语义合并（M5）

把 `theirs` 版本的资产变更并入当前 `HEAD`（`ours`）。核心思路是：
**能按语义归并就按语义归并，归并不了就按类型策略走审阅或锁，冲突时不做任何提交。**

- 实现：`src/zcwt/ir/merge.py`（IR 三路合并）、`src/zcwt/facets/text.py`（行级三路合并 `merge_text`）、
  `src/zcwt/core/merge.py`（仓库层 `merge_asset`）。
- 入口：`zcwt merge --asset <id> <THEIRS> -m <说明> [--base REV] [--review ID]`。

## 1. 总体流程

```
merge_asset(repo, asset, theirs, message, kernel=None, base=None, review_id=None)
  1. 权限：要求 commit；资产被他人锁定则拒绝
  2. ours = HEAD；theirs 必须是已知版本；两版资产种类必须一致
  3. base = --base 或 git merge-base(ours, theirs)
  4. 比较三版快照 oid：
     - ours == theirs            → identical（无新提交）
     - ours == base              → fast-forward：直接采纳 theirs（无需审阅）
     - theirs == base            → up-to-date（无新提交）
     - 否则进入三路合并（需要 base；没有共同祖先则报错）
  5. 按资产种类 / 类型 merge 策略分流（见第 2、3 节）
```

## 2. 配方资产：IR 三路语义合并

节点以持久 id 对齐，逐节点、逐字段归并：

| 情形 | 结果 |
| --- | --- |
| 只有一侧改了节点 | 取改动侧 |
| 两侧改成一样 | 取该结果 |
| 两侧改了同一节点的不同字段 / 不同 `params` 键 | 字段级 / 参数键级合并 |
| 两侧把同一字段或同一 `params` 键改成不同值 | 冲突 `field.conflict` / `param.conflict` |
| 一侧删除、另一侧未改 | 删除 |
| 一侧删除、另一侧修改 | 冲突 `node.modify-delete` |
| 两侧各自新增不同 id 的节点 | 都保留（base 顺序 → ours 新增 → theirs 新增） |
| 同一 id 两侧新增且内容不同 | 冲突 `node.add-add` |
| 文档级字段（`irVersion` / `output` / `extensions`）两侧改不同 | 冲突 `doc.conflict` |
| `asset` 字段两侧改不同 | 冲突 `asset.conflict` |
| `parameters` 按 `name` 键归并，同名两侧改不同 | 冲突 `paramset.conflict` |

合并结果必须通过 IR 校验（引用完整、无环），否则返回 `graph.invalid` 冲突、`ok=False`、`doc=None`。

提交前会用内核重放合并后的配方，写入新的 `rebuild_hash` 与快照；
校验不通过（如重放抛错）则不提交。

## 3. 内容资产：按类型的 `merge` 策略

类型描述符里的 `merge`（`auto` / `manual` / `lock`）在这里第一次落地：

| 策略 | 行为 |
| --- | --- |
| `auto` | 用生效 facet 中声明了合并能力的 facet 做三路合并（内置：`text` 行级合并、`dataset` 表格合并、`timeline` 时间线合并）；没有可合并 facet 则报错提示手工合并 |
| `manual` | 需要 `--review <id>`：审阅必须针对该资产、状态为 `approved`、且其 `from..to` 解析后的提交对与 `ours..theirs` 一致；通过后采纳 theirs |
| `lock` | 只能由该资产的锁持有人执行；通过后采纳 theirs |
| 未知策略 | 报错 |

`auto` 的分派顺序：按类型的 `mergeable_facets`（生效 facet 中实现了 `merge` + `serialize` 的，自根向下）依次尝试，
第一个返回非 `None` 结果的 facet 生效；`ok=False` 即以其冲突结束，`None` 则跳过（如 `paper` 含 text facet 仍走文本合并）。
分派由 `repo.registry.merge_auto(type_id, base, ours, theirs)` 完成，核心不再硬编码 facet 名单：
第三方 facet 插件只要实现 `merge(base, ours, theirs) -> FacetMerge | None` 与 `serialize(model) -> bytes`
即可参与 `auto` 合并，无需改动核心代码（见 `plugins.md`）。
三种内置合并器共用同一套序列三路归并内核（`src/zcwt/facets/sequence.py` 的 `merge_sequences`）：
只有一侧改动的区间取该侧；两侧改动同一区间且结果相同取一次；否则冲突。
合并结果会重新序列化后提交（CSV 用 `\n` 换行与标准最小引号规则，时间线 JSON 两空格缩进）。

### 3.1 文本（`text` facet，`merge_text`）

按行（保留行尾换行）做序列三路合并；冲突 `text.conflict`，记录行号与 `base` / `ours` / `theirs` 片段。
相邻改动不算重叠：一侧改某行、另一侧在紧邻处插入，可先后应用；只有区间相交、或两侧在同一点插入不同内容才冲突。

### 3.2 表格（`dataset` facet，`merge_dataset`）

- `schema`（表头）：三路归并；两侧改成不同 schema → `schema.conflict`；
  一侧改 schema、另一侧又改了行数据 → `schema.conflict`（列含义可能已变，无法自动合并）；
- `rows`：按行序列三路合并（行即元素）；重叠且结果不同 → `row.conflict`（行号 + 三方片段）；
- 合并后每行列数必须与 schema 一致，否则 `dataset.invalid`。

### 3.3 时间线（`timeline` facet，`merge_timeline`）

- `clip` 以 `id` 对齐，逐字段归并（所在轨道视为 clip 的 `__track__` 字段）：
  两侧改同一字段为不同值 → `clip.conflict`；同 id 两侧新增且不同 → `clip.add-add`；
  一侧删除、另一侧修改 → `clip.modify-delete`；一侧删除、另一侧未改 → 删除；两侧改同一字段为同值 → 取该值；
- 轨道以 `name` 对齐，元数据逐字段归并（冲突 `track.conflict`）；
  一侧删轨道、另一侧改了该轨道里的 clip → `track.modify-delete`（同时报 clip 级冲突）；
- 文档级其他键（如 `fps`）三路归并，冲突 `timeline.conflict`；
- 合并后 clip 引用的轨道必须存在，否则 `timeline.invalid`；
- 顺序：轨道按 base → ours 新增 → theirs 新增；轨道内 clip 按 base → ours → theirs 的出现顺序。

`auto` 合并要求基线可解析：若基线版本缺失或任一版无法解析为语义模型，
分别报 `dataset.base-missing` / `timeline.base-missing` 冲突（文本类型沿用空基线）。

## 4. 冲突处理

- 冲突抛 `MergeConflict`（`conflicts` 属性带明细），**不做任何提交**，`HEAD` 不变；
- CLI 把冲突明细以 JSON 打到 stdout，返回 1；
- 当前版本不提供自动的「选 ours / 选 theirs」冲突解决：调用方按明细手工修改后
  重新 `commit`，或调整版本后重新 `merge`。

## 5. 审阅门禁

`manual` 策略复用 M4 的审阅（默认 `.zcwt/reviews.json`；配置协调服务后读服务端共享审阅，见 `platform.md` 第 6 节）：

1. 贡献者发起审阅：`zcwt review open --asset <id> --from <ours> --to <theirs> --title ...`
2. 审阅人评论、给出结论：`zcwt review decide <id> --verdict approved`
3. 合并时带 `--review <id>`。

校验项：资产一致、状态 `approved`、审阅版本范围与待合并版本一致（`from..to` 与
`ours..theirs` 按解析后的提交 sha 比较，两个方向都接受）。任一项不满足都拒绝合并。

## 6. 限制（v0.1）

- `auto` 策略由各类型生效 facet 自行声明合并能力：内置可合并的为 `text` / `dataset` / `timeline`；
  其他 facet（如 `structure` / `citation`）未声明 `merge`，不单独合并，由所在类型的 text facet 合并结果承载；
  插件 facet 可自行声明参与（见 `plugins.md`）。
- 表格与时间线合并后按规范格式重新序列化（CSV 列序保持 schema 顺序、`\n` 换行；时间线 JSON 两空格缩进），
  不保留原文件的排版细节（如空行、引号风格、键顺序）。
- 表格合并把行当作无身份元素做序列对齐：同一行被两侧改成不同内容即冲突，不做按主键的语义对齐。
- 不自动生成冲突解决结果，不提供交互式冲突编辑器。
- 配方合并需要重放内核：默认按配方线索自动选择（节点 `meta.source=freecad` → FreeCAD 内核；算子只被一个内核支持 → 该内核；否则圆柱演示内核），也可用 `--kernel` 或环境变量 `ZCWT_KERNEL` 指定。
- 一次只合并一个资产；不处理多资产之间的依赖顺序。
