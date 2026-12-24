# Changelog

本文件记录所有重要变更。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本遵循语义化版本。

## [1.5.1] - 2026-12-24

内部质检整改（修复 v1.5.0 质检报告 QA-01～QA-04，保持 `balanced` 默认策略不变）：

- **P2 文档口径修正（QA-01）**：更新 `SKILL.md` 中仍描述 v1.4.7「默认拒绝管理员/elevated」「硬拒绝回退 manifest」的旧表述，改为默认 `balanced` 仅告警、`policy="strict"`/显式旧参数才硬拒绝；`docs/技术方案.md` 历史验收段补充 v1.5.0 默认变更说明，避免与当前行为冲突。
- **P3 `install()` 状态字段容错（QA-02）**：`_install()` 中 `installed_published_at` 解析增加 `TypeError`/`ValueError` 兜底（非法值按缺失处理），与 `check()`/`_download()` 保持一致，不再向调用方泄漏原生 `ValueError`。
- **P3 告警可观测性一致（QA-03）**：`last_check_status` 改为只读 property（内部 `_last_check_status`），读取属性与 `get_last_check_status()` 均实时附带当前 `policy_warnings`（含 `download()`/`install()` 阶段告警）；告警仍写入日志并通过 `get_policy_warnings()` 返回副本。
- **P3 提权探测 fail-closed（QA-04）**：`_is_process_elevated()` 在 Windows API 探测异常时按 elevated 处理（`strict` 拒绝、`balanced` 告警后继续），不再因探测失败静默放行管理员边界。
- **测试与文档**：新增 3 项回归测试（提权探测异常 fail-closed、损坏 `installed_published_at` 状态、`last_check_status` 属性含安装期告警），并更新受模拟 Windows 影响的既有测试 mock；全量测试 205 项（202 通过、3 项 Windows-only 跳过），`ruff check .`、`tools/self_test.py` 通过，coverage 总覆盖率 84%；同步更新 README/SECURITY/SKILL/docs/复用指南/docs/技术方案、`pyproject.toml` 与 `autoupdate.example.json` 版本为 1.5.1。

## [1.5.0] - 2026-12-24

更新拒绝策略可配置化（默认从 v1.4.7 的全硬拒绝调整为 `balanced`：易误伤项仅告警不阻断）：

- **新增 `UpdatePolicy` / `resolve_policy`**：`AutoUpdater(..., policy=...)` 支持预设 `"balanced"`（默认）、`"strict"`（恢复 v1.4.7 全硬拒绝）、`UpdatePolicy` 实例或规则字典；规则键为 `elevated_install` / `protected_install_dir` / `rollback_guard`，取值为 `"block"` / `"warn"` / `"allow"`（大小写不敏感，非法值/未知键在构造期抛 `ValueError`）；部分字典未写键按 `balanced` 默认 `"warn"` 合并。
- **三处易误伤规则纳入策略**：
  - `elevated_install`：默认 `warn`，管理员/elevated 进程安装时继续并输出 `[policy][warn] elevated_install`；`strict` 保持原文案拒绝。
  - `protected_install_dir`：默认 `warn`，Program Files / SystemRoot 等受保护目录仅告警，后续可写性探测与磁盘检查保持强制；`strict` 保持原文案拒绝。
  - `rollback_guard`：默认 `warn`，check/download/install 三处对低于已安装水位或 `published_at` 回退的候选/包放行并告警，水位不降低；`strict` 仍返回 `rollback_blocked` / 抛原错误。
- **告警可观测**：新增 `AutoUpdater.get_policy_warnings()`（返回副本）、`AutoUpdater.policy` 只读属性；告警同时写入日志与 `last_check_status["policy_warnings"]`（非空时出现），下一次 `check()` 开头清空。
- **向后兼容**：`allow_elevated_install` / `allow_rollback` 默认值改为 `None`（未传时沿用 `policy`，默认 `warn`）；显式 `True/False` 仍映射 `allow/block` 且优先级高于 `policy`；属性读写改为 property 保持旧代码可用。要保持 v1.4.7 行为请显式 `policy="strict"`。
- **安全底线不变**：Ed25519 验签/低阶公钥、sha256/size、zip 校验、URL/过期/大小上限、frozen/staging/可写性/磁盘、`install_halt`、防循环 `install_not_effective`、并发实例与 apply 锁仍强制拒绝。
- **脚手架与示例**：`init_project.py` 生成的 `autoupdate_config.py` 增加 `UPDATE_POLICY = "balanced"`，接入说明/示例透传 `policy=getattr(cfg, "UPDATE_POLICY", "balanced")`；`examples/main_with_autoupdate.py` 同步透传。
- **文档**：README、SECURITY、SKILL、docs/复用指南、docs/技术方案同步策略说明、默认值差异与迁移建议；`pyproject.toml` / `autoupdate.example.json` 版本更新为 1.5.0。
- **测试与发布**：新增 17 项策略回归测试（`UpdatePolicyTests`）与脚手架策略断言；全量测试 202 项（199 通过、3 项 Windows-only 跳过），`ruff check .`、`tools/self_test.py` 通过，coverage 总覆盖率 84%；打包完整源码 zip `win-auto-update-v1.5.0.zip`，并同步 GitHub/Gitee 的 `main`、`v1.5.0` tag 与 Release。

## [1.4.7] - 2026-12-22

质检整改（下载地址占位符、日志脱敏残留、重启工作目录、cmd 传参引号、发布参数校验、版本同步保真）：

