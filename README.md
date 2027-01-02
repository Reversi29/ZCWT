# ZCWT

基于 Git 的各行业生产资料托管平台（开发中）。`main` 为稳定线，`develop` 为开发线。

## 开发

```sh
make check                                    # SPDX 文件头检查 + 测试
make demo                                     # 圆柱 + FreeCAD + 论文 + 平台能力 + 语义合并 + 远程同步 + 浏览服务演示
make check-freecad                            # FreeCAD 真机冒烟（无 FreeCAD 时跳过）
python3 -m zcwt.cli types                     # 列出内置类型
python3 -m zcwt.cli types show paper          # 查看类型详情
python3 -m zcwt.cli kernels                   # 列出重放内核（内置 + 插件）
python3 -m zcwt.cli drivers                   # 列出驱动（内置 + 插件）
python3 -m zcwt.cli ir validate <ir.json>     # 校验一份配方 IR
python3 -m zcwt.cli extract <a.FCStd> -o recipe.json   # 从 FreeCAD 文档提取配方 IR
python3 -m zcwt.cli commit <file> --asset <id> --type paper -m "v1"   # 按类型提交内容资产
python3 -m zcwt.cli meta --asset <id>         # 查看类型与身份元数据
python3 -m zcwt.cli export --asset <id> <out> # 流式导出快照（逐块校验，通过后原子替换）

# 平台能力（权限、锁、审阅、导入），当前用户用 ZCWT_USER 指定
ZCWT_USER=alice python3 -m zcwt.cli member add bob --role contributor
ZCWT_USER=bob   python3 -m zcwt.cli lock acquire <asset> --reason "编辑中"
ZCWT_USER=bob   python3 -m zcwt.cli review open --asset <asset> --title "初审"
ZCWT_USER=alice python3 -m zcwt.cli review decide r-0001 --verdict approved
python3 -m zcwt.cli import <dir> -m "从旧仓库导入"   # 目录 / Git 仓库 → 内容资产
python3 -m zcwt.cli merge --asset <id> <theirs> -m "合并" [--base REV] [--review ID]   # 语义合并
python3 -m zcwt.cli replay <ir.json> [--kernel cylinder|freecad]   # 重放配方（默认按配方线索选内核）

# 远程同步：CAS 远端默认取 --cas 或 ZCWT_CAS_REMOTE
python3 -m zcwt.cli push --cas <CAS远端目录> [--branch B]     # 先补 CAS 缺块，再 git push
python3 -m zcwt.cli pull --cas <CAS远端目录>                   # 先 git pull --ff-only，再补齐本地缺块
python3 -m zcwt.cli fetch --cas <CAS远端目录>                  # 只抓取并补齐 FETCH_HEAD 的块，不动工作区
python3 -m zcwt.cli gc [--dry-run]                             # 清理不被任何 ref 引用的 blob 与块

# HTTP CAS 端点：--cas 也可以是 http:// 地址（鉴权用 --token / ZCWT_CAS_TOKEN）
python3 -m zcwt.cli cas serve --root /srv/zcwt-cas --port 8787 [--token s3cret]
python3 -m zcwt.cli push --cas http://127.0.0.1:8787

# 协调层：锁与审阅跨机共享（--coord 或 ZCWT_COORD_REMOTE；与 CAS 端点同端口、同 token）
python3 -m zcwt.cli cas serve --root /srv/zcwt-cas --port 8787 [--coord-root DIR] [--members members.json] [--users users.json]
ZCWT_COORD_REMOTE=http://127.0.0.1:8787 ZCWT_USER=bob python3 -m zcwt.cli lock acquire <asset> --reason "编辑中"
python3 -m zcwt.cli --coord http://127.0.0.1:8787 review list
# 协调服务每用户登录：--users 指向仓库的 .zcwt/users.json（缺省 <coord-root>/users.json 存在即启用），令牌绑定操作者
ZCWT_COORD_REMOTE=http://127.0.0.1:8787 ZCWT_USER=bob ZCWT_CAS_TOKEN=<bob 的个人令牌> python3 -m zcwt.cli lock list
# 协调服务不可达时锁 / 审阅写操作自动入本地离线队列（.zcwt/coord-queue.json；相同 pending 操作不重复入队）
python3 -m zcwt.cli coord queue                       # 查看离线队列
python3 -m zcwt.cli --coord http://127.0.0.1:8787 coord flush [--dry-run]   # 按入队顺序重放（已生效的跳过，审阅 / 评论带幂等键不重复生效）
python3 -m zcwt.cli coord clear [--failed]            # 清空队列 / 只清失败条目

# 仓库服务（可读可写 JSON API + 单页网页）：浏览器打开 http://127.0.0.1:8788
# 每用户登录：每人一枚访问令牌（.zcwt/users.json，只存摘要、不入库），令牌绑定操作者；也可用 --token/--write-token 共享令牌
python3 -m zcwt.cli -C <repo> user add alice --role owner          # 生成个人令牌（只显示一次）；另见 user list / rotate / remove
python3 -m zcwt.cli -C <repo> serve [--port 8788] [--token s3cret] [--write-token w3cret] [--actor alice] [--coord http://127.0.0.1:8787]
curl -H "Authorization: Bearer <alice的个人令牌>" http://127.0.0.1:8788/api/me   # 身份 / 角色 / 权限
curl -H "Authorization: Bearer <alice的个人令牌>" http://127.0.0.1:8788/api/queue  # 离线队列（本机 .zcwt/coord-queue.json 的待重放 / 失败条目；网页左栏有面板）
curl -X POST -H "Authorization: Bearer <alice的个人令牌>" -d '{"dry_run": true}' http://127.0.0.1:8788/api/queue/flush  # 只重放 alice 自己的、有权限的条目（试运行；去掉 dry_run 即执行）
curl -H "Authorization: Bearer <alice的个人令牌>" http://127.0.0.1:8788/api/assets  # 资产列表
curl -O -J -H "Authorization: Bearer <alice的个人令牌>" http://127.0.0.1:8788/api/assets/<id>/content  # 流式下载快照
curl -H "Authorization: Bearer <alice的个人令牌>" "http://127.0.0.1:8788/api/assets/paper-001/preview?max=4096"  # 预览：文本前 N 字节；图片 / 音视频 / PDF 返回 preview 提示
curl -OJ -H "Authorization: Bearer <alice的个人令牌>" "http://127.0.0.1:8788/api/assets/<id>/content?inline=1"   # 内联：图片 / 音频 / 视频按魔数识别 MIME，浏览器可直接显示
# 写操作：每用户令牌直接代表令牌主人（带别人的 X-ZCWT-Actor 会被 403 actor_mismatch）；共享令牌才用 X-ZCWT-Actor
curl -X PUT -H "Authorization: Bearer <alice的个人令牌>" \
     -d '{"reason":"编辑中"}' http://127.0.0.1:8788/api/locks/<id>        # 加锁（持有人 = alice）
curl -X POST -H "Authorization: Bearer <alice的个人令牌>" \
     --data-binary @paper.md "http://127.0.0.1:8788/api/assets/paper-001/content?type=text&message=论文修订"  # 提交内容
curl -X POST -H "Authorization: Bearer <bob的个人令牌>" \
     -d '{"asset":"paper-001","title":"修订审阅"}' http://127.0.0.1:8788/api/reviews   # 发起审阅
```

