# 安全策略（SECURITY）

本仓库是「能替换自身 exe 的自动更新器」，属于高安全敏感组件。请按下面的威胁模型与报告流程使用和反馈。

## 支持的版本

| 版本 | 支持状态 |
|---|---|
| 1.5.1 | 支持（当前版本；v1.5.0 质检整改：修复状态字段损坏时 `install()` 原生异常、`last_check_status` 告警实时同步、提权探测异常 fail-closed，并修正文档旧默认口径） |
| 1.5.0 | 建议升级到 1.5.1（新增 `UpdatePolicy` 三档策略，默认 `balanced`：elevated / 受保护目录 / 回滚水位改为仅告警不阻断；安全敏感场景请显式 `policy="strict"` 恢复 v1.4.7 硬拒绝） |
| 1.4.7 | 建议升级到 1.5.1（v1.5.0 默认行为放宽，升级前请确认是否需要 `policy="strict"`；1.4.7 保留重启工作目录、cmd 引号、URL 脱敏、UTF-8 bat 等修复） |
| 1.4.6 | 建议升级到 1.5.1（缺少 1.4.7 的修复；v1.5.0 默认不再硬拒绝提权/受保护目录/回滚水位，需要旧严格行为用 `policy="strict"`） |
| 1.4.5 | 建议升级到 1.5.1（缺少 1.4.6/1.4.7 的发布打包与运行期安全加固） |
| ≤ 1.4.4 | 建议升级到 1.5.1（缺少备份保留、GitHub 通道过滤/版本分页、apply 锁安装互斥、发布预检与多通道脚手架等） |

## 安全模型（1.2.1 起；1.4.7 延续并加固；1.5.0 引入可配置拒绝策略；1.5.1 内部质检整改）