- **`{name}` 占位符下载地址不再重复文件名（P2）**：`make_release.py --url-base` / `zip_url_base` 使用 `{name}`（或显式写出 zip 文件名）时，渲染结果本身就是完整下载地址；此前会再追加一遍 `/App-<ver>-<platform>.zip`，manifest `url` 文件名重复、客户端下载 404。未包含文件名（目录前缀）时仍自动追加。
- **请求失败日志补齐 URL 脱敏（P2）**：`publish_release._http_request` 的失败/异常日志改用 `_redact_url`（此前只按 `?` 截断，未去掉 `user:pass@` 也未去 fragment，与 SECURITY 声明不一致）；`_redact_url` 与 `app_updater._redact` 对 IPv6 字面量保留方括号（`https://[::1]:8443/...`），不再输出畸形地址。
- **自更新重启后的工作目录（P2）**：`cmd.exe` 在 `System32` 目录启动后，bat 的 `start "" "%APPDIR%\%EXENAME%"` 未指定 `/D`，新进程继承 `C:\Windows\System32` 作为工作目录（非管理员不可写、相对路径读写会失败）；三个重启分支改为 `start "" /D "%APPDIR%" ...`，恢复以安装目录为工作目录。
- **cmd 传参兼容含 `&` 的路径（P2）**：`_install()` 启动替换脚本由 list 参数改为字符串命令行 `"<cmd.exe>" /d /s /c ""<bat>""`（新增 `app_updater._apply_cmdline`）；list2cmdline 的 `\"` 转义不被 cmd.exe 识别，用户名目录含 `&` 时批处理路径会被 `&` 截断。
- **UTF-8 首选编码下 bat 补 `chcp 65001`（P3）**：`_write_bat` 在首选编码返回 UTF-8（Python UTF-8 模式 / UTF-8 系统区域）时此前会写出不含 `chcp` 的 UTF-8 bat，cmd 仍按 OEM 代码页解析导致中文路径乱码；现在只要最终写入编码是 UTF-8 就补 `chcp 65001 >nul`。
- **`--source` 空值/逗号不再静默成功（P3）**：`publish_release.py --source ""` / `--source ","` 此前什么都不发布却打印“完成”并返回 0；现在直接报错“未选择任何有效源”。`sources` 中含非对象项会在 `--source` 过滤前给出明确错误，不再抛 AttributeError。
- **`bump_version.py` 同步 pyproject 保真（P3）**：只替换版本值本身，保留行尾注释与 CRLF/LF 原换行，不再把 `version = "1.0.0"  # comment` 改写后丢掉注释或把该行变成 LF。
- **脚手架 `self_test.py` 在工程根目录失败（P2）**：`init_project --with-ci` 生成的工程根目录存在 `autoupdate.json` 时，`python tools/self_test.py` 里的 `make_release` 会自动读取该配置的 `app.exe`（如 `App.exe`），与自测夹具 `MyApp.exe` 冲突报“目录 …/dist 下没有 App.exe”；`self_test.py` 现在显式传入 `--exe MyApp.exe`，并新增“生成工程后从根目录运行 self_test”回归。
- **keygen 输出措辞（P3）**：权限未能自动收紧时不再误报“已限制为当前用户访问”。
- **测试与发布**：新增 11 项回归测试；全量测试 185 项（182 通过、3 项 Windows-only 跳过），`ruff check .`、`tools/self_test.py` 通过；GitHub/Gitee 同步 `main`、`v1.4.7` tag 与 Release，提供完整源码 zip。

## [1.4.6] - 2026-12-22

安全审计整改（覆盖密钥泄漏、发布日志凭据、提权边界、workflow 供应链与 Ed25519 公钥校验）：

- **发布打包密钥/凭据强制拒绝**：`make_release.py` 识别 `keys/`、`*.key`、`*.pem`、`*.p12`、`*.pfx`、`*.jks`、`*.kdbx`、`.env*`、`id_rsa`/`id_ed25519` 等密钥类文件及 `.key.bak.*` 备份，无论是否加 `--fail-on-sensitive` 都直接拒绝打包；`publish_release.py` 构建参数固定传入 `--fail-on-sensitive`，同时对配置/数据文件（`.json/.ini/.yaml/.db` 等）默认硬拒绝；修复 `SECURITY.md`/README 与实现不一致。
- **发布日志 URL 脱敏**：`publish_release._verify_manifest_url` / `_fetch_online_version` 的成功与失败输出统一使用 `_redact_url`，去除 userinfo/query/fragment，避免静态源签名参数、SAS token 等进入 CI/终端日志。
- **提权与命令劫持防护**：`AutoUpdater` 默认拒绝以管理员/elevated 进程执行自更新（新增 `allow_elevated_install=False` 显式开关及说明）；Windows 安装脚本改用绝对路径 `%SystemRoot%\System32\cmd.exe` 并在 `System32` 目录启动，避免用户可写工作目录里的同名 `cmd.exe`/工具被劫持。
- **workflow 供应链与私钥暴露窗口**：CI/mirror/publish workflow 固定 `actions/checkout`、`actions/setup-python`、`actions/upload-artifact` 到 commit SHA，发布示例固定 PyInstaller/pip 版本；签名私钥恢复步骤后移到测试、构建和 dry-run 之后，仅在正式发布前恢复并在 `always()` 删除。
- **密钥文件卫生**：`keygen.py` 输出/备份增加当前用户 ACL 收紧（Windows 使用 `icacls`，失败明确告警）；`.gitignore` 与脚手架忽略 `*.key.bak.*`、`.env*`、`*.pem`、`*.p12`、`*.pfx`。
- **Ed25519 低阶公钥拒绝**：验签与 `trusted_keys` 构造期拒绝恒等点及阶 2/4/8 低阶公钥，避免异常公钥导致非预期验签。
- **测试与文档**：新增密钥打包拒绝、URL 脱敏、workflow 固定版本/私钥后置、低阶公钥、提权拒绝与绝对 cmd 断言；更新 README/SKILL/SECURITY/docs/技术方案与验收清单。

## [1.4.5] - 2026-12-21

修复复查报告 Q1（P0）：自动更新 `robocopy /PURGE` 会删除安装目录里的非程序文件，且更新成功后备份一起清除。

### 修复
- **安装目录包外文件保留**：`updater/app_updater.py` 的覆盖命令从 `robocopy "%STAGING%" "%APPDIR%" /E /PURGE /IS` 改为 `/E /IS`（不使用 `/PURGE`），只覆盖更新包内同名文件，保留安装目录里不在更新包中的文件；仅失败回滚继续使用 `/PURGE` 从备份恢复替换前精确状态并清理半成品新增文件。
- **成功更新不再删除本轮备份**：新增 `AutoUpdater(..., backup_keep_count=3)`（1..50 校验）；`consume_update_result(status=ok)` 与 `cleanup()` 仅清理超出保留份数的更旧备份，保留最近 N 份整目录备份供恢复；`install_halt` 与未消费 `update_result.txt` 引用的备份受保护，失败结果不会触发备份清理。
- **脚手架与示例**：`init_project.py` 生成的 `autoupdate_config.py` 增加 `BACKUP_KEEP_COUNT = 3`，接入说明与 `examples/main_with_autoupdate.py` 透传 `backup_keep_count`。
- **文档同步**：README/SKILL/SECURITY/docs 复用指南/技术方案更新覆盖语义、备份保留策略、风险与限制及 v1.4.5 验收清单；明确不再自动清理旧版本废弃程序文件、备份会占用磁盘。

### 测试与发布
- 新增回归测试：覆盖模板断言更新命令不含 `/PURGE`（回滚保留）；成功结果保留本轮备份、按 `backup_keep_count` 轮转旧备份；`rollback_failed`/`install_halt`/未消费结果保护备份；`backup_keep_count` 非法值校验；Windows 冒烟断言 `old_only.txt` 更新后仍存在；脚手架 `BACKUP_KEEP_COUNT` 断言。
- 全量测试 168 项（165 通过、3 项 Windows-only 跳过），`ruff check .` 通过，`tools/self_test.py` 通过；`init_project --with-ci` 生成工程独立运行测试通过。
- 按长期约定更新版本到 1.4.5，本地 commit/tag、同步 GitHub/Gitee `main`、双端创建 `v1.4.5` tag 与 Release，并提供完整源码 zip。

## [1.4.4] - 2026-12-21

按《win-auto-update v1.4.3 七次复查报告》完成 P1/P2 整改，同步文档并打包发布 GitHub/Gitee。