提交作者取当前用户 `ZCWT_USER`（默认 `local`），邮箱为 `<actor>@zcwt.local`；提交只带 `assets/` 下的改动。

平台能力（含协调服务跨机共享）说明见 `docs/platform.md`，语义合并说明见 `docs/merge.md`，远程同步与 HTTP 端点说明见 `docs/sync.md`，插件说明见 `docs/plugins.md`，仓库服务（浏览与写操作）说明见 `docs/web.md`。

`pip install -e .` 后可直接用 `zcwt` 命令（等价于 `python3 -m zcwt.cli`）。第三方内核、驱动、facet、类型以 entry points 插件包发布，安装即生效；`ZCWT_PLUGINS=0` 可临时禁用插件加载。

FreeCAD 重放需要本机可用的 `freecadcmd`（或用环境变量 `ZCWT_FREECAD` 指定）；没有 FreeCAD 时提取走纯 Python 降级读取，详见 `docs/drivers.md`。

| 路径 | 内容 |
| --- | --- |
| `docs/` | 设计文档（架构、配方 IR 规范、类型注册表、驱动与 FreeCAD 接入） |
| `spec/` | 配方 IR 的 JSON Schema |
| `src/zcwt/core/` | 平台核心：Asset、CAS、重放引擎、仓库层、类型注册表 |
| `src/zcwt/sdk/` | 驱动 SDK、内核接口、facet 接口与注册表、插件发现（entry points） |
| `src/zcwt/drivers/` | 驱动与内核（圆柱演示、FreeCAD 驱动与桥接） |
| `src/zcwt/facets/` | 内置 facet（text / structure / citation / timeline / dataset） |
| `src/zcwt/ir/` | 配方 IR 校验器、规范序列化、语义 diff |
| `src/zcwt/cli/` | 命令行 |
| `scripts/` | 工具脚本（SPDX 检查、端到端演示） |
| `tests/` | 测试 |

## 许可

Copyright (C) 2026 ZCWT

本仓库按组件分层授权，详见 `LICENSES/README.md`：

- 平台核心：AGPL-3.0-or-later（根目录 `LICENSE`）
- SDK、CLI、驱动模板、IR 校验器：Apache-2.0
- 配方 IR 规范：CC-BY-4.0
- 文档：CC-BY-SA-4.0

贡献流程与 DCO 说明见 `CONTRIBUTING.md`。
