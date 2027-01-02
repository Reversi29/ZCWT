# 架构总览

> 状态：v0.1 草案 · 2027-01-01

## 1. 定位

ZCWT 是一个基于 Git 的各行业生产资料托管平台。

它要解决的不是"把文件存进 Git"，而是 Git 面对非文本资产时的三个结构性缺口：

1. **大文件**：快照式存储、整文件替换、仓库膨胀。
2. **二进制合并**：冲突只有 ours / theirs，没有语义。
3. **差异不可读**：看不出"圆柱半径从 10 改成了 12"。

核心判断：**对参数化资产，该进版本库的不是几何体，而是生成它的操作序列（配方）；几何体只是配方重建出来的产物。**

## 2. 分层

```
┌──────────────────────────────────────────────────────────┐
│ 语义层  类型注册表 · 驱动插件 · 规范化 IR · 语义 diff/merge │
├──────────────────────────────────────────────────────────┤
│ 重放层  重放内核 · rebuild_hash 校验 · 结果缓存            │
├──────────────────────────────────────────────────────────┤
│ 存储层  Git 仓库（配方/指针/锁/审阅） + CAS（分块/大文件）  │
├──────────────────────────────────────────────────────────┤
│ 平台层  协作治理 · 变更管理 · 存储分发（后置）              │
└──────────────────────────────────────────────────────────┘
```

- **语义层**：每种文件类型一个驱动，负责提取结构、规范化为 IR、做操作级 diff 与合并。
- **重放层**：按配方重建结果，与提交时的结果哈希比对；不一致标记为"配方漂移"。
- **存储层**：Git 只存配方、指针和元数据；二进制与几何缓存走内容寻址存储（CAS），分块去重。
- **平台层**：审阅、审批、权限、审计、迁移、CDN 等，等雏形成型后再做（见第 6 节）。

## 3. 关键决策

| # | 决策 | 理由 |
| --- | --- | --- |
| D1 | 配方优先、快照兜底；驱动声明 `mode: recipe \| hybrid \| snapshot` | 决定因素不是信息量，而是配方是否可信：完备性、可重放性、依赖闭合 |
| D2 | 通用配方 IR + 方言扩展区 | 核心算子小而成，不认识的算子原样保留，先保证往返无损 |
| D3 | 类型体系 = 继承（策略）+ facet（组成） | 单继承装不下复合资产；论文继承 String 的字符 diff，同时由 text / structure / citation 三个 facet 组成 |
| D4 | 类型是插件描述符，不是代码继承 | 核心只有 `Asset{recipe, snapshot, meta}`，类型只是挂在上面的策略 |
| D5 | 提交带 `rebuild_hash` | 让"配方漂移"成为可观测指标而不是隐藏风险 |
| D6 | 身份三件套：内容哈希 / 领域身份 / 血缘 | DOI、ISRC、指纹决定"是不是同一个东西"；血缘是派生 DAG，与类型继承分开建模 |
| D7 | 许可证分层 | 核心 AGPL-3.0-or-later；SDK/CLI/驱动模板 Apache-2.0；IR 规范 CC-BY-4.0；文档 CC-BY-SA-4.0 |

## 4. 一次提交的生命周期

1. 用户在本地编辑资产（CAD / DCC / 编辑器）。
2. 连接器或驱动导出配方（特征树、节点图、章节结构等）。
3. 驱动把配方规范化为通用 IR，与基线做操作级 diff。
4. 提交：Git 里写入配方变更 + 指向 CAS 的指针文件。
5. 服务端重放配方，比对 `rebuild_hash`；不一致则标记漂移并回退到快照 diff。
6. 重建出的几何/结果按内容哈希缓存进 CAS，供预览与下游复用。

## 5. 文件类型的谱系

| 区域 | 特征 | 例子 |
| --- | --- | --- |
| 配方优先 | 配方完整、重放确定且快 | OpenSCAD、CadQuery、FreeCAD FCStd、Onshape 特征列表、Houdini 节点图 |
| 混合 | 有特征树但依赖结果缓存，需校验 | SolidWorks、Fusion 360 时间线、Blender 修改器栈、Maya 节点图 |
| 快照兜底 | 无历史，只能存结果 | STEP、STL、FBX、扫描网格、贴图、视频、数据集权重 |

## 6. 非目标与边界（v0）

- 不做通用网盘或文件同步工具。
- 不做多人在线协同编辑。
- 运维、计费、企业版等商业模式后置；初期由外部项目承担经费。
- 首版只做一条端到端链路：一个类型（参数化零件）、一个驱动（FreeCAD）、一种 diff（操作级）。

## 7. 路线图

