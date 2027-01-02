# 驱动与 FreeCAD 接入

> 状态：v0.1 草案 · 2027-01-01

## 1. 驱动接口

驱动负责"原生文件 ↔ 通用配方 IR"的翻译，以独立进程或独立 SDK 接入（Apache-2.0），不依赖平台核心。

| 接口 | 位置 | 说明 |
| --- | --- | --- |
| `Driver` | `src/zcwt/sdk/driver.py` | `id`、`mode`、`extract(path) -> IR`、`diff(before, after)` |
| `Kernel` | `src/zcwt/sdk/kernel.py` | `name`、`supports(op)`、`execute(doc) -> bytes`；可选 `rebind_refs = True` |
| `DriverError` | `src/zcwt/sdk/driver.py` | 提取、桥接或重放失败的统一异常 |

`rebind_refs`：默认内核不做拓扑重绑定，带 `refs` 的节点会被重放引擎判为 `unresolved`。内核声明 `rebind_refs = True` 表示自己按 `refs.hint` 重绑定，此时引擎不再一律判 `unresolved`；绑定失败由内核在 `execute` 时抛 `DriverError`。

## 2. FreeCAD 驱动

| 内容 | 位置 |
| --- | --- |
| 驱动与内核（`FreeCADDriver` / `FreeCADKernel` / `FreeCADBridge`） | `src/zcwt/drivers/freecad.py` |
| 文档 → IR 映射与 `.FCStd` 降级读取 | `src/zcwt/drivers/freecad_ir.py` |
| FreeCAD 进程内桥接脚本 | `src/zcwt/drivers/freecad_bridge.py` |
| 测试 | `tests/test_freecad_driver.py`（桥接替身 `tests/fake_freecad_bridge.py`） |
| 演示 | `scripts/demo_freecad.py` |

### 2.1 提取路径

1. **桥接优先**：定位 `freecadcmd`（环境变量 `ZCWT_FREECAD` → PATH 中的 `freecadcmd` / `FreeCADCmd` / `freecad` → macOS 默认路径 `/Applications/FreeCAD.app/Contents/MacOS/FreeCADCmd`），通过子进程运行 `freecad_bridge.py` 把活文档转成 ObjInfo，再由 `freecad_ir.build_ir` 映射为 IR。
2. **降级读取**：找不到 FreeCAD 时，`read_fcstd_objects()` 直接解压 `.FCStd` 并解析 `Document.xml`，产出同一种 ObjInfo，复用同一套映射逻辑。覆盖 PartDesign 常用特征；`Sketcher::SketchObject` 的几何与约束、Pad/Pocket/Revolution/Fillet/Chamfer/Pattern 均可识别，其他对象原样保留。

### 2.2 映射规则（v0.1）

| FreeCAD 对象 | IR 算子 | 参数 / 说明 |
| --- | --- | --- |
| `Sketcher::SketchObject` 圆 | `sketch.circle` | `center`（2D）、`radius`；节点 id `<Sketch>.g<i>` |
| 线段 | `sketch.line` | `start`、`end` |
| 圆弧 | `sketch.arc` | `center`、`radius`、`start_angle`、`end_angle`（度） |
| 约束 | `sketch.constraint` | `type`（名字或数字）、`value`、`name`；节点 id `<Sketch>.c<j>`，inputs 指向被约束的几何节点 |
| 其他几何体 | `vendor.freecad.<GeomType>` | `attrs` 原样保留 |
| 非恒等放置 | `transform` | `translation`、`rotation`（四元数 `[x,y,z,w]`）；节点 id `<Sketch>.placement` |
| `PartDesign::Pad` | `feature.extrude` | `depth`、`direction`（`±Z`），可选 `symmetric`、`taper_angle` |
| `PartDesign::Pocket` | `bool.cut` | 基体 + 工具拉伸：`<Pocket>.tool`（`feature.extrude`），再 `bool.cut` |
| `PartDesign::Revolution` | `feature.revolve` | `angle`（度），`axis` 或 `axis_ref`，可选 `reversed` / `symmetric` |
| `PartDesign::Fillet` | `feature.fillet` | `radius`，`refs` 绑定提示 `{"kind":"edge","hint":{"freecad":"Edge1"}}` |
| `PartDesign::Chamfer` | `feature.chamfer` | `size`，同上 `refs` |
| `PartDesign::LinearPattern` / `PolarPattern` / `Mirrored` | `pattern.linear` / `pattern.polar` / `pattern.mirror` | `occurrences`、`length` / `angle` / `plane` |
| 其他对象 | `vendor.freecad.<TypeId>` | 简单属性原样保留，链接对象映射为 inputs |

约定：

- 节点 id 使用 FreeCAD 对象内部名（`Name`，不是可改的 `Label`），派生节点加 `.g<i>` / `.c<j>` / `.placement` / `.tool` 后缀；对象改名才改 id，改参数保留 id。
- `Body.Group` 的顺序决定特征链：前一个 PartDesign 特征作为当前特征的基体；`Body.Tip` 决定 `output`，多个 Body 时输出数组。
- `App::Origin`、基准面/轴/点、`Body` / `Part` 等容器不产出节点。