### 修复与加固（P1）
- **P1-1 GitHub 线上版本检查按 manifest/通道过滤**：`publish_release._github_online_versions` 分页读取全部 Release（`per_page=100` 循环），只纳入资产列表存在同名 manifest 附件的 Release，找不到附件不再回退 tag（纯源码 tag Release 忽略）；稳定清单 `latest.json` 额外跳过 `prerelease=True` 或 tag 带 SemVer 预发布后缀的 Release；beta 清单 `latest-beta.json` 只看同名附件。新增 `app_updater.manifest_channel()` / `is_stable_channel_manifest()`。发 stable 1.4.4 不再被 1.5.0-beta.1 拦截。
- **P1-2 发布预检与构建规则统一**：`make_release.py` 抽出共享 `validate_url_template`（占位符白名单 `{version}/{tag}/{name}`，http(s) 带 netloc、无 query/fragment）、`normalize_utc_timestamp_arg`、`validate_release_time_args`、`validate_min_version`；`publish_release.main` 在构建/写盘前校验全部源的 `zip_url_base`、`--expires`、`--min-version`（复用同一函数），第 2 个源配置非法时 `release/` 下不会出现任何新文件。
- **P1-3 发布 workflow notes 不再无条件传空串**：`examples/workflows/publish-release.yml` 的 Dry run / Publish 步骤仅在 `NOTES` 非空时追加 `--notes`；留空保留线上已有 Release 说明，填写才覆盖；输入说明已更新。
- **P1-4 `init_project --with-ci` 按前缀参数化**：workflow 增加 `CONFIG_JSON` / `CLIENT_CONFIG` 环境变量，校验/同步版本/提交/发布/回读均使用实际配置与客户端文件名，`bump_version.py` 与 `publish_release.py` 调用带 `--config "$env:CONFIG_JSON"`；`_render_scaffold` 按 config/client/guide 精确替换；`SECURITY.md` / `README.md` 使用实际 `AUTOUPDATE_<PREFIX>.md` 等名称；meta 记录 `client_name` / `guide_name` 供 `--upgrade` 使用。
- **P1-5 install 与活动 apply 锁互斥**：新增共享 `_active_apply_locks()`（24h 内 `apply_update_*.lock`）；`_check_install_preconditions` 检测到活动锁直接拒绝；`_install` 用 `os.open(O_CREAT|O_EXCL)` 原子创建自己的锁并写入 pid/时间，创建失败或启动 bat 失败清理锁；`cleanup()` 复用同一判定。

### 修复与加固（P2）
- **P2-1 zip 条目名校验**：`_validate_zip_member_name` 额外拒绝 Windows 非法字符 `* ? " < > |`、前导/尾随空格与尾随点。
- **P2-2 manifest 文件名收紧**：`validate_manifest_name` 改为 `^[A-Za-z0-9._-]+\.json$` 拒绝内部空格与任意非法字符；`init_project` 移除重复正则并复用共享校验。
- **P2-3 work_dir 与 channel 归一**：`_safe_name` 不再 `strip("_")`，`MyApp` 与 `MyApp_` 使用不同工作目录；`channel` 统一 `lower()` 归一（`Stable`/`stable` 共享目录且 state 统一写 `stable`）。
- **P2-4 bump 原子写入**：`_atomic_write` 改用 `NamedTemporaryFile` + 含 pid/uuid 的临时名 + `fsync` + `os.replace`，异常清理临时文件。
- **P2-5 init_project 校验与升级计划**：`--branch` 与发布端一致拒绝 `..`、`//`、首尾 `/`；`--upgrade --print-only` 遇本地冲突时打印“将更新/将保留本地修改”完整计划并 exit 0，不写文件。
- **P2-6 Gitee manifest 提交冲突重试**：PUT 返回 409/422 时重新 GET 最新 sha 并重试一次；若线上内容已与本地一致则幂等跳过。
- **P2-7 发布分页与附件恢复**：`publish_github` 附件列表与 `_github_online_versions` 均分页读取；替换附件失败恢复旧字节重试 2 次，恢复失败时输出“需立即重试同版本发布”指引；Gitee 恢复旧附件同样重试 2 次并在失败时明确提示。
- **P2-8 回读重试与 Retry-After**：`_verify_manifest_url` 内部请求 `retries=1`，避免与外层 5 次重试叠加；`Retry-After` 同时支持秒数与 HTTP-date（`parsedate_to_datetime`）。
- **P2-9 非 frozen 环境 exe_name 提示**：`AutoUpdater` 未显式传 `exe_name` 且推导值非法时，报错补充“非 frozen 环境请显式传入 exe_name='YourApp.exe'”。
- **P2-10 CI 与自测**：模板 `ci.yml` 与脚手架 `ci.yml` 启用 `coverage` 并设 `--fail-under=80`；脚手架 CI matrix 扩展为 Python 3.11 + 3.12；`tools/self_test.py` 覆盖 `UpdateSession` 与临时目录 `publish_release --dry-run`。
- **P2-11 文档同步**：README/SECURITY/SKILL/docs 复用指南/技术方案/CHANGELOG 更新测试数量、manifest 空格规则、notes 语义、v1.4.4 验收清单。
- **P2-12 双仓镜像**：`.github/workflows/mirror-gitee.yml` 缺 `GITEE_*` 改为失败而非告警跳过；分支/标签不再 `--force`，tag 已存在指向不同则失败告警，推送后 `git ls-remote gitee` 校验一致；README 显著位置写明 GitHub 是唯一事实源、Gitee 为镜像、PR 提交 GitHub。

### 测试与发布
- 新增第七次复查回归测试：manifest 名称/通道映射、zip 非法字符、work_dir 防碰撞、channel 归一、exe_name 提示、活动 apply 锁与 O_EXCL 创建；共享 URL 模板/时间/min-version 校验、bump 原子写入；GitHub 版本过滤与分页、stable 1.4.4 不被 beta 1.5.0 拦截、发布预检失败零产物、workflow notes/config 参数化、beta 脚手架 CI 与验证片段、branch 校验与 print-only 计划、Gitee sha 冲突重试、GitHub 分页/恢复失败、Retry-After HTTP-date、回读不叠加重试、镜像 workflow 与 CI 断言。
- 全量测试 164 项（161 通过、3 项 Windows-only 跳过），`ruff check .` 通过，`tools/self_test.py` 通过；`init_project --with-ci` 生成工程独立测试同步通过。
- 按长期约定更新版本到 1.4.4，本地 commit/tag、同步 GitHub/Gitee `main`、双端创建 `v1.4.4` tag 与 Release，并提供完整源码 zip。

## [1.4.3] - 2026-12-21

按《win-auto-update 六次复查与全面优化建议》完成 P1/P2/P3 整改，并按要求同步打包发布源码版本（GitHub/Gitee tag + Release）。

