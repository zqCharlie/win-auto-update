# 安全策略（SECURITY）

本仓库是「能替换自身 exe 的自动更新器」，属于高安全敏感组件。请按下面的威胁模型与报告流程使用和反馈。

## 支持的版本

| 版本 | 支持状态 |
|---|---|
| 1.4.3 | 支持（当前版本；六次复查整改：rollback_failed 持久化暂停、已安装水位抗回滚、通道隔离、bat 引号与 apply 锁、线上版本/私有仓库检查、CI Secret 恢复私钥、HTTP 重试与发布预检） |
| 1.4.2 | 建议升级到 1.4.3（保留原防护，但缺少 rollback_failed 持久化 halt、仅按已安装基线抗回滚、apply 锁互斥、CI Secret 恢复私钥与发布前全源预检） |
| 1.4.1 | 建议升级到 1.4.3（缺少线上版本检查、已安装水位、rollback_failed 暂停与附件恢复） |
| 1.4.0 | 建议升级到 1.4.3（修复盘符本地源回归、升级基线覆盖风险、staging 过宽与发布验证误报） |
| 1.3.0 | 建议升级到 1.4.3（复用工具链同 1.2.1，仍缺少 1.4.x 的客户端与发布守卫） |
| 1.2.1 | 建议升级到 1.4.3（客户端安全修复同 1.3.0） |
| 1.2.0 | 建议升级到 1.4.3（修复结果提前消费、锁泄漏、等待超时误覆盖等） |
| ≤ 1.1.x | 不再支持；无 manifest 签名、无输入校验与失败回滚，请升级到 1.4.3 |

## 安全模型（1.2.1 起；1.4.3 延续并加固）