| 阶段 | 产出 | 完成标志 |
| --- | --- | --- |
| M0 | 文档：架构、IR 规范、类型注册表 | 三份文档评审通过 |
| M1 | 仓库骨架与工具链 | CI 可跑，SPDX 头检查生效 |
| M2 | 最小原型 | 圆柱样例：提取 → IR → 改半径 → 语义 diff → 提交 → 重放校验 |
| M2.5 | FreeCAD 驱动接入 | `.FCStd` 可提取为 IR（桥接 + 降级读取），FreeCAD 内核可重放并校验 |
| M3 | 类型注册表落地 | Text / StructuredDoc / Image / TimeBasedMedia / Dataset 五个基础族可注册 |
| M3.5 | 仓库层接入类型注册表 | 论文 / 数据集 / 时间线可按类型提交、facet 语义 diff、快照完整性校验 |
| M4 | 平台能力（初版） | 权限（`members.json` RBAC）、本地独占锁、审阅、目录 / Git 仓库导入；见 `platform.md` |
| M5 | 语义合并（初版） | IR 三路语义合并 + 文本行级三路合并；按类型 `merge` 策略走 auto / manual（审阅门禁）/ lock；冲突不提交；见 `merge.md` |
| M6 | CAS 远程同步（初版） | push / pull / fetch 按缺块协商传输快照块（先块后 refs），gc 清理无引用内容；见 `sync.md` |
| M6.5 | 提交身份 / 范围与内核注册表 | 作者取 actor、提交只带 `assets/`；replay / commit / verify / merge 按配方线索选内核；FreeCAD 真机冒烟脚本 |
| M6.6 | HTTP CAS 端点 | `zcwt cas serve` 暴露 HTTP 接口（块 / 清单读写、服务端完整性校验、可选 Bearer token），`--cas http://…` 走 HTTP，push / pull / fetch 不变；见 `sync.md` 第 6 节 |
| M6.7 | 协调层共享与流式校验 | `zcwt cas serve` 增加 `/v1/locks`、`/v1/reviews` 协调端点，`--coord` / `ZCWT_COORD_REMOTE` 让锁与审阅跨机共享；`CasStore.put_stream / verify_blob / get_to_file` 与 `Repo.verify`、`pull_cas`、`zcwt export` 改为流式（内存只占一块）；见 `sync.md` 第 6.3 节、`platform.md` 第 6 节 |
| M7 | SDK 插件化 | facet 合并协议化（`MergeableFacet` / `merge_auto`）；内核 / 驱动 / facet / 类型经 entry points 发现与加载；`zcwt kernels` / `drivers` 列插件；`[project.scripts]`；见 `plugins.md` |
| M8 | 仓库服务（雏形） | `zcwt serve` 提供 HTTP JSON API 与内嵌单页网页：读（资产列表 / 详情、类型注册表、日志、语义 diff、校验、流式下载、锁与审阅，协调服务不可达时降级）与写（加锁 / 解锁、发起审阅、评论、结论、提交内容 / 配方、合并到 HEAD）；写接口按 `X-ZCWT-Actor` 走仓库 RBAC、进程内串行，`--write-token` / `ZCWT_WEB_WRITE_TOKEN` 单独保护写操作；网页可配读取令牌、写入令牌、操作者；`Repo.assets / has_rev / has_commits / head / branch`；见 `web.md` |
| M8.5 | 每用户登录鉴权（令牌绑定操作者） | `core/users.py`（`UserStore`，`.zcwt/users.json` 只存 SHA-256 摘要、原子写 0600、按 mtime 热重载）；`zcwt user list/add/rotate/remove`（`--role` 可同时登记成员）；`zcwt serve --users` / `ZCWT_WEB_USERS`（缺省 `.zcwt/users.json` 存在时自动启用）；`/api/auth`（免鉴权，鉴权模式）、`/api/me`（操作者 / 角色 / 权限 / 可写）；用户令牌即操作者，`X-ZCWT-Actor` 不同 → 403 `actor_mismatch`，权限仍按 `members.json`；共享 `--token` / `--write-token` 与用户令牌可并存（旧行为不变）；网页登录栏（个人令牌登录 / 退出、显示身份与角色）；见 `web.md` 第 1.2、1.3 节 |
| M8.6 | 内嵌预览（只读） | `CasStore.read_prefix`（读前 N 字节仍整份校验）；`GET /api/assets/<id>/preview[?rev=&max=]`（文本类内容返回前 `max` 字节，缺省 64 KiB、上限 1 MiB；其余返回 `image / audio / video / none` 提示）；`GET /api/assets/<id>/content?inline=1`（按魔数识别 PNG / JPEG / GIF / WebP / BMP / SVG 与常见音频、视频，`Content-Disposition: inline` 并加 `Content-Security-Policy: sandbox; default-src 'none'`，其余仍附件）；网页详情预览区（文本 `<pre>`、`<img>` / `<audio>` / `<video>`、单圆柱配方等轴测 SVG 示意图）；`API_VERSION` 0.3；见 `web.md` 第 2.4、3 节 |
| M8.7 | 协调服务每用户登录（令牌绑定操作者） | `users.load_users`（web 与 cas_http 共用）；`zcwt cas serve --users` / `ZCWT_COORD_USERS`（缺省 `<coord-root>/users.json` 存在即启用），个人令牌可访问 CAS 与协调端点，`X-ZCWT-Actor` 与令牌主人不同 → 403 `actor_mismatch`，共享 `--token` 可并存；`GET /v1/auth`（免鉴权，鉴权模式）、`GET /v1/me`（操作者 / kind / 角色 / 权限）；`CoordRemote.auth_info / me`；仓库服务在协调服务启用每用户令牌时用调用者的个人令牌访问协调服务（`/v1/auth` 探测并缓存）；见 `platform.md` 第 6 节、`web.md` 第 5 节 |
| M8.8 | 更多预览：PDF 与长方体模型 | `_sniff_mime` 识别 `%PDF-` → `application/pdf`，`/content?inline=1` 可内联 PDF（同样 `inline` + CSP sandbox）；`/preview` 对无内建预览类型（`binary` / `asset` 等）按魔数兜底，PDF 返回 `preview: "pdf"`（类型为 text / image / audio / video 时仍按类型）；网页 PDF 用 `Blob` URL + `<iframe>` 交给浏览器阅读器；演示内核（`CylinderKernel`）与 `box_ir` 支持 `sketch.rectangle(width, height)` + `feature.extrude(depth)` → 长方体，网页新增长方体等轴测 SVG（三可见面明暗、隐藏底边虚线、w / h / d 标注）并支持 `@name` 参数解析；`API_VERSION` 0.4；见 `web.md` 第 2.4、3 节 |
| M8.9 | 资产列表分页与搜索 | `GET /api/assets` 新增 `q`（id 子串、不区分大小写，最长 128 字符）、`kind`（recipe / content）、`type`（内容资产类型精确匹配）、`limit`（缺省 100、1..500）、`offset`（≥ 0）；先过滤后分页，响应新增 `total` / `has_more` / `query`；无 `kind` / `type` 过滤时只为本页资产读指针与元数据；非法参数 400 `invalid_request`；网页左栏新增搜索框、kind 下拉与「上一页 / 下一页」（每页 50 条，输入停顿 200ms 再查）；`API_VERSION` 0.5；见 `web.md` 第 2.4、3 节 |
| M8.10 | 协调服务离线队列 | `CoordUnreachable`（连接失败 / 超时，`CoordError` 子类）与 HTTP 业务错误区分；`OfflineQueue`（`<repo>/.zcwt/coord-queue.json`，原子写）：协调服务不可达时 `lock acquire / release`、`review open / comment / decide` 由远端管理器入队并抛 `OfflineQueued`（离线不假装成功，读操作仍直接报错）；`zcwt coord queue / flush [--dry-run] / clear [--failed]` 按入队顺序重放：成功移除、业务拒绝标 `failed` 并继续、仍不可达或 401 停止并保留 `pending`；`Repo(coord=..., offline=True)` 默认启用，仓库服务传 `offline=False`（离线写操作仍 502）；见 `platform.md` 第 6.4 节 |
| M8.11 | 三维预览：旋转体（`feature.revolve`） | 演示内核（`CylinderKernel`）支持单草图 + `feature.revolve`（整周 360° 绕 Z 轴，`angle` / `axis` 缺省按 360 / `"Z"`）：圆 → 球体（圆心在轴上）或圆环（圆心离轴 `d > r`，`d ≤ r` 报错）；矩形 → 圆管（内缘离轴）、圆柱（内缘贴轴）或报错（跨轴），矩形在轴左侧镜像；草图 `center[0]` 为到旋转轴的径向坐标；结果 JSON 新增 `sphere{radius}`、`torus{major_radius, minor_radius}`、`tube{outer_radius, inner_radius, height}`（均带 `volume / surface_area / bbox`），新增 `sphere_ir` / `torus_ir` / `tube_ir`；网页预览识别「单草图 + `feature.revolve`」两节点配方并绘制球 / 圆环（俯视）/ 圆管 / 圆柱 SVG 示意图（`revolveParams`、`renderSphere`、`renderTorus`、`renderTube`）；见 `ir-spec.md`、`web.md` 第 3 节 |
| M8.12 | 协调服务离线队列：幂等与去重 | 入队去重：队列里已有相同且仍 `pending` 的条目（`action` + `actor` + `params` 排序 JSON 指纹相同）时不追加，`enqueue_or_get` 返回已有条目（`created=False`），消息注明「已在离线队列 q-0001 中（相同操作不重复入队）」；每条条目带随机幂等键 `QueueEntry.key`（24 位 hex）。重放幂等：`lock.acquire / lock.release / review.decide` 重放前先查服务端状态（持有人 / 锁不存在 / 审阅已由本人给出同一结论）→ `outcome = "skipped"`（`FlushResult.skipped`，CLI 输出「已生效跳过」）；`review.open / review.comment` 把 `key` 作为请求体 `idem` 发给服务端，`CoordStore` 持久化 `<coord_root>/idempotency.json`（`idem → review_id`，上限 4096 条），同一 `idem` 再次到达不重复生效并返回 `"replayed": true`（发起审阅重复请求 200、首次 201）；HTTP `idem` 须匹配 `^[A-Za-z0-9._-]{1,128}$` 否则 400 `invalid_request`；`open_review / comment_review` 内部返回 `(Review, replayed)`，对外接口不变；见 `platform.md` 第 6.1、6.4 节 |
| M8.13 | 三维预览：多特征配方（布尔叠放 / 通孔） | 演示内核（`CylinderKernel`）支持 `bool.union`（`inputs: [a, b]`，`b` 叠在 `a` 上面）：同轴圆柱 + 圆柱 → 阶梯轴 `stepped_cylinder{steps}`、同轴长方体 + 长方体 → 阶梯块 `stepped_box{steps}`；`bool.cut`：长方体 − 同轴圆柱 → 带孔平板 `box_with_hole{width,height,depth,hole_radius}`、圆柱 − 同轴圆柱 → 圆管 `tube`；只支持通孔（工具高 ≥ 基体高）、孔在基体内部（孔半径小于短边一半 / 圆柱半径），其余组合与 `bool.intersect` 报错或跳过；结果均带 `volume / surface_area / bbox`（round 6），新增 `shaft_ir` / `stepped_box_ir` / `plate_ir`；网页改为按节点顺序求值（`recipeSpec` / `revolveSpec` / `booleanSpec`，规则与内核一致），新增 `renderSteppedCylinder` / `renderSteppedBox` / `renderBoxWithHole` 示意图；顺带把长方体 / 带孔平板的 `d` 标注上移避免与 `h` 重叠；见 `ir-spec.md`、`web.md` 第 3 节 |
| M8.14 | 仓库服务：离线队列只读视图 | 新增 `GET /api/queue`（`GET, HEAD`，走读鉴权）：读仓库所在机器上的 `.zcwt/coord-queue.json`（`OfflineQueue.entries()`），返回 `{"source": "local", "path": ".zcwt/coord-queue.json", "pending", "failed", "entries": [...]}`，每条是 `QueueEntry.to_dict()` 另加 `target` / `summary`；文件不存在视为空队列，文件损坏时 200 + 空列表 + `error`（不回 500）；仓库服务仍不启用离线队列（`offline=False`），重放 / 清空仍由本机 CLI 完成。`API_VERSION` 0.5 → 0.6；网页面板「离线队列」（`loadQueue`，随「刷新」重载）只读展示待重放 / 失败计数、条目摘要与失败原因；测试 `test_queue_view` 与 `test_page_served` / 405 / HEAD / 鉴权用例；`scripts/demo_web.py` 末尾演示 `/api/queue`；见 `web.md` 第 2.4、3、5 节 |
| M8.15 | 仓库服务：网页端重放离线队列 | `OfflineQueue.flush` 新增限定范围参数 `actor`（只处理该操作者的 pending 条目）与 `allowed`（动作白名单），范围外条目保持 pending 计入 `FlushResult.deferred`（`dry_run` 同样按范围列出）；新增 `POST /api/queue/flush`（JSON `{"dry_run": false}`，可空）：以当前操作者身份访问协调服务，只重放 `entry.actor == 当前操作者` 且按 `members.json` 有权限的条目（`_QUEUE_ACTION_PERMS`：`lock.acquire / lock.release → lock`，`review.open / comment / decide` 同名），返回 `actor / dry_run / ok / skipped / failed / pending / deferred / stopped / reason / items[{id, action, actor, target, summary, outcome, detail}]`；协调服务不可达时队列不变仍 200（`stopped: true` + `reason`）；未配置协调服务或 `dry_run` 非布尔 → 400 `invalid_request`；队列文件损坏 → 500 `queue_error`。`API_VERSION` 0.6 → 0.7；网页面板「离线队列」新增「试运行」「重放我的条目」按钮与逐条结果展示（`flushQueue` / `renderFlushResult`），重放后刷新队列、锁表与审阅表；`scripts/demo_web.py` 另起配置协调服务的仓库服务演示 alice 重放自己的条目、bob 的条目保持待重放；测试 `test_flush_scoped_to_actor_and_allowed_actions`、`test_queue_flush_via_web`、`test_queue_flush_errors_without_coord_or_write_token`；见 `web.md` 第 2.2、2.4、3、5 节与 `platform.md` 第 6.4 节 |
| M8.16 | 三维预览：倒角与求交（`feature.chamfer` / `bool.intersect`） | 演示内核（`CylinderKernel`）新增 `feature.chamfer`（单实体输入，`params: {"size": c}`，`c > 0`，倒角边由基本体类型决定）：圆柱倒角上圆边 → 倒角圆柱 `chamfered_cylinder{radius, height, chamfer}`（圆柱 − 高 c、半径 r → r − c 的圆台）、长方体倒角四条竖边 → 倒角长方体 `chamfered_box{width, height, depth, chamfer}`（横截面为切去四个直角的正八边形）；要求 c 小于圆柱半径与圆柱高 / 长方体短边的一半，草图 / 倒角体 / 阶梯体等其他输入报错；新增 `bool.intersect`（同轴基本体求交，结果取较小者：圆柱 ∩ 圆柱 → 圆柱、长方体 ∩ 长方体 → 长方体、圆柱 ∩ 长方体 → 内切圆柱 r = min(圆柱半径, 宽 / 2, 高 / 2)、h = min(圆柱高, 厚)），阶梯体 / 圆管 / 带孔平板 / 倒角体等其他组合报错；结果均带 `volume / surface_area / bbox`（round 6），新增 `chamfered_cylinder_ir` / `chamfered_box_ir` / `intersect_ir`（右配方节点 id 加前缀 `b-`，求交节点 `c1`，合并 `parameters`）；网页 `recipeSpec` 新增 `feature.chamfer` 分支（`chamferSpec`）与 `booleanSpec` 的 `bool.intersect` 分支（规则与内核一致，内核会拒绝的配方不画），新增 `renderChamferedCylinder` / `renderChamferedBox` 等轴测示意图（倒角面样式 `.face-chamfer`）；测试 `test_replay_chamfer` / `test_replay_chamfer_errors` / `test_replay_boolean_intersect` 与网页预览用例；`scripts/demo_web.py` 新增 `chamfer-001` / `cbox-001` / `inter-001`；见 `ir-spec.md`、`drivers.md`、`web.md` 第 3 节 |
| M8.17 | 三维预览：圆角（`feature.fillet`） | 演示内核（`CylinderKernel`）新增 `feature.fillet`（单实体输入，`params: {"radius": f}`，`f > 0`，圆角边由基本体类型决定）：圆柱圆角上圆边 → 圆角圆柱 `filleted_cylinder{radius, height, fillet}`（柱身到 `z = h − f`，其上 1/4 圆环面，顶面半径 `r − f`；体积 = πr²h − 2π(r f²(1 − π/4) + f³(π/4 − 5/6))，圆角面面积 = π² f(r − f) + 2π f²）、长方体圆角四条竖边 → 圆角长方体 `filleted_box{width, height, depth, fillet}`（圆角矩形截面：面积 wh − (4 − π)f²，周长 2(w + h) − 8f + 2πf）；要求 f 小于圆柱半径与圆柱高 / 长方体短边的一半，草图 / 圆角体 / 倒角体 / 阶梯体等其他输入与圆角体参与布尔报错；结果均带 `volume / surface_area / bbox`（round 6），新增 `filleted_cylinder_ir` / `filleted_box_ir`；网页 `recipeSpec` 新增 `feature.fillet` 分支（`filletSpec`，规则与内核一致，内核会拒绝的配方不画），新增 `renderFilletedCylinder` / `renderFilletedBox` 等轴测示意图（圆角面样式 `.face-fillet`，圆弧用折线近似）；顺带修正 `renderChamferedCylinder` 柱身底边前半弧的 sweep 方向（原来画成被遮挡的后半弧）；测试 `test_replay_fillet` / `test_replay_fillet_errors` 与网页预览用例；`scripts/demo_web.py` 新增 `fillet-001` / `fbox-001`；见 `ir-spec.md`、`drivers.md`、`web.md` 第 3 节 |
