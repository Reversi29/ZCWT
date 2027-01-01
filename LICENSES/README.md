# 许可证对照

Copyright (C) 2026 ZCWT

本仓库按组件分层授权，各许可证全文见本目录；平台核心使用根目录 `LICENSE`（AGPL-3.0-or-later 全文）。

| 组件 | 许可证 | 全文位置 |
| --- | --- | --- |
| 平台核心（`src/zcwt/core/`，服务端、重放内核等） | AGPL-3.0-or-later | 根目录 `LICENSE` |
| SDK、CLI、驱动模板、IR 校验器（`src/zcwt/{sdk,cli,ir,drivers}/`） | Apache-2.0 | `Apache-2.0.txt` |
| 配方 IR 规范（`spec/`、`docs/ir-spec.md`） | CC-BY-4.0 | `CC-BY-4.0.txt` |
| 文档（`docs/`） | CC-BY-SA-4.0 | `CC-BY-SA-4.0.txt` |

## 约定

- 新增源文件请在文件头加 SPDX 标识：核心代码用 `SPDX-License-Identifier: AGPL-3.0-or-later`，SDK、CLI、IR 校验器、脚本与测试用 `Apache-2.0`；`make spdx` 会校验。
- 驱动与连接器以独立进程或独立 SDK 接入，避免 AGPL 义务外溢到第三方实现。
- 许可证不覆盖项目名称与标志，商标使用另行规定。
