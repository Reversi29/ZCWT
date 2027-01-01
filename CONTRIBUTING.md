# 参与贡献

感谢愿意出力。提交贡献前请阅读以下约定。

## 开发者原创声明（DCO）

本项目不要求签署 CLA，采用 Developer Certificate of Origin 1.1。每次提交附带 `Signed-off-by`，即表示你有权提交该内容，并同意以本项目对应许可证发布。

用 `git commit -s` 自动附加：

```sh
git commit -s -m "feat: ..."
```

提交信息末尾应出现：

```text
Signed-off-by: Your Name <you@example.com>
```

姓名与邮箱需与 `git config user.name`、`git config user.email` 一致。

### DCO 1.1 全文

By making a contribution to this project, I certify that:

(a) The contribution was created in whole or in part by me and I have the right to submit it under the open source license indicated in the file; or

(b) The contribution is based upon previous work that, to the best of my knowledge, is covered under an appropriate open source license and I have the right under that license to submit that work with modifications, whether created in whole or in part by me, under the same open source license (unless I am permitted to submit under a different license), as indicated in the file; or

(c) The contribution was provided directly to me by some other person who certified (a), (b) or (c) and I have not modified it.

(d) I understand and agree that this project and the contribution are public and that a record of the contribution (including all personal information I submit with it, including my sign-off) is maintained indefinitely and may be redistributed consistent with this project or the open source license(s) involved.

## 许可证与文件头

按 `LICENSES/README.md` 的对照表选择许可证，新增源文件在文件头加 SPDX 标识。

## 贡献范围

- 核心代码、驱动与连接器、配方 IR 规范、文档都欢迎。
- 驱动与连接器请通过独立进程或 SDK 接入，不要把核心代码复制进第三方项目。

## 提交规范

- 提交信息建议遵循 Conventional Commits：`feat:`、`fix:`、`docs:`、`chore:` 等。
- 一个提交只做一件事，便于审阅与回退。
- 涉及语义差异规则的改动，请附测试样例。