### 修复与加固（P1）
- **P1-1 回滚失败持久化暂停**：`consume_update_result()` 遇到 `status=rollback_failed` 后把 `install_halt` 写入 `state.json` 并删除结果文件；即使结果文件已被消费，`install()` 仍读取 state 拒绝新更新，直到调用 `clear_install_halt()` 人工确认。bat 仅 `ok/backup_failed/rolled_back` 且 `AUTOSTART=1` 时重启，`rollback_failed` 永不自动启动。
- **P1-2 抗回滚水位与通道路由**：硬拒绝基线只认已成功安装消费的 `installed_version` / `installed_published_at`；`highest_seen_*` 只做日志提示，不再因“曾看到更高版本”阻断后续正常版本；`published_at` 仅在 `consume_update_result(status=ok)` 按 `pending_install` 推进；`allow_rollback` 不降低水位；新增 `reset_rollback_state()`。`channel` 参数隔离工作目录（`AppUpdater/<app>-<channel>`）与 `state.json`，`--config-prefix` 同步生成 `latest-<prefix>.json`、`release-<prefix>`、客户端 `STATE_CHANNEL` 并在示例/脚手架透传。
- **P1-3 bat 引号与清理互斥**：`apply_update_*.bat` 结果行改为顶层 `>> "%RESULT%" echo ...`，`backup=`/`log=` 路径带引号，避免括号块遇到 `&()` 路径炸裂；新增 `apply_update_*.lock`（写 PID、退出删除）并在安装成功且 `AUTOSTART=1` 时由 bat 保留/管理，`cleanup()` 检测到 24h 内活动锁时跳过删除 staging/download；`UpdateSession` 在 install 成功后通过 `keep_lock_after_install()` 保留实例锁给 atexit。
- **P1-4 线上版本检查**：GitHub 有 token 时枚举 Releases API（含 prerelease）并优先读取 manifest 附件版本；无 token 的 404 会与公开 Releases API 交叉确认（403/401/非空列表/私有仓库均显式失败，不误判为未发布）；Gitee 双路由 404 重试一次；幂等请求对 429/5xx/网络错误做指数退避+抖动，尊重 `Retry-After`。
- **P1-5 签名私钥走 CI Secret**：`examples/workflows/publish-release.yml` 新增 `UPDATE_SIGN_KEY`（64 位 hex 或 base64 32 字节）恢复步骤：写入 `RUNNER_TEMP` 临时私钥、设置 `AUTOUPDATE_SIGN_KEY`、限制权限（icacls）并在 `always()` 清理；workflow 同时 `git add pyproject.toml`。

### 修复与加固（P2）
- **P2-1 `UpdateSession` 可重入锁**：会话内直接调用 `updater.download()`/`extract()` 复用已持有的实例锁，不再自锁失败；install 成功后锁交给 atexit，退出 `with` 不释放。
- **P2-2 清理与活动安装互斥**：见 P1-3，活动 apply 锁存在时跳过 staging/download 清理，超 24h 的旧锁与旧产物照常清理。
- **P2-3 static 回读**：`publish_release.py` 新增 `--verify-static`，对 static 源回读 `manifest_url` 做 version/sha256/size 校验；未开启时结果标记 manual 并提示手工校验，不再误导为已回读。
- **P2-4 发布前预检**：`publish_release.py` 在构建任何源之前一次性校验全部选中源（名称合法唯一、type 白名单、tag_prefix/repo/branch/manifest_path、static 校验需要 http(s) URL、out 目录不冲突），避免部分源发布后才报错。
- **P2-5 `--expires` 约束**：`make_release.py` 要求 `expires > now + 1h` 且 `expires > published_at`；`publish_release.py` 新增 `--expires` 透传配置/命令行值。
- **P2-6 check/download 状态清理与重校验**：`check()` 开头清空 `_manifest`，只有本次确认更新时才保留；`_download()` 下载前再次校验版本高于当前、未过期、已安装版本/发布时间水位、大小上限。新增结构化 `last_check_status` / `get_last_check_status()`，区分 `update/up_to_date/failed/rollback_blocked/backoff/throttled/install_not_effective`。
- **P2-7 下载大小上限**：新增 `max_download_size`；`manifest.size` 超过上限直接拒绝，缺少 `size` 时仍以 `max_download_size` 强制拦截（Content-Length 与流式累计双重检查）。
- **P2-8 名称校验统一**：manifest 的 `exe` 使用共享 `validate_exe_name`；`APP_NAME_RE` 拒绝 Windows 保留名与尾随 `.-`；新增共享 `validate_manifest_name` 拒绝 `CON.json`、含空格/尾随空白、路径分隔符与非 `.json`，在 `make_release.py`/`publish_release.py`/`init_project.py` 统一引用。
- **P2-9 回读校验加强**：GitHub 回读若有 asset id 则下载附件与本地字节比对；Gitee 回读校验 Release zip 附件存在与大小；zip 上传成功但 manifest 上传/提交失败时明确提示“需立即重试同版本发布”。
- **P2-10 notes 语义**：`publish_release.py` 未传 `--notes`（`None`）时 PATCH/更新表单不发送 body，保留已有 Release 说明；显式 `--notes ""` 才清空。
- **P2-11 打包安全**：`make_release.py` 单文件 `--src` 为符号链接时拒绝；Gitee 100MB 限制只精确匹配 `gitee.com` 及其子域；`--url-base http://` 打印明文告警；新增 `--fail-on-sensitive`，疑似配置/密钥文件直接失败；zip 重复检测使用 Unicode NFC + casefold，路径长度上限 240；Ed25519 检测到 `cryptography` 时自动走加速实现，仍保留纯 Python 回退。
- **P2-12 发布 HTTP 重试**：`publish_release.py` 的 GET/DELETE/PUT 等幂等请求对 429/5xx/网络错误默认最多 3 次指数退避+抖动重试并尊重 `Retry-After`；POST 不重试；manifest 回读默认尝试 5 次。
- **P2-13 脚手架与工具链**：`init_project.py --with-ci` 额外安装 `.github/workflows/publish-release.yml`，`pyproject.toml` version 跟随初始版本（升级时读取配置版本）；CI 增加跨平台 matrix、`timeout-minutes` 与 `concurrency`；`--config-prefix` 默认派生 manifest/out/channel 并让 `.gitignore` 忽略 `dist/`、`*.spec` 与实际 out；`bump_version.py` 同步 `pyproject.toml`、旧版本非法直接失败、支持 `--dry-run`/`--check`、tag 创建失败回滚配置文件；`keygen.py --force` 覆盖前备份旧私钥到 `.bak.<时间戳>`（0600）并使用 0600 临时文件原子替换。
- **P2-14 文档同步**：README/SECURITY/SKILL/复用指南/技术方案/CHANGELOG 同步以上行为、参数与示例。

