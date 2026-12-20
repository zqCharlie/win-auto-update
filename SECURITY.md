# 安全策略（SECURITY）

本仓库是「能替换自身 exe 的自动更新器」，属于高安全敏感组件。请按下面的威胁模型与报告流程使用和反馈。

## 支持的版本

| 版本 | 支持状态 |
|---|---|
| 1.3.0 | 支持（当前版本；复用工具链 `init_project` / `publish_release`，客户端安全模型同 1.2.1） |
| 1.2.1 | 支持（客户端安全修复同 1.3.0；建议升级到 1.3.0 使用可复用初始化与多源发布） |
| 1.2.0 | 建议升级到 1.3.0（修复结果提前消费、锁泄漏、等待超时误覆盖等） |
| ≤ 1.1.x | 不再支持；无 manifest 签名、无输入校验与失败回滚，请升级到 1.3.0 |

## 安全模型（1.2.1 起；1.3.0 延续）

- **信任根在客户端**：客户端内置 `trusted_keys`（Ed25519 公钥映射），`check()` 先验签再比较版本；manifest 任一字段被改、签名缺失、`key_id` 未知都会拒绝该源。
- **传输**：远程更新源默认只允许 `https`；HTTP 重定向逐跳校验并拒绝 https→http 降级，请求使用 `Accept-Encoding: identity`；`http`、`file://`、UNC、本地盘符必须显式开启 `allow_insecure_http` / `allow_local_sources`，仅用于本地自测或内网。
- **完整性**：`sha256` 必填（64 位十六进制），下载强制校验；`size` 提供时同时校验。
- **输入校验**：`version` / `current_version` 使用严格 SemVer 2.0 正则；`app_name` 仅允许 `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`；bat 的 `from/to` 版本再次校验；下载目标路径必须位于 `download/` 内；manifest ≤ 1 MiB；zip 解压限制条目数（默认 20000）与总大小（默认 2 GiB），拒绝路径穿越、加密条目、符号链接、非常规文件、Windows 尾随点/空格、ADS 冒号、保留设备名、空段与大小写归一重复条目。
- **替换事务**：替换前先备份到 `backup/`；覆盖失败自动回滚旧版，`AUTOSTART=1` 时重启旧版；等待旧进程超时写 `status=wait_timeout` 并安全中止，不触碰安装目录；结果写入 `update_result.txt`，新版本首次启动通过 `consume_update_result()` 读取。
- **并发与结果保留**：更新期间持有非阻塞 `instance.lock`，失败路径必释锁；`cleanup()` 遇锁跳过；`install()` 不提前消费上次结果或删除 `backup/`。
- **未签名 manifest 不应用于外部分发**：`allow_unsigned=True` 只用于本地测试，客户端默认会拒绝未签名更新。

## 仍需你自行负责的部分

- 私钥（`tools/keygen.py` 生成的 64 位十六进制种子）必须离线保存或放入 CI Secret，**不能提交进仓库或打进客户端**；`init_project.py` 只读取私钥推导公钥，生成物不含私钥；`publish_release.py` 正式发布要求私钥存在并拒绝未签名发布。泄露后立即用新密钥重新签发 manifest，并通过客户端 `trusted_keys` 轮换。
- `GITHUB_TOKEN` / `GITEE_TOKEN` 只放本地环境变量或 CI Secret；它们用于向更新源写 Release/文件，权限按最小范围授予，不得写入 `autoupdate.json` 或客户端配置。
- 客户端 exe 的代码签名（Authenticode）需在 CI/发布流程里完成，可通过 `AutoUpdater(..., exe_verifier=...)` 在解压后校验签名者指纹。未做 Authenticode 签名时，SmartScreen/杀毒软件可能拦截。
- 托管平台账号请开启 2FA、分支保护与 tag 保护；Gitee 镜像使用独立 deploy key（只写该仓库）。

## 私密报告漏洞

请**不要**在公开 Issue 中披露可利用细节。通过以下方式私信维护者：

- GitHub：在仓库主页通过维护者资料页公开邮箱联系（或使用 GitHub Security Advisory 的私密报告入口）；
- Gitee：通过维护者 `zqcharlie9` 的主页联系方式。

报告请包含：影响版本（`app_updater.__version__`）、复现步骤、manifest/zip 样本（如可）、预期影响。我们会在确认后 72 小时内回复，并在修复发布后在 `CHANGELOG.md` 致谢（如你愿意）。