### 2.3 重放内核

`FreeCADKernel`（`name = "zcwt.kernel.freecad"`，`rebind_refs = True`）支持：
`sketch.circle`、`sketch.line`、`sketch.arc`、`feature.extrude`、`feature.revolve`、`bool.union`、`bool.cut`、`bool.intersect`、`feature.fillet`、`feature.chamfer`。

- 在 FreeCAD 进程内用 `Part` 模块直接重建 B-rep，不依赖 PartDesign 文档状态。
- 边引用按 `refs.hint.freecad`（如 `Edge1`）重绑定；绑定失败抛 `DriverError`。
- 快照内容是确定性的测量结果 JSON：`shape`、`volume`、`surface_area`、`bbox`、`center`，按 `asset.units` 换算；同一配方重放哈希一致。
- 内核不支持的算子（如 `pattern.*`）由重放引擎跳过并记入 `degraded`。
- 本机没有 FreeCAD 时 `execute` 抛 `FreeCADUnavailableError`（`DriverError` 子类）。

重放内核注册表（`src/zcwt/core/kernels.py`）：内置 `cylinder`（默认演示内核：`sketch.circle` / `sketch.rectangle` + `feature.extrude`（圆柱、长方体）或 `feature.revolve`（整周绕 Z 轴：球 `sphere` / 圆环 `torus` / 圆管 `tube` / 圆柱 `cylinder`），以及两个实体输入的 `bool.union`（同轴圆柱 / 长方体叠放：阶梯轴 `stepped_cylinder`、阶梯块 `stepped_box`）、`bool.cut`（同轴圆柱打通孔：带孔平板 `box_with_hole`、圆管 `tube`）与 `bool.intersect`（同轴基本体求交，结果取较小者：圆柱、长方体、圆柱 ∩ 长方体 → 内切圆柱），单实体输入的 `feature.chamfer`（`size`；圆柱倒角上圆边 → `chamfered_cylinder`，长方体倒角四条竖边 → `chamfered_box`）与 `feature.fillet`（`radius`；圆柱圆角上圆边 → `filleted_cylinder`，长方体圆角四条竖边 → `filleted_box`），见 `cylinder_ir` / `box_ir` / `sphere_ir` / `torus_ir` / `tube_ir` / `shaft_ir` / `stepped_box_ir` / `plate_ir` / `chamfered_cylinder_ir` / `chamfered_box_ir` / `filleted_cylinder_ir` / `filleted_box_ir` / `intersect_ir`）与 `freecad`（来源标记 `freecad`）。
`kernel_for(recipe)` 的选择顺序：显式 `kernel_id` → 环境变量 `ZCWT_KERNEL` → 节点 `meta.source` 命中的内核
→ 默认内核（能覆盖配方全部算子时）→ 唯一能覆盖全部算子的内核 → 兜底默认内核（不认识的算子交重放引擎标 `degraded`）。
CLI 的 `replay / commit / verify / merge` 都走注册表，可用 `--kernel <id>` 指定；未知内核 id 会报错并列出可用内核。

真机冒烟：`python3 scripts/check_freecad.py [--fcstd <文件.FCStd>]`（或 `make check-freecad`）——定位 FreeCAD，
重放一份圆柱配方并核对体积 / 包围盒 / 两次重放一致；给 `--fcstd` 时额外做一次桥接提取并校验 IR。
找不到 FreeCAD 时打印安装与 `ZCWT_FREECAD` 指定方式并跳过（`--strict` 时退出码 2）。

### 2.4 桥接协议

```
request.json  {"action": "extract", "input": "/abs/a.FCStd", "asset_id": "a"}
              {"action": "execute", "doc": {...配方 IR...}}
调用          freecadcmd freecad_bridge.py <request.json>
              （同时以环境变量 ZCWT_BRIDGE_REQUEST 传递请求路径，作为参数被 FreeCAD 吞掉时的兜底）
响应          request.json 同目录 response.json：
              {"ok": true, "ir": {...}} / {"ok": true, "result": {...}} / {"ok": false, "error": "..."}
```

### 2.5 限制（v0.1）

- 只读 PartDesign 特征链，不处理装配（`App::Part` 容器内的多 Body 会各自按 Tip 输出，但 `assembly.*` 算子尚未产出）。
- `PartDesign::Revolution` 的 `axis_ref` 仅保留引用名，重放内核默认绕 `[0,0,1]`。
- `Pocket` 用"基体 + 工具拉伸的 `bool.cut`"近似表达，方向语义（切入/切出）未细分。
- 降级读取依赖 `Document.xml` 的结构；不同 FreeCAD 版本的 XML 细节差异可能影响识别，桥接路径不受此影响。
- 桥接脚本按 FreeCAD Python API 编写，本仓库的测试用桥接替身验证协议与链路，尚未在真实 FreeCAD 安装上回归。

## 3. 命令行

```sh
python3 -m zcwt.cli extract <file.FCStd> -o recipe.json   # 按扩展名自动选 FreeCAD 驱动
python3 -m zcwt.cli extract <cylinder.json>               # 演示驱动
```