### 测试与发布
- 新增第六次复查回归测试：回滚失败持久化 halt 与解除、仅按已安装基线拦截与 `published_at` 推进、通道隔离、bat 引号/apply 锁、会话重入锁与安装后保留锁、活动锁清理跳过、下载重校验/缺 size 上限、NFC 重复与超长路径、结构化 check 状态；`make_release` expires/敏感文件/HTTP 告警/NFC 校验、`keygen` 备份权限、bump 事务与 tag 回滚、发布预检/static 回读/notes None/线上私有仓库区分/manifest 失败提示/脚手架与 workflow 内容；元数据版本一致性测试。
- 共 145 项测试（142 通过、3 项 Windows-only 跳过），`ruff check .` 通过，`tools/self_test.py` 通过；`init_project` 生成工程独立运行 145 项（142 通过、4 跳过：3 项 Windows-only + 1 项模板元数据校验）同样通过。
- 按用户长期约定完成完整打包发布：更新版本号到 1.4.3，同步 GitHub/Gitee `main`，创建 `v1.4.3` tag 与 Release，并提供对应源码 zip。

## [1.4.2] - 2026-12-21

按《win-auto-update 五次复查与全面优化建议》完成 P1/P2/P3 整改，并按要求同步打包发布源码版本（GitHub/Gitee tag + Release）。

### 修复与加固
- **P1-1 版本单调/线上版本检查**：`bump_version.py` 默认只允许 `new > current`（相等允许），降级需 `--allow-downgrade`；`--tag` 拒绝低于现存 `v*` tag 的版本。`publish_release.py` 构建前抓取各源线上 manifest（Gitee 走 Contents API），线上版本高于待发布默认拒绝、等于自动按同版本重发、只有 `--allow-downgrade` 才放行回退；抓取/解析失败默认失败，离线环境可显式 `--offline-check`。工作流增加“输入版本必须大于 autoupdate.json 当前版本”的前置校验。
- **P1-2 发布 workflow 时序与触发**：版本提交先只推分支，**发布与回读校验成功后才创建/校验 tag**（已存在 tag 只校验指向、绝不 force 移动）；移除 `git tag -f`/`git push -f`；增加 `concurrency: {group: publish-release, cancel-in-progress: false}`，只允许分支 dispatch；发布后显式 `gh workflow run mirror-gitee.yml`（可配 `MIRROR_TOKEN`，失败告警）；GitHub 创建 Release 时指定 `target_commitish`。
- **P2-1 bump 非事务**：改为先完整读取并校验 config/client、内存生成新文本，再写 config → client；client 写失败回滚 config 原文。
- **P2-2 老模板升级补齐新增测试**：`.autoupdate-template.json` 增加 `schema_version` 与 `options`（`include_tests`/`include_ci`）；`--upgrade` 按选项补齐新增 `tests/test_init_and_publish.py` 与脚手架，老 meta 无 options 时自动推断 `include_tests`，`--no-tests` 工程仍不新增 tests。
- **P2-3 回滚失败/备份加固**：每次安装使用唯一备份目录 `backup/<from>-<timestamp>_<pid>_<uuid>`，bat 不再 `rmdir` 旧备份，备份已存在即 `backup_failed`；成功/失败结果行带 `backup=`/`log=`；`rollback_failed` 不自动启动 exe；`install()` 发现未消费的 `rollback_failed` 时拒绝新更新直到人工处理；`consume_update_result()` 成功时只清理本轮备份。
- **P2-4 日志轮转**：每次安装写独立 `apply_update_<stamp>.log`；`cleanup()` 清理超过 24h 的遗留 bat/日志并最多保留最近 10 份 `apply*.log`。
- **P2-5 抗回滚/冻结保护**：manifest 支持可选 `expires` 与带时区 `published_at`（make_release 默认生成 UTC `Z`，新增 `--published-at`/`--expires`）；客户端过期（含 `expires <= now`）直接拒绝；`state.json` 记录 `highest_seen_version`/`highest_published_at`，同通道拒绝版本或发布时间回退的 manifest（`allow_rollback=True` 仅人工应急且不降低水位）；SECURITY/指南说明密钥轮换流程与吊销限制。
- **P2-6 全部源 skipped 仍返回 0**：汇总要求至少一个源完成发布（`ok`/`manual`/`dry-run`），否则返回非零并明确“没有任何源完成发布”；缺 token 的源在构建/联网前跳过。
- **P2-7 Gitee 发布/回读契约**：Contents API 路径先尝试 `%2F` 编码，404/405 回退保留 `/`；已有 Release 尽力 PATCH 更新说明/预发布标记（失败告警继续）；文档补充 Gitee 重发与手工校验说明。
- **P2-8 附件替换与空 notes**：GitHub/Gitee 替换附件前尽量下载备份旧包，删除后上传失败会尝试恢复旧字节再抛错；GitHub PATCH 始终写 `body`（`notes=""` 可清空旧说明）。
- **P2-9 初始化脚手架**：`init_project.py --with-ci` 生成参数化 `.github/workflows/ci.yml`、`pyproject.toml`、`SECURITY.md`、`README.md` 骨架并记入 meta options 供升级维护。
- **P2-10 校验单一来源**：`app_updater.py` 增加 `APP_NAME_RE`/`PLATFORM_RE`/`validate_exe_name` 作为唯一契约（拒绝首尾空格/点、Windows 保留设备名）；`make_release.py`/`publish_release.py`/`init_project.py` 统一复用。
- **P3 收尾**：退避窗口日志每次只提示一次（state `backoff_logged` 节流）；新增 `UpdateSession` / `AutoUpdater.session()` 统一持锁并补文档；CHANGELOG 1.4.1 测试数字更正为“101 项中 99 通过、2 跳过”；补齐 P1/P2 回归测试。

### 测试与发布
- 新增回归：线上高版本拒绝/allow-downgrade/同版本重发、线上版本抓取解析、bump 降级与事务回滚、tag 单调、旧 meta 升级补新测试、`--with-ci` 脚手架、Gitee PATCH/附件恢复、GitHub 空 notes/附件恢复、workflow 顺序与保护、过期/抗回滚/退避节流/`UpdateSession`/rollback_failed 守卫/唯一备份与日志轮转；共 122 项（119 通过、3 项 Windows-only 跳过），`ruff check .` 通过，`tools/self_test.py` 通过；`init_project` 生成工程独立运行同样通过。
- 按用户长期约定完成完整打包发布：更新版本号到 1.4.2，同步 GitHub/Gitee `main`，创建 `v1.4.2` tag 与 Release，并提供对应源码 zip。

## [1.4.1] - 2026-12-20

按《win-auto-update 四次复查报告》完成 P1/P2/P3 整改：修复主流程阻断、Windows 盘符回归与升级基线数据丢失，并收紧发布验证与 CLI 语义。

