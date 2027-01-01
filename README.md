# ZCWT

基于 Git 的各行业生产资料托管平台（开发中）。`main` 为稳定线，`develop` 为开发线。

## 开发

```sh
make check                                    # SPDX 文件头检查 + 测试
python3 -m zcwt.cli ir validate <ir.json>     # 校验一份配方 IR
```

| 路径 | 内容 |
| --- | --- |
| `docs/` | 设计文档（架构、配方 IR 规范、类型注册表） |
| `spec/` | 配方 IR 的 JSON Schema |
| `src/zcwt/core/` | 平台核心：Asset、类型注册表 |
| `src/zcwt/sdk/` | 驱动 SDK 与注册表 |
| `src/zcwt/ir/` | 配方 IR 校验器 |
| `src/zcwt/cli/` | 命令行 |
| `scripts/` | 工具脚本（SPDX 检查） |
| `tests/` | 测试 |

## 许可

Copyright (C) 2026 ZCWT

本仓库按组件分层授权，详见 `LICENSES/README.md`：

- 平台核心：AGPL-3.0-or-later（根目录 `LICENSE`）
- SDK、CLI、驱动模板、IR 校验器：Apache-2.0
- 配方 IR 规范：CC-BY-4.0
- 文档：CC-BY-SA-4.0

贡献流程与 DCO 说明见 `CONTRIBUTING.md`。