- **更新拒绝策略（1.5.0；1.5.1 质检整改）**：`AutoUpdater(..., policy=...)` 控制三项易误伤检查：`elevated_install`（管理员/elevated 进程自更新）、`protected_install_dir`（Program Files / SystemRoot 等目录名检查）、`rollback_guard`（低于已安装水位或 `published_at` 回退的候选/下载/安装复核）。每项可取 `block` / `warn` / `allow`。**默认 `balanced` 全部为 `warn`：不阻断、仅输出 `[policy][warn]` 并记录到 `get_policy_warnings()` / `last_check_status["policy_warnings"]`（1.5.1 起直接读取 `last_check_status` 属性也实时包含 `download()`/`install()` 阶段告警）**。提权状态探测异常时按 elevated 处理（fail-closed，`strict` 下拒绝、`balanced` 下告警）。注意：`balanced` 下管理员进程仍可能在用户可写工作目录运行替换脚本，存在本地提权/脚本劫持风险面；安全敏感、企业管控或需要与 v1.4.7 完全一致时请显式 `policy="strict"`（三项均 `block`）。受保护目录在 `warn` 下仍受目录可写性探测与磁盘检查约束；抗回滚水位在 `warn`/`allow` 下不降低，仅放行当前候选。签名/完整性/zip/URL/过期/大小上限/磁盘/可写性/`install_halt`/防循环/并发锁等安全底线不在策略可配置范围，始终保持强制拒绝。
- **信任根在客户端**：客户端内置 `trusted_keys`（Ed25519 公钥映射），`check()` 先验签再比较版本；manifest 任一字段被改、签名缺失、`key_id` 未知都会拒绝该源。
- **传输**：远程更新源默认只允许 `https`；HTTP 重定向逐跳校验并拒绝 https→http 降级，请求使用 `Accept-Encoding: identity`；`http`、`file://`、UNC、本地盘符必须显式开启 `allow_insecure_http` / `allow_local_sources`，仅用于本地自测或内网。
- **完整性**：`sha256` 必填（64 位十六进制），下载强制校验；`size` 提供时同时校验。
- **输入校验**：`version` / `current_version` 使用严格 SemVer 2.0 正则；`app_name` / `channel` 拒绝 Windows 保留名与尾随 `.-`，`channel` 入口统一 `lower()` 归一，`_safe_name` 不再裁剪下划线（`MyApp` 与 `MyApp_` 目录隔离）；manifest 文件名走共享 `validate_manifest_name`（仅 `[A-Za-z0-9._-]+\.json`，拒绝 `CON.json`、任意空格/非法字符、路径分隔符）；manifest `exe` 走共享 `validate_exe_name`；bat 的 `from/to` 版本再次校验；下载目标路径必须位于 `download/` 内；manifest ≤ 1 MiB；下载受 `max_download_size` 硬上限约束（`manifest.size` 缺失时也按上限拦截）；zip 解压限制条目数（默认 20000）、单条目路径长度 ≤ 240 与总大小（默认 2 GiB），拒绝路径穿越、加密条目、符号链接、非常规文件、Windows 非法字符 `* ? " < > |`、前导/尾随空格、尾随点、ADS 冒号、保留设备名、空段以及 Unicode NFC + casefold 归一后的重复条目。
- **替换事务（1.4.5）**：覆盖命令为 `robocopy /E /IS`，**不再使用 `/PURGE`**，安装目录内不在更新包中的文件会保留（同路径文件仍会被新包覆盖）；仅失败回滚时对备份使用 `/PURGE` 恢复替换前精确状态。替换前先备份到 `backup/<from>-<时间戳>_<pid>_<uuid>/`；覆盖失败自动回滚旧版，仅 `ok/backup_failed/rolled_back` 且 `AUTOSTART=1` 时重启；等待旧进程超时写 `status=wait_timeout` 并安全中止，不触碰安装目录；结果写入 `update_result.txt`，新版本首次启动通过 `consume_update_result()` 读取；成功时保留最近 `backup_keep_count`（默认 3，1..50）份备份并仅清理更旧备份，`install_halt` 与未消费结果引用的备份受保护。结果行使用顶层 `>> "%RESULT%" echo ...` 且 `backup`/`log` 路径加引号，避免路径含 `&()` 破坏 bat 括号块。
- **并发与结果保留**：更新期间持有非阻塞 `instance.lock`，失败路径必释锁；`UpdateSession` 内调用公开 `download()/extract()` 复用已持有锁，install 成功后锁交给进程 atexit 直到退出；bat 通过 `apply_update_<stamp>.lock` 标识安装活动窗口，`_active_apply_locks()` 统一判定 24 小时内活动锁：`cleanup()` 遇活动锁跳过 staging/download 清理，`_check_install_preconditions()` 遇活动锁直接拒绝新安装；`_install()` 用 `os.open(O_CREAT|O_EXCL)` 原子创建自己的锁文件（写 pid/started_at），并发竞争只有一个成功，bat 启动失败清理锁；`install()` 不提前消费上次结果或删除 `backup/`。
- **构造期校验**：`trusted_keys` 的 key_id 必须为 16 位小写 hex 且等于公钥指纹，公钥必须为 64 位 hex；`manifest_urls` 在构造时就校验协议，非法配置不会拖到第一次 `check()` 才暴露；Windows 盘符（`C:\...` / `D:/...`）按本地源处理，需显式 `allow_local_sources=True`。签名发布端 `key_id` 固定由公钥推导，不再接受自定义别名。
- **安装守卫**：`install()` / `download_and_install()` 要求 `sys.frozen` 为真，且 staging 只能是 `work_dir/staging` 或其子目录（拒绝 work_dir 根、download、backup），防止开发态误覆盖 venv 或把备份/下载目录 robocopy 进安装目录；`consume_update_result()` 记录 `last_install`，目标版本已安装成功但进程仍自报旧版本时停止自动更新，当前版本达到目标后自动清理标记。
- **验签顺序**：先对 manifest 原始字段验签，再做字段归一化，避免第三方 manifest 的大写 sha256/带空白 version 被误判；exe 名与客户端不一致时拒绝该源。
- **发布与运行期加固（1.4.6）**：`make_release.py` 对 `keys/`、`*.key`、`*.pem`、`*.p12`、`*.pfx`、`*.jks`、`*.kdbx`、`.env*`、`id_rsa`/`id_ed25519`、`.key.bak.*` 等密钥/凭据文件无条件拒绝打包；`publish_release.py` 默认传入 `--fail-on-sensitive`，配置/数据文件（`.json/.ini/.yaml/.db` 等）同样默认硬拒绝。发布脚本日志统一脱敏 URL（去掉 userinfo/query/fragment），不输出签名 URL 或访问 token。1.4.6/1.4.7 的 `AutoUpdater` 默认拒绝在管理员/elevated 进程执行自更新（`allow_elevated_install=False` 可显式覆盖，但须自行保证工作目录 ACL 仅当前用户可写）；1.5.0 起默认 `balanced` 改为告警放行，`policy="strict"` 或显式 `allow_elevated_install=False` 可恢复拒绝；Windows 通过绝对路径 `%SystemRoot%\System32\cmd.exe` 且在 `System32` 目录启动批处理，避免用户可写目录中的同名程序劫持；批处理用 `/d /s /c ""<bat>""` 字符串命令行传参（路径含 `&`/空格不会被截断），重启 exe 时用 `start "" /D "%APPDIR%"` 恢复安装目录为工作目录；UTF-8 首选编码下写出 bat 会补 `chcp 65001`；请求失败日志（含 `_http_request`）同样剥离 userinfo/query/fragment 并保留 IPv6 方括号。纯 Python Ed25519 验签与 `trusted_keys` 构造期均拒绝恒等点/低阶小群公钥。发布 workflow 固定 action commit SHA 与 PyInstaller 版本，签名私钥仅在测试/构建/dry-run 完成后恢复并在 `always()` 删除。`keygen.py` 在 Windows 使用 `icacls` 收紧私钥 ACL，并在失败时显式告警。
- **发布完整性校验**：GitHub 发布后用 Release API 校验该 tag 附件存在且大小一致（不依赖 `releases/latest` 别名）；Gitee 用 Contents API 校验仓库内 manifest 字节（不走 raw CDN）；同版本重发由 `--republish` 明确允许，低于现有版本必须显式 `--allow-downgrade`，`--force` 不再允许降级。
- **发布前版本单调（1.4.2 / 1.4.4）**：`publish_release.py` 在构建前抓取各源线上 manifest 版本（Gitee 走 Contents API），线上更高默认拒绝，`--allow-downgrade` 才放行；抓取失败默认失败（离线显式 `--offline-check`）；GitHub 有 token 时按 manifest 附件归属通道并分页枚举 Release：只纳入同名 manifest 附件的 Release（不回退 tag），稳定清单 `latest.json` 跳过 prerelease 与预发布 tag，beta 清单只看同名附件；`bump_version.py` 默认拒绝降级与低于现存 `v*` tag 的版本；workflow 前置校验输入版本大于当前配置版本，且发布成功后才创建/校验 tag（不移动已有 tag），`notes` 留空不传 `--notes` 以保留旧说明。
- **抗回滚/冻结与过期（1.4.3；1.5.0 可配置）**：客户端支持 manifest `expires` 过期拒绝；水位基线只认已成功安装并消费的 `installed_version` / `installed_published_at`（`highest_seen_*` 只做告警，避免“看到过但未安装”的版本把后续正常更新永久卡死）；`published_at` 仅在 `consume_update_result(status=ok)` 时按 `pending_install` 推进；`channel` 隔离工作目录与 `state.json`。1.5.0 起 `rollback_guard` 默认 `warn`（疑似回滚候选/下载/安装复核仅告警放行，不降低水位），`policy="strict"` 恢复 v1.4.7 硬拒绝（`rollback_blocked` / 原错误），`allow_rollback=True` 或 `rollback_guard="allow"` 仅用于人工应急且不降低水位，`reset_rollback_state()` 用于显式清空抗回滚水位。这是本地状态级缓解，不等同于 TUF 的离线元数据根/快照签名。
- **替换失败保护（1.4.3 / 1.4.4 / 1.4.5）**：唯一备份目录（不覆盖历史备份）；`consume_update_result(status=ok)` 与 `cleanup()` 保留最近 `backup_keep_count` 份备份（默认 3），不删除本轮成功备份，不清理 `install_halt`/未消费结果引用目录；结果行记录带引号的 `backup=`/`log=`；`rollback_failed` 不自动启动 exe；`consume_update_result()` 消费 `rollback_failed` 后持久化 `state.json` 的 `install_halt` 并删除结果文件，之后 `install()` 仍拒绝新更新，必须人工恢复后调用 `clear_install_halt()` 解除；`cleanup()` 清理过期 bat/日志并保留最近 10 份日志，遇活动 apply 锁跳过中间产物清理；`install()` 前置检查同样拒绝已有活动 apply 锁的并发安装。
- **下载与回读校验（1.4.3）**：`check()` 每次清空旧 `_manifest` 并提供结构化 `last_check_status`；`_download()` 重新校验版本高于当前、未过期、已安装水位与 `max_download_size`；GitHub 回读有 asset id 时下载附件比对字节，Gitee 回读校验 zip 附件存在与大小；manifest 上传/提交失败明确提示需立即重试；幂等 HTTP 请求对 429/5xx 做退避重试并尊重 `Retry-After`，POST 不重试；`--notes` 未传时保留已有 Release 说明，显式空字符串才清空。
- **附件替换与校验（1.4.4）**：GitHub/Gitee 替换附件前尽量下载备份，上传失败尝试恢复旧包（最多 2 次重试），恢复失败或 manifest 未上传/提交时明确提示“需立即重试同版本发布”；GitHub Release/附件与线上版本列表分页读取（per_page=100）；Gitee manifest 提交 409/422 会刷新最新 sha 重试一次，内容一致则幂等跳过；发布预检在构建前复用 `make_release.py` 的 URL 模板/时间/MinVer 校验，非法配置时 `release/` 零产物；`_verify_manifest_url` 内部请求 `retries=1` 避免与外层重试叠加，`Retry-After` 支持秒数与 HTTP-date；exe/manifest 名称校验以 `app_updater.validate_exe_name` / `validate_manifest_name` 为唯一契约；zip 重复条目按 Unicode NFC + casefold 检测；`make_release --fail-on-sensitive` 与 `publish_release.py` 默认拒绝疑似配置/数据文件，密钥/凭据文件无论是否开启该选项都直接拒绝打包。
- **未签名 manifest 不应用于外部分发**：`allow_unsigned=True` 只用于本地测试，客户端默认会拒绝未签名更新。