### 修复
- **P1-A dry-run → 发布阻断**：`publish_release.py` 在调用 `make_release` 前检查输出目录已有 manifest；同版本自动追加 `--republish`（dry-run 后立即正式发布/CI 重试可直接成功），更高版本仍默认拒绝。
- **P1-B Windows 盘符本地源回归**：`_validate_url_policy` 在 scheme 判断前识别 `C:\...` / `D:/...` 盘符，按本地路径策略校验；`allow_local_sources=True` 可构造，False 明确报错；UNC 与 `file:///C:/...` 保持一致。
- **P1-C 升级基线数据丢失**：`.autoupdate-template.json` 始终记录模板源哈希（不写磁盘实际哈希）；`--upgrade --force` 改为“保留本地修改并继续升级其他未改文件”，新增 `--overwrite-local` 才强制覆盖；本地修改不会变成新基线，下次升级仍判冲突。
- **P2-D 按源回读校验**：GitHub 改用 Release API 校验 tag 的 zip/manifest 附件存在且大小一致（兼容 prerelease 与回填旧版本）；Gitee 改用 Contents API 解码比对 manifest 字节（绕过 raw CDN 缓存）；static 仍用 `manifest_url` 回读。
- **P2-E key-id 约束**：`make_release.py` 移除 `--key-id`，`key_id` 固定为公钥指纹，与客户端构造期校验一致。
- **P2-F staging 收紧**：`install()` 只接受 `work_dir/staging` 及其子目录，拒绝 `work_dir` 根、`download`、`backup`，避免 robocopy 污染安装目录或带入备份。
- **P2-H 版本保护拆分**：`make_release.py` / `publish_release.py` 新增 `--republish` 与 `--allow-downgrade`；`--force` 仅保留为同版本重发弃用别名，不再允许降级；同版本默认拒绝（发布流程自动重发）。
- **P2-G 模板细节**：`--upgrade` 按工程已登记文件集合升级（`--no-tests` 工程不补回 tests/examples/self_test）；`_COPY_EXTRA_FILES` 增加 `tests/test_init_and_publish.py`；`init_project` 收尾提示带 `--config <config_name>`；升级打印模板已移除但保留的文件。
- **P2-I workflow**：测试通过后自动提交 `autoupdate.json` / `autoupdate_config.py` 版本同步并推送 `v<version>` tag，使 tag 指向的提交与 `APP_VERSION` 一致。
- **P3 收尾**：循环防误装提示附带 `state.json` 路径与 `last_install` 清理方法，当前版本达到目标时自动清理；退避命中打印跳过日志；文档补充 `failure_backoff` 与 Gitee 清单提交噪音说明。

### 测试
- 新增回归：同目录 dry-run→publish、盘符/UNC 构造期校验、升级二次基线与 `--overwrite-local`、`--no-tests` 升级不新增 tests、prerelease GitHub API 回读、Gitee Contents API 回读、key-id 移除、staging 负例、`--republish`/`--allow-downgrade` 等；共 101 项（99 通过、2 项 Windows-only 跳过），`ruff check .` 通过；`init_project` 生成的目标工程直接运行复制过去的测试同样 101 项（99 通过、2 跳过）。

## [1.4.0] - 2026-12-20

按《win-auto-update 三次复查与优化建议》完成 P0/P1/P2 整改，重点解决版本漂移循环自更新、GitHub 复发布 204、开发态误覆盖与初始化卫生。

### 新增
- **`tools/bump_version.py`**：一次同步 `autoupdate.json` 的 `app.version` 与客户端配置的 `APP_VERSION`，可选 `--tag` 创建本地 `v<version>` tag；`publish_release.py` 发布前强制校验三处版本一致（`--allow-version-mismatch` 仅测试）。
- **模板升级与通道治理**：`init_project.py` 新增 `--config-prefix`（生成 `autoupdate-beta.json` / `autoupdate_config_beta.py` / `AUTOUPDATE_BETA.md` 等独立通道文件）、`--no-tests`、`--upgrade`；初始化写 `.autoupdate-template.json`（模板版本与文件哈希），升级只覆盖哈希未变的文件；`autoupdate.json` 写入 `template_version` 与 `paths.client_config`。
- **发布可观测性**：`publish_release.py` 发布后默认回读 `manifest_url` 校验 `version/sha256/size`（`--no-verify` 跳过）；多源结果末尾汇总并提示 `--source <name> --force` 补发；`--skip-missing-tokens` 支持 CI 可选源；校验 `tag_prefix`/`branch`/Gitee `manifest_path` 白名单。

### 修复
- **P0-1 版本一致性/循环自更新**：`publish_release.py` 拒绝配置/客户端版本与 `--version` 不一致；`consume_update_result()` 在 `state.json` 记录 `last_install`，`check()` 发现目标版本已安装成功但当前仍自报旧版本时停止自动安装并提示重新安装。
- **P1-2 GitHub 204**：删除旧附件的 DELETE 返回 204 不再当失败；已有 Release 每次 PATCH 同步 `prerelease` 与 notes，同一 tag 可重复发布。
- **P1-3 安装守卫**：`install()` 强制要求 `sys.frozen`，staging 必须位于更新器 `work_dir` 内；开发态或越界 staging 抛 `UpdateError`。
- **P1-4 初始化卫生**：`init_project.py` 自动追加 `.gitignore`（`keys/`、`*.key`、`release/`、`__pycache__/`）；目标外 `--sign-key` 只写相对路径 `keys/update_private.key` 并提示；默认复制 `tests/`、`examples/`、`tools/self_test.py`；`make_release.py`/`publish_release.py` 支持 `AUTOUPDATE_SIGN_KEY` 环境变量回退；文档补充新项目切断模板 git 历史/tag。
- **P2-6 验签顺序**：`_fetch_manifest` 先对原始字段验签再归一化，第三方 manifest 的大写 sha256/带空白 version 可正常通过。
- **P2-7 构造期校验**：`trusted_keys` 校验 key_id/公钥格式与指纹匹配；`manifest_urls` 构造期校验协议，非法 scheme 给出明确错误；`exe` 名与客户端不一致时拒绝该源并提示重新安装。
- **P2-8 发布健壮性**：Gitee 删除旧附件检查重试返回码（200/204/404）；多源部分失败汇总；Gitee token 走 query string 的安全提示写入文档。
- **P2-9 workflow**：notes/version 改经环境变量传递；发布前自动 `bump_version.py` 并跑 tests/self_test；按 `paths.dist` 自动区分 onedir/onefile；缺 Gitee token 时告警跳过（`--skip-missing-tokens`）。
- **P2-10 客户端细节**：`_InstanceLock.release()` 从 `_held_locks` 移除；全部源失败记录 `last_failure` 并短退避（`failure_backoff=600`，不污染 `last_check`）；并发探测改用守护线程 + queue；`consume_update_result()` 原子挪走结果文件避免并发重复消费。
- **P2-11 仓库治理**：README/技术方案如实说明当前 Gitee 为人工同步、配置 Secrets 后 mirror workflow 自动同步；beta 明确不承诺 GitHub `releases/latest`（文档 + 发布告警）。

### 测试
- 新增/更新回归测试：版本不一致拒绝与 bump、外置密钥相对路径与环境变量、`.gitignore` 幂等、config-prefix、upgrade 跳过本地修改、GitHub 204、构造期校验、大写 sha256 验签、循环自更新兜底、失败退避、frozen/staging 守卫、锁列表清理、发布后回读等；共 92 项通过（2 项 Windows-only 跳过），`ruff check .` 通过。

## [1.3.0] - 2026-12-20

