# 设计文档

ZCWT 平台的设计文档，按阅读顺序排列：

| 文档 | 内容 |
| --- | --- |
| [architecture.md](./architecture.md) | 架构总览：分层、关键决策、一次提交的完整生命周期、路线图 |
| [ir-spec.md](./ir-spec.md) | 配方 IR 规范 v0.1：节点模型、核心算子集、方言扩展、diff 输出 |
| [type-registry.md](./type-registry.md) | 类型注册表与 facet 接口：继承与回退、身份、合并策略、类型树 |
| [drivers.md](./drivers.md) | 驱动接口与 FreeCAD 接入：映射规则、桥接协议、重放内核与限制 |
| [platform.md](./platform.md) | 平台能力（M4 初版）：权限、独占锁、审阅、迁移导入；协调服务跨机共享（M6.7） |
| [merge.md](./merge.md) | 语义合并（M5）：IR 三路合并、文本行级合并、按类型策略与审阅门禁 |
| [sync.md](./sync.md) | 远程同步（M6）：CAS 块级 push / pull / fetch、缺块协商、gc；HTTP 端点（M6.6）与协调层（M6.7） |
| [plugins.md](./plugins.md) | 插件与扩展（M7）：entry points 发现、facet 合并协议、示例插件包、限制 |
| [web.md](./web.md) | 仓库浏览服务（M8 雏形）：只读 HTTP JSON API、内嵌单页网页、流式下载与校验、token 鉴权、限制 |

文档本身以 CC-BY-SA-4.0 授权，见 `LICENSES/README.md`。
