# 安全策略（SECURITY）

本仓库是「能替换自身 exe 的自动更新器」，属于高安全敏感组件。请按下面的威胁模型与报告流程使用和反馈。

## 支持的版本

| 版本 | 支持状态 |
|---|---|
| 1.4.1 | 支持（当前版本；四次复查整改：盘符本地源、staging 收紧、升级基线安全、按源回读、版本降级保护拆分） |
| 1.4.0 | 建议升级到 1.4.1（修复盘符本地源回归、升级基线覆盖风险、staging 过宽与发布验证误报） |
| 1.3.0 | 建议升级到 1.4.1（复用工具链同 1.2.1，仍缺少 1.4.x 的客户端与发布守卫） |
| 1.2.1 | 建议升级到 1.4.1（客户端安全修复同 1.3.0） |
| 1.2.0 | 建议升级到 1.4.1（修复结果提前消费、锁泄漏、等待超时误覆盖等） |
| ≤ 1.1.x | 不再支持；无 manifest 签名、无输入校验与失败回滚，请升级到 1.4.1 |

## 安全模型（1.2.1 起；1.4.1 延续并加固）

- **信任根在客户端**：客户端内置 `trusted_keys`（Ed25519 公钥映射），`check()` 先验签再比较版本；manifest 任一字段被改、签名缺失、`key_id` 未知都会拒绝该源。
- **传输**：远程更新源默认只允许 `https`；HTTP 重定向逐跳校验并拒绝 https→http 降级，请求使用 `Accept-Encoding: identity`；`http`、`file://`、UNC、本地盘符必须显式开启 `allow_insecure_http` / `allow_local_sources`，仅用于本地自测或内网。
- **完整性**：`sha256` 必填（64 位十六进制），下载强制校验；`size` 提供时同时校验。
- **输入校验**：`version` / `current_version` 使用严格 SemVer 2.0 正则；`app_name` 仅允许 `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`；bat 的 `from/to` 版本再次校验；下载目标路径必须位于 `download/` 内；manifest ≤ 1 MiB；zip 解压限制条目数（默认 20000）与总大小（默认 2 GiB），拒绝路径穿越、加密条目、符号链接、非常规文件、Windows 尾随点/空格、ADS 冒号、保留设备名、空段与大小写归一重复条目。
- **替换事务**：替换前先备份到 `backup/`；覆盖失败自动回滚旧版，`AUTOSTART=1` 时重启旧版；等待旧进程超时写 `status=wait_timeout` 并安全中止，不触碰安装目录；结果写入 `update_result.txt`，新版本首次启动通过 `consume_update_result()` 读取。
- **并发与结果保留**：更新期间持有非阻塞 `instance.lock`，失败路径必释锁；`cleanup()` 遇锁跳过；`install()` 不提前消费上次结果或删除 `backup/`。
- **构造期校验**：`trusted_keys` 的 key_id 必须为 16 位小写 hex 且等于公钥指纹，公钥必须为 64 位 hex；`manifest_urls` 在构造时就校验协议，非法配置不会拖到第一次 `check()` 才暴露；Windows 盘符（`C:\...` / `D:/...`）按本地源处理，需显式 `allow_local_sources=True`。签名发布端 `key_id` 固定由公钥推导，不再接受自定义别名。
- **安装守卫**：`install()` / `download_and_install()` 要求 `sys.frozen` 为真，且 staging 只能是 `work_dir/staging` 或其子目录（拒绝 work_dir 根、download、backup），防止开发态误覆盖 venv 或把备份/下载目录 robocopy 进安装目录；`consume_update_result()` 记录 `last_install`，目标版本已安装成功但进程仍自报旧版本时停止自动更新，当前版本达到目标后自动清理标记。
- **验签顺序**：先对 manifest 原始字段验签，再做字段归一化，避免第三方 manifest 的大写 sha256/带空白 version 被误判；exe 名与客户端不一致时拒绝该源。
- **发布完整性校验**：GitHub 发布后用 Release API 校验该 tag 附件存在且大小一致（不依赖 `releases/latest` 别名）；Gitee 用 Contents API 校验仓库内 manifest 字节（不走 raw CDN）；同版本重发由 `--republish` 明确允许，低于现有版本必须显式 `--allow-downgrade`，`--force` 不再允许降级。
- **未签名 manifest 不应用于外部分发**：`allow_unsigned=True` 只用于本地测试，客户端默认会拒绝未签名更新。

## 仍需你自行负责的部分

- 私钥（`tools/keygen.py` 生成的 64 位十六进制种子）必须离线保存或放入 CI Secret，**不能提交进仓库或打进客户端**；`init_project.py` 只读取私钥推导公钥，生成物不含私钥；`publish_release.py` 正式发布要求私钥存在并拒绝未签名发布。泄露后立即用新密钥重新签发 manifest，并通过客户端 `trusted_keys` 轮换。
- `GITHUB_TOKEN` / `GITEE_TOKEN` 只放本地环境变量或 CI Secret；它们用于向更新源写 Release/文件，权限按最小范围授予，不得写入 `autoupdate.json` 或客户端配置。
- 客户端 exe 的代码签名（Authenticode）需在 CI/发布流程里完成，可通过 `AutoUpdater(..., exe_verifier=...)` 在解压后校验签名者指纹。未做 Authenticode 签名时，SmartScreen/杀毒软件可能拦截。
- Gitee OpenAPI 令牌通过 query string 传递（平台要求）；请只在可信本机/CI 网络使用，避免经会记录 URL 的代理访问；脚本异常信息会剥离 query。
- GitHub `releases/latest` 不包含 prerelease：beta 版本不要只承诺 GitHub latest 源，应使用 Gitee/static 或独立 manifest 地址；发布脚本会告警。
- 托管平台账号请开启 2FA、分支保护与 tag 保护；Gitee 镜像使用独立 deploy key（只写该仓库）。

## 私密报告漏洞

请**不要**在公开 Issue 中披露可利用细节。通过以下方式私信维护者：

- GitHub：在仓库主页通过维护者资料页公开邮箱联系（或使用 GitHub Security Advisory 的私密报告入口）；
- Gitee：通过维护者 `zqcharlie9` 的主页联系方式。

报告请包含：影响版本（`app_updater.__version__`）、复现步骤、manifest/zip 样本（如可）、预期影响。我们会在确认后 72 小时内回复，并在修复发布后在 `CHANGELOG.md` 致谢（如你愿意）。