将仓库从“带示例参数的项目”改造成**可复用模板 / 项目技能**：新软件通过初始化工具生成自己的配置与更新源，不再手改或写死当前仓库参数。

### 新增
- **`tools/init_project.py`**：支持克隆模板后在根目录初始化，或用 `--target` 给已有工程复制接入（`updater/app_updater.py`、`tools/*`）；生成 `autoupdate.json`（应用名/exe/版本/路径/多源）、`autoupdate_config.py`（`APP_NAME` / `EXE_NAME` / `APP_VERSION` / `MANIFEST_URLS` / `TRUSTED_KEYS`）与 `AUTOUPDATE.md`。支持 `--app/--exe/--version/--platform/--github-repo/--gitee-repo/--branch/--manifest-name/--dist/--out/--sign-key/--force/--print-only`；提供 `--sign-key` 时自动读取 Ed25519 种子推导 `key_id` 与公钥；冲突文件默认拒绝覆盖。
- **`tools/publish_release.py`**：按 `autoupdate.json` 的 `sources` 逐源构建到 `release/<source>/` 并发布：
  - `github-release`：用 `GITHUB_TOKEN`/`GH_TOKEN` 创建/更新 `v<version>` Release，删除同名旧附件后上传 zip 与 `latest.json`；
  - `gitee-release`：用 `GITEE_TOKEN` 创建发行版、multipart 上传 zip 附件，并把 manifest 提交到 `manifest_path`（`update/latest.json`，存在带 `sha` 用 PUT，内容相同跳过）；
  - `static`：只构建产物并提示手动上传；支持 `--source` 过滤、`--dry-run`（不联网/不需要 token）、正式发布强制要求签名私钥。
- **`autoupdate.example.json`**：`autoupdate.json` 配置模板。
- **`SKILL.md`**：项目技能说明，给 AI 助手/新项目按步骤复用（收集参数→密钥→初始化→客户端接入→dry-run→发布→校验清单）。
- **`docs/复用指南.md`**：两种接入方式、初始化参数表、配置 schema、发布脚本、CI 示例、常见调整与故障排查。
- **`examples/workflows/publish-release.yml`**：GitHub Actions 构建 Windows exe 并多源发布示例（`workflow_dispatch` 输入版本/说明，需 `GITEE_TOKEN` secret）。
- **`tests/test_init_and_publish.py`**：覆盖初始化生成/冲突保护/`--print-only`、`make_release --config` 默认值与签名、`publish_release` 多源 dry-run、单源过滤、缺 token、GitHub/Gitee HTTP 流程（模拟传输）。

### 变更
- **`tools/make_release.py`**：新增 `--config`（缺省时当前目录存在 `autoupdate.json` 自动读取）；`--app/--version/--src/--exe/--out/--platform/--manifest-name/--notes/--sign-key` 均可由配置提供默认值，相对路径按配置所在目录解析；兼容原有显式参数调用。
- **`examples/main_with_autoupdate.py`**：优先读取 `autoupdate_config.py`，未初始化时才回退到占位符；不再固定旧版本号。
- **`updater/app_updater.py`**：仅版本号更新为 `1.3.0`，更新器安全模型与 API 未变。
- README、`docs/技术方案.md`、`SECURITY.md`、`pyproject.toml` 同步 v1.3.0 模板/技能定位、目录结构与验收项。

### 升级说明
- 已有 1.2.x 接入方无需修改客户端代码或重签 manifest；需要时可换用 `init_project.py` 生成配置，或用 `publish_release.py` 简化多源发布。
- 新项目：`keygen.py` → `init_project.py` → 接入 `autoupdate_config.py` → PyInstaller → `publish_release.py --dry-run` → 设置 token 正式发布。

## [1.2.1] - 2026-12-20

按《win-auto-update-二次复查报告》完成 R-1～R-10 整改，重点修复结果提前消费、实例锁泄漏、等待超时误覆盖与发布落盘顺序。

### 修复（R-1～R-5）
- **R-1 保留上次更新结果**：`install()` 不再调用 `consume_update_result()`、不再提前删除 `update_result.txt` 或 `backup/`；bat 的 `FROMVER` 改用 `install()` 时的 `current_version`。
- **R-2 实例锁生命周期**：`_install()` 在目录创建、写 bat、拉起进程等失败路径释放锁；`download_and_install()` 全程只获取一次实例锁，失败释放、成功持有到进程退出。
- **R-3 等待超时安全中止**：`_APPLY_BAT` 使用 `ping -n 2`（约 1 秒/轮）实际等待；超时进入 `:wait_timeout`，只写 `status=wait_timeout` 后退出，不备份、不覆盖、不触碰安装目录；`backup_failed` / `rolled_back` 在 `AUTOSTART=1` 时重启旧版；`render_apply_bat()` 新增 `wait_seconds=60`（1..600）。
- **覆盖强制同时间文件**：`robocopy` 覆盖阶段增加 `/IS`，确保同名同大小/同时间戳的新文件也会被写入（修复 Windows bat 冒烟在部分 Python 版本下因 7 字节测试文件时间戳相同被跳过）。
- **R-4 `cleanup()` 尊重实例锁**：非阻塞获取锁失败或本实例更新中则跳过，避免删除另一实例的 `.part` / `staging`。
- **R-5 严格 SemVer 2.0**：`VERSION_RE` 拒绝非法前导零/空段；`parse_version()` 支持预发布比较（`1.2.0-beta.1 < 1.2.0-beta.2 < 1.2.0`）、忽略 `+build`，非法版本抛 `ValueError`。

### 加固（R-6～R-7）
- **R-6 发布端安全落盘**：先生成临时 zip → 新 zip 落到 out（不先删旧 zip）→ 同目录临时 manifest 原子 `os.replace` → 最后清理旧 zip；新增 manifest 1 MiB、zip 条目数/解压总量上限、`--min-version <= --version`、`--exclude` 校验、拒绝源目录符号链接与非法成品文件名。
- **R-7 输入边界**：`current_version` 构造时按 `VERSION_RE` 校验；`app_name` 两端统一 `^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`；bat 渲染校验 `from/to` 版本，结果文件过滤非法版本；zip 解压拒绝尾随点/空格、冒号/ADS、Windows 保留设备名、空段、大小写归一重复条目并核对文件数；HTTP 重定向逐跳校验协议（拒绝非 http(s) 与 https→http）且请求 `Accept-Encoding: identity`；Ed25519 拒绝 `x==0 && sign==1` 非规范点编码。

### 仓库治理与文档（R-8～R-10）
- **R-8 定位说明**：README / 技术方案明确本仓库为通用更新器库/模板，`MyApp`、`<owner>/<repo>` 与示例 manifest 为占位符，Release 仅代表源码版本，不含业务更新包。
- **R-9 双仓治理**：mirror workflow 分支与 tag 分流推送；固定 Gitee ED25519 主机公钥并校验指纹；Gitee 默认分支统一 `main` 并删除旧 `master`；Secrets（`GITEE_SSH_KEY`、`GITEE_REPO`）仍需维护者配置后启用自动同步。
- **R-10 工程化**：CI 增加 `ruff check .` 与 Python 3.14 矩阵（3.10–3.14）；修正 `pyproject.toml` 打包配置（`package-dir`、`py-modules`、`license`、`build-system`）；新增 `tests/test_windows_bat_smoke.py`（Windows 真实 cmd 冒烟，Linux 跳过）；文档、示例与版本号同步 `1.2.1`。