## 仍需你自行负责的部分

- 私钥（`tools/keygen.py` 生成的 64 位十六进制种子）必须离线保存或放入 CI Secret，**不能提交进仓库或打进客户端**；`init_project.py` 只读取私钥推导公钥，生成物不含私钥；`publish_release.py` 正式发布要求私钥存在并拒绝未签名发布。`keygen.py --force` 覆盖前会把旧私钥备份到 `<path>.bak.<时间戳>`（POSIX 0600；Windows 通过 `icacls` 尝试移除继承并仅授权当前用户，失败会告警），临时文件与目标文件同样收紧权限；`.gitignore` 与脚手架已忽略 `*.key.bak.*`、`.env*`、`*.pem`、`*.p12`、`*.pfx`。GitHub Actions 发布工作流仅在测试、构建与 dry-run 全部完成后才从 `UPDATE_SIGN_KEY` secret（64 位 hex 或 base64 32 字节）恢复私钥到 `RUNNER_TEMP` 临时文件，经 `AUTOUPDATE_SIGN_KEY` 传入发布步骤并在结束时 `always()` 删除；不要依赖手动把私钥放进 runner 工作目录。
- **密钥轮换流程与吊销限制**：生成新密钥后，先发布一版客户端让 `TRUSTED_KEYS` 同时包含新旧公钥，再用 `--sign-key new.key` 签名发布新版本，之后下一版客户端移除旧公钥。限制：客户端离线运行且没有在线吊销列表，**已泄露私钥无法远程立即吊销**——在用户升级到不含旧公钥的客户端之前，旧客户端仍会信任旧私钥签名的 manifest；应急可缩短 manifest `expires` 并尽快推送新客户端。`trusted_keys` 应只保留必要公钥，不要长期保留已退役 key。
- `GITHUB_TOKEN` / `GITEE_TOKEN` 只放本地环境变量或 CI Secret；它们用于向更新源写 Release/文件，权限按最小范围授予，不得写入 `autoupdate.json` 或客户端配置。
- 客户端 exe 的代码签名（Authenticode）需在 CI/发布流程里完成，可通过 `AutoUpdater(..., exe_verifier=...)` 在解压后校验签名者指纹。未做 Authenticode 签名时，SmartScreen/杀毒软件可能拦截。
- Gitee OpenAPI 令牌通过 query string 传递（平台要求）；请只在可信本机/CI 网络使用，避免经会记录 URL 的代理访问；发布脚本自身的请求错误、manifest 回读与线上版本检查日志都已剥离 URL 的 userinfo/query/fragment。
- GitHub `releases/latest` 不包含 prerelease：beta 版本不要只承诺 GitHub latest 源，应使用 Gitee/static 或独立 manifest 地址；发布脚本会告警。
- 托管平台账号请开启 2FA、分支保护与 tag 保护；Gitee 镜像使用独立 deploy key（只写该仓库）。

## 私密报告漏洞

请**不要**在公开 Issue 中披露可利用细节。通过以下方式私信维护者：

- GitHub：在仓库主页通过维护者资料页公开邮箱联系（或使用 GitHub Security Advisory 的私密报告入口）；
- Gitee：通过维护者 `zqcharlie9` 的主页联系方式。

报告请包含：影响版本（`app_updater.__version__`）、复现步骤、manifest/zip 样本（如可）、预期影响。我们会在确认后 72 小时内回复，并在修复发布后在 `CHANGELOG.md` 致谢（如你愿意）。