- **信任根在客户端**：客户端内置 `trusted_keys`（Ed25519 公钥映射），`check()` 先验签再比较版本；manifest 任一字段被改、签名缺失、`key_id` 未知都会拒绝该源。
- **传输**：远程更新源默认只允许 `https`；HTTP 重定向逐跳校验并拒绝 https→http 降级，请求使用 `Accept-Encoding: identity`；`http`、`file://`、UNC、本地盘符必须显式开启 `allow_insecure_http` / `allow_local_sources`，仅用于本地自测或内网。
- **完整性**：`sha256` 必填（64 位十六进制），下载强制校验；`size` 提供时同时校验。
- **输入校验**：`version` / `current_version` 使用严格 SemVer 2.0 正则；`app_name` / `channel` 拒绝 Windows 保留名与尾随 `.-`；manifest 文件名走共享 `validate_manifest_name`（拒绝 `CON.json`、空格/尾随空白、路径分隔符）；manifest `exe` 走共享 `validate_exe_name`；bat 的 `from/to` 版本再次校验；下载目标路径必须位于 `download/` 内；manifest ≤ 1 MiB；下载受 `max_download_size` 硬上限约束（`manifest.size` 缺失时也按上限拦截）；zip 解压限制条目数（默认 20000）、单条目路径长度 ≤ 240 与总大小（默认 2 GiB），拒绝路径穿越、加密条目、符号链接、非常规文件、Windows 尾随点/空格、ADS 冒号、保留设备名、空段以及 Unicode NFC + casefold 归一后的重复条目。
- **替换事务**：替换前先备份到 `backup/<from>-<时间戳>_<pid>_<uuid>/`；覆盖失败自动回滚旧版，仅 `ok/backup_failed/rolled_back` 且 `AUTOSTART=1` 时重启；等待旧进程超时写 `status=wait_timeout` 并安全中止，不触碰安装目录；结果写入 `update_result.txt`，新版本首次启动通过 `consume_update_result()` 读取。结果行使用顶层 `>> "%RESULT%" echo ...` 且 `backup`/`log` 路径加引号，避免路径含 `&()` 破坏 bat 括号块。
- **并发与结果保留**：更新期间持有非阻塞 `instance.lock`，失败路径必释锁；`UpdateSession` 内调用公开 `download()/extract()` 复用已持有锁，install 成功后锁交给进程 atexit 直到退出；bat 通过 `apply_update_<stamp>.lock` 标识安装活动窗口，`cleanup()` 发现 24 小时内活动 apply 锁时跳过 staging/download 清理；`install()` 不提前消费上次结果或删除 `backup/`。
- **构造期校验**：`trusted_keys` 的 key_id 必须为 16 位小写 hex 且等于公钥指纹，公钥必须为 64 位 hex；`manifest_urls` 在构造时就校验协议，非法配置不会拖到第一次 `check()` 才暴露；Windows 盘符（`C:\...` / `D:/...`）按本地源处理，需显式 `allow_local_sources=True`。签名发布端 `key_id` 固定由公钥推导，不再接受自定义别名。
- **安装守卫**：`install()` / `download_and_install()` 要求 `sys.frozen` 为真，且 staging 只能是 `work_dir/staging` 或其子目录（拒绝 work_dir 根、download、backup），防止开发态误覆盖 venv 或把备份/下载目录 robocopy 进安装目录；`consume_update_result()` 记录 `last_install`，目标版本已安装成功但进程仍自报旧版本时停止自动更新，当前版本达到目标后自动清理标记。
- **验签顺序**：先对 manifest 原始字段验签，再做字段归一化，避免第三方 manifest 的大写 sha256/带空白 version 被误判；exe 名与客户端不一致时拒绝该源。
- **发布完整性校验**：GitHub 发布后用 Release API 校验该 tag 附件存在且大小一致（不依赖 `releases/latest` 别名）；Gitee 用 Contents API 校验仓库内 manifest 字节（不走 raw CDN）；同版本重发由 `--republish` 明确允许，低于现有版本必须显式 `--allow-downgrade`，`--force` 不再允许降级。
- **发布前版本单调（1.4.2）**：`publish_release.py` 在构建前抓取各源线上 manifest 版本（Gitee 走 Contents API），线上更高默认拒绝，`--allow-downgrade` 才放行；抓取失败默认失败（离线显式 `--offline-check`）；`bump_version.py` 默认拒绝降级与低于现存 `v*` tag 的版本；workflow 前置校验输入版本大于 `autoupdate.json` 当前版本，且发布成功后才创建/校验 tag（不移动已有 tag）。
- **抗回滚/冻结与过期（1.4.3）**：客户端支持 manifest `expires` 过期拒绝；硬拒绝基线只认已成功安装并消费的 `installed_version` / `installed_published_at`（`highest_seen_*` 只做告警，避免“看到过但未安装”的版本把后续正常更新永久卡死）；`published_at` 仅在 `consume_update_result(status=ok)` 时按 `pending_install` 推进；`channel` 隔离工作目录与 `state.json`；`allow_rollback=True` 仅人工应急且不降低水位，`reset_rollback_state()` 用于显式清空抗回滚水位。这是本地状态级缓解，不等同于 TUF 的离线元数据根/快照签名。
- **替换失败保护（1.4.3）**：唯一备份目录（不覆盖历史备份）；结果行记录带引号的 `backup=`/`log=`；`rollback_failed` 不自动启动 exe；`consume_update_result()` 消费 `rollback_failed` 后持久化 `state.json` 的 `install_halt` 并删除结果文件，之后 `install()` 仍拒绝新更新，必须人工恢复后调用 `clear_install_halt()` 解除；`cleanup()` 清理过期 bat/日志并保留最近 10 份日志，遇活动 apply 锁跳过中间产物清理。
- **下载与回读校验（1.4.3）**：`check()` 每次清空旧 `_manifest` 并提供结构化 `last_check_status`；`_download()` 重新校验版本高于当前、未过期、已安装水位与 `max_download_size`；GitHub 回读有 asset id 时下载附件比对字节，Gitee 回读校验 zip 附件存在与大小；manifest 上传/提交失败明确提示需立即重试；幂等 HTTP 请求对 429/5xx 做退避重试并尊重 `Retry-After`，POST 不重试；`--notes` 未传时保留已有 Release 说明，显式空字符串才清空。
- **附件替换与校验**：GitHub/Gitee 替换附件前尽量下载备份，上传失败尝试恢复旧包；exe/manifest 名称校验以 `app_updater.validate_exe_name` / `validate_manifest_name` 为唯一契约（拒绝 Windows 保留名、首尾空格/点、路径分隔符）；zip 重复条目按 Unicode NFC + casefold 检测，`make_release --fail-on-sensitive` 拒绝打包疑似配置/密钥文件。
- **未签名 manifest 不应用于外部分发**：`allow_unsigned=True` 只用于本地测试，客户端默认会拒绝未签名更新。

## 仍需你自行负责的部分

- 私钥（`tools/keygen.py` 生成的 64 位十六进制种子）必须离线保存或放入 CI Secret，**不能提交进仓库或打进客户端**；`init_project.py` 只读取私钥推导公钥，生成物不含私钥；`publish_release.py` 正式发布要求私钥存在并拒绝未签名发布。`keygen.py --force` 覆盖前会把旧私钥备份到 `<path>.bak.<时间戳>`（0600），并以 0600 临时文件原子替换。GitHub Actions 发布工作流从 `UPDATE_SIGN_KEY` secret（64 位 hex 或 base64 32 字节）恢复私钥到 `RUNNER_TEMP` 临时文件，经 `AUTOUPDATE_SIGN_KEY` 传入并在结束时 `always()` 删除；不要依赖手动把私钥放进 runner 工作目录。
- **密钥轮换流程与吊销限制**：生成新密钥后，先发布一版客户端让 `TRUSTED_KEYS` 同时包含新旧公钥，再用 `--sign-key new.key` 签名发布新版本，之后下一版客户端移除旧公钥。限制：客户端离线运行且没有在线吊销列表，**已泄露私钥无法远程立即吊销**——在用户升级到不含旧公钥的客户端之前，旧客户端仍会信任旧私钥签名的 manifest；应急可缩短 manifest `expires` 并尽快推送新客户端。`trusted_keys` 应只保留必要公钥，不要长期保留已退役 key。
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