### 升级说明
- 从 1.2.0 升级：直接替换 `updater/app_updater.py`（可选更新 `tools/make_release.py`、测试与文档）；已签名 manifest 无需重签，但 `app_name` 必须符合新白名单（1–64 位字母数字开头，仅含 `._-`）。
- 行为变化：等待主程序退出超时不再尝试覆盖，而是写 `status=wait_timeout` 并保留原安装；下次启动调用 `consume_update_result()` 可看到该结果。

## [1.2.0] - 2026-12-20

按《win-auto-update 双仓库整改建议》完成 P0 → P1 → P2 全量整改（安全不兼容变更，升级前请阅读「迁移」）。

### 安全（P0）
- **manifest Ed25519 签名（阻断）**：客户端内置 `trusted_keys = {key_id: 公钥}`，`check()` 先验签再比较版本；签名覆盖除 `signature`/`key_id`/`source` 外的全部字段（规范化 JSON）；`tools/make_release.py --sign-key` 签名，`tools/keygen.py` 生成密钥。
- **默认拒绝未签名 manifest**：`allow_unsigned=True` 仅用于本地测试；`trusted_keys` 与 `allow_unsigned` 均未配置时构造 `AutoUpdater` 直接报 `ValueError`。
- **输入校验（阻断）**：`sha256` 必填且必须 64 位十六进制；`version` 严格版本号正则；下载文件名用清洗后的 app_name 并校验解析后父目录必须在 `download/` 内；manifest 大小上限 1 MiB；`size` 提供时校验实际字节数；下载前检查磁盘余量。
- **URL 协议策略（阻断）**：远程源只允许 https，禁止 https → http 降级；`http` 需 `allow_insecure_http=True`，`file://`/UNC/本地盘符需 `allow_local_sources=True`；本地源相对 url 不得越出源目录。
- **zip 解压防护（阻断）**：拒绝路径穿越/绝对路径/盘符、加密条目、符号链接与非常规文件；限制条目数与解压后总大小；失败清理 staging。
- **替换事务化（阻断）**：替换前检查安装目录（可写性、禁止 Program Files/系统目录）、磁盘余量、staging/exe 存在；bat 先备份再覆盖，失败自动回滚旧版且不启动新版；写 `update_result.txt` 并保留 `apply.log`；新增 `consume_update_result()` 供下次启动提示；bat 文件名加 PID+UUID。
- **单实例锁**：下载/解压/安装期间持有 `instance.lock`，双开时第二个实例直接报错跳过。

### 稳定性（P1）
- `check()` 改为并发探测全部源：单源 `source_timeout`（默认 5s）、总预算 `check_budget`（默认 8s），取已返回结果中最高版本；文档如实描述为「多源并发、取最高版本」。
- 日志与 `state.json` 脱敏：去掉 URL userinfo / query / fragment；`state` 只保存 `preferred_index`，不再保存完整 URL；旧字段 `preferred_source` 自动清理。
- `state.json` 原子写（临时文件 + `os.replace`）；时钟回拨保护（`0 <= now-last_check < interval` 才节流）。
- 日志回调隔离（`_emit` 包 try/except）；下载/解压异常统一为 `UpdateError`（取消为 `UpdateCancelled`）。
- 下载临时文件加 PID+UUID，避免双开互踩 `.part`；`cleanup()` 整体容错并清理 24h 前的遗留 bat。
- 示例程序改为线程安全：工作线程只投递 `queue.Queue`，主线程轮询处理 UI；更新期间拦截关闭窗口；`mainloop` 返回后 `os._exit(0)`。
- `tools/make_release.py`：严格校验 `--version` / `--app` / `--exe` / `--platform` / `--manifest-name`；`--src` 为文件必须 `.exe`；输出目录事务化并清理旧 zip；拒绝版本回退/重复（`--force` 可覆盖）；成品 zip 回读校验；排除 `*.pdb`/`*.log`/`*.tmp`/`__pycache__` 等；`--url-base` 校验与 URL 编码；Gitee 超 100MB 报错；`--sign-key` 签名；未签名时明确告警。
- 新增 `tools/self_test.py` 本地端到端自测（临时密钥 + 假 exe + 本地 http.server）。

### 仓库治理（P2）
- 新增 `LICENSE`（MIT）、`SECURITY.md`、`CHANGELOG.md`、`pyproject.toml`（requires-python >= 3.10）、`.gitattributes`、Issue/PR 模板。
- 新增 `tests/`（45 个 unittest：Ed25519 RFC 8032 向量与交叉校验、验签/篡改、输入校验、路径/URL 策略、zip 安全、事务 bat 模板、锁/清理、并发预算、make_release 校验）。
- 新增 `.github/workflows/ci.yml`（windows-latest × Python 3.10–3.13）；`.github/workflows/mirror-gitee.yml`（GitHub 唯一事实源，自动镜像到 Gitee）。
- `updater/app_updater.py` 增加 `__version__ = "1.2.0"` 并写入 User-Agent 与日志。
- 文档：README 精简为定位/快速开始/安全提示/文档索引；部署、API、发布、调整、验收细节统一收敛到 `docs/技术方案.md`（v1.2）；Python 基线改为 3.10+；示例地址改占位符。

### 迁移（从 ≤1.1.x 升级）
1. 用 `python tools/keygen.py --out keys/update_private.key` 生成 Ed25519 密钥，把打印的公钥配置到客户端 `trusted_keys`。
2. 用 `python tools/make_release.py ... --sign-key keys/update_private.key` 重新生成带 `signature` / `key_id` 的 manifest 并发布。
3. 旧客户端（≤1.1.x）仍可校验并升级到 1.2.0（旧客户端忽略新字段，仍按 sha256 校验）；新客户端只接受已签名 manifest。
4. 本地/内网自测如不用 https，需显式设置 `allow_insecure_http=True`（仅 http）或 `allow_local_sources=True`（file://、UNC、本地目录）。

## [1.1.0] - 2026-12-20
- 仓库目录整理：`updater/app_updater.py`、`tools/make_release.py`、`examples/main_with_autoupdate.py`、`docs/技术方案.md`、`.gitignore`；README 与技术方案同步为新结构。
- `docs/技术方案.md` v1.1：架构、复用、调整与验收清单。

## [1.0.0] - 2026-12-20
- 初始版本：无服务器 Windows exe 自动在线更新（Python 标准库 + PyInstaller），支持多数据源（GitHub/Gitee/OSS/共享盘/本地）、SHA256 校验、`robocopy` 替换脚本、Tkinter 接入示例与发布打包脚本。