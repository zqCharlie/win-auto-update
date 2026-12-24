---
name: win-auto-update
description: 为 Windows Python/PyInstaller exe 接入无服务器自动在线更新（GitHub Release / Gitee Release / 静态源，Ed25519 签名 manifest）。当用户说“给这个 exe/桌面软件加自动更新”“克隆 win-auto-update 模板”“接入 GitHub/Gitee 更新源”“发版并生成 latest.json”时使用。
---

# win-auto-update 项目技能

把本仓库当作**可复用模板**，不要直接在当前仓库里写业务参数。每个新软件都通过 `tools/init_project.py` 生成自己的 `autoupdate.json`、`autoupdate_config.py`、`AUTOUPDATE.md`，再用 `tools/publish_release.py` 发布到自己的更新源。

## 何时使用

- Windows 桌面软件（Python + PyInstaller 打包 exe）需要检查更新、验签、下载、退出替换、失败回滚与重启。
- 更新包和 `latest.json` 只能放在 GitHub Releases / Gitee Releases / OSS/COS/静态站点，没有自建更新服务器。
- 已有工程想接入更新器，或克隆模板仓库改造成自己的项目。

## 执行流程（按顺序）

### 1. 收集参数

| 参数 | 说明 | 示例 |
|---|---|---|
| `--app` | 应用名，仅 `[A-Za-z0-9._-]`，1–64 位 | `YourApp` |
| `--exe` | 主 exe 文件名 | `YourApp.exe` |
| `--version` | 初始版本，SemVer | `1.0.0` |
| `--github-repo` | GitHub 更新源 `owner/repo`（可只配置一个源） | `alice/YourApp` |
| `--gitee-repo` | Gitee 更新源 `owner/repo` | `alice/YourApp` |
| `--branch` | 更新源默认分支（Gitee raw 清单使用） | `main` |
| `--dist` | PyInstaller 产物目录/文件，默认 `dist/<app>` | `dist/YourApp` |
| `--sign-key` | Ed25519 私钥路径，生成客户端公钥并用于发布签名 | `keys/update_private.key` |
| `--config-prefix` | 可选通道前缀（如 beta）生成独立配置，不覆盖稳定通道；默认派生 `latest-<prefix>.json`、`release-<prefix>` 与 `STATE_CHANNEL`；`--with-ci` 时 workflow/README/SECURITY 全部参数化为实际文件名 | `beta` |
| `--no-tests` | 可选：不复制 tests/examples/self_test | - |
| `--with-ci` | 可选：同时生成 `.github/workflows/ci.yml`、`.github/workflows/publish-release.yml`、`pyproject.toml`、`SECURITY.md`、`README.md` 骨架 | - |

至少提供一个更新源；不确定时先问清“发到哪里：GitHub / Gitee / 其它静态地址”。下面的命令统一使用 `APP_NAME` / `REPO` 变量，按目标项目替换，不要把示例名写死到代码或配置模板里。

### 2. 生成密钥（私钥绝不进仓库、绝不打进客户端）

```bash
python tools/keygen.py --out keys/update_private.key
```

### 3. 初始化项目配置

**方式 A：克隆模板仓库后直接改造成新软件**

```bash
APP_NAME="YourApp"
REPO="yourname/$APP_NAME"
git clone <模板仓库地址> "$APP_NAME"
cd "$APP_NAME"
rm -rf .git && git init -b main   # 切断模板历史/tag，换成自己的远端
python tools/init_project.py --app "$APP_NAME" --exe "$APP_NAME.exe" --version 1.0.0 \
  --github-repo "$REPO" --gitee-repo "$REPO" \
  --sign-key keys/update_private.key          # 需要 CI/工程骨架时追加 --with-ci
```

生成：`autoupdate.json`（发布配置）、`autoupdate_config.py`（客户端常量，含 `STATE_CHANNEL`、`BACKUP_KEEP_COUNT` 与 `UPDATE_POLICY="balanced"`）、`AUTOUPDATE.md`（接入说明）、`.autoupdate-template.json`（模板版本与文件哈希），并追加 `.gitignore` 忽略 `keys/`、`*.key`、`*.key.bak.*`、`.env*`、`*.pem`、`*.p12`、`*.pfx`、`release/`、`dist/`、`*.spec`、`__pycache__/`（`--config-prefix` 时忽略实际 `release-<prefix>/`）；同时复制 `tools/`、`examples/`、`tests/` 与 `self_test.py`。`--with-ci` 额外生成 `.github/workflows/publish-release.yml`（使用 `CONFIG_JSON` / `CLIENT_CONFIG` 环境变量，`--config-prefix beta` 时自动替换为 `autoupdate-beta.json` / `autoupdate_config_beta.py`；`bump_version.py` 与 `publish_release.py` 调用都带 `--config "$env:CONFIG_JSON"`；`notes` 空值不传 `--notes` 以保留旧说明）、`.github/workflows/ci.yml`（Python 3.11 + 3.12，ruff + coverage `--fail-under=80` + self_test），在测试/构建/dry-run 完成后才从 Secret `UPDATE_SIGN_KEY`（64 位 hex 或 base64 32 字节）恢复私钥并在结束时清理；workflow action 固定 commit SHA、PyInstaller/pip 固定版本。
`--sign-key` 存在时会自动读取私钥种子推导 `key_id` 和公钥并写入客户端配置；若私钥在目标目录外，配置只写相对路径 `keys/update_private.key`，发布时用环境变量 `AUTOUPDATE_SIGN_KEY` 或把私钥放回约定路径。
beta 通道用 `--config-prefix beta` 生成独立文件；GitHub `releases/latest` 不包含 prerelease，beta 优先用 Gitee/static 或独立清单地址。

**方式 B：已有工程接入（把更新器与工具复制到目标工程）**

```bash
python tools/init_project.py --target "../$APP_NAME" --app "$APP_NAME" --exe "$APP_NAME.exe" \
  --github-repo "$REPO" --gitee-repo "$REPO" --sign-key "../$APP_NAME/keys/update_private.key"
```

默认拒绝覆盖已存在的配置/工具，确认覆盖才加 `--force`；预览计划用 `--print-only`；已有工程升级模板用 `python tools/init_project.py --target <dir> --upgrade`（本地改过的文件默认冲突；`--force` 保留本地修改并继续升级其他未改文件，只有 `--overwrite-local` 才覆盖本地修改，且需用户明确同意；`--print-only` 遇冲突也会打印“将更新/将保留本地修改”的完整计划并 exit 0，不写文件）。`--branch` 与发布端一致拒绝 `..`、`//`、首尾 `/`。

### 4. 接入客户端

把 `updater/app_updater.py` 与 `autoupdate_config.py` 一起打进 exe，在主程序启动时调用（库内 `install()` 已强制要求 `sys.frozen` 且 staging 位于更新器工作目录内，开发态不会误覆盖）：

```python
from app_updater import AutoUpdater
import autoupdate_config as cfg

updater = AutoUpdater(
    app_name=cfg.APP_NAME,
    current_version=cfg.APP_VERSION,
    exe_name=cfg.EXE_NAME,
    manifest_urls=cfg.MANIFEST_URLS,
    trusted_keys=cfg.TRUSTED_KEYS,
    channel=cfg.STATE_CHANNEL,           # 与发布通道一致，隔离工作目录与 state.json
    backup_keep_count=getattr(cfg, "BACKUP_KEEP_COUNT", 3),  # 成功保留最近 1..50 份备份
    policy=getattr(cfg, "UPDATE_POLICY", "balanced"),  # 默认 balanced 仅告警；"strict" 恢复 v1.4.7 全硬拒绝
    log=print,
)
result = updater.consume_update_result()  # 上次替换失败要提示用户
# result["status"]: ok / backup_failed / rolled_back / rollback_failed / wait_timeout
# rollback_failed 已持久化 install_halt：人工恢复安装目录后调用 updater.clear_install_halt() 才解除
# check() 返回 None 时可用 updater.get_last_check_status() 区分 up_to_date/failed/rollback_blocked/backoff/throttled/install_not_effective
updater.cleanup()
with updater.session() as session:        # 统一持锁，防止分步之间被 cleanup 删中间产物
    if session.check():                   # 多源并发探测，取最高版本，不抛异常
        session.download()
        session.extract()
        session.install()                 # 返回后必须立刻 sys.exit(0) / os._exit(0)
```

线程安全 Tkinter 完整示例见 `examples/main_with_autoupdate.py`。

**更新拒绝策略（v1.5.0）**：`policy` 可为 `"balanced"`（默认）/`"strict"` / `UpdatePolicy` / 规则字典；规则键为 `elevated_install`、`protected_install_dir`、`rollback_guard`，值 `"block"` / `"warn"` / `"allow"`。默认 `balanced` 下管理员进程、受保护目录、抗回滚水位仅告警不阻断（`[policy][warn]`，并可通过 `updater.get_policy_warnings()` 或 `get_last_check_status()["policy_warnings"]` 查看）；签名/完整性/zip/URL/过期/大小上限/可写性/磁盘/`install_halt`/防循环/并发锁仍强制拒绝。需要旧 v1.4.7 行为时显式传 `policy="strict"`。

### 5. 打包并发布

```bash
# 1) 同步版本（必须同时改 autoupdate.json 与 autoupdate_config.py，否则发布会拒绝）
python tools/bump_version.py 1.0.0

# 2) 打包（或使用已有 PyInstaller 产物，放到 autoupdate.json 的 paths.dist）
pyinstaller --noconfirm --onedir --name "$APP_NAME" main.py   # 或直接把已有产物放到 paths.dist；CI 示例会读取 autoupdate.json

# 3) 先生成各源产物并校验，不联网
python tools/publish_release.py --version 1.0.0 --notes "首个版本" --dry-run

# 4) 正式发布（Windows PowerShell 设置 $env:GITHUB_TOKEN / $env:GITEE_TOKEN）
export GITHUB_TOKEN=...   # GitHub PAT，repo 权限
export GITEE_TOKEN=...    # Gitee 私人令牌，projects/releases/contents 权限
python tools/publish_release.py --version 1.0.0 --notes "首个版本"
```

产物在 `release/<source>/`：`<App>-<version>-<platform>.zip` 与已签名 `latest.json`。
- GitHub 源：脚本创建/更新 `v<version>` Release，并替换上传 zip 与 manifest；`manifest_url` 为 `releases/latest/download/latest.json`。
- Gitee 源：脚本创建 Release、上传 zip 附件，并把 manifest 提交到 `update/latest.json`（raw 可读）；zip URL 用 `zip_url_base` 展开为绝对地址。若 Gitee 尚未自动创建 tag，先 `git tag v<version> && git push gitee v<version>`。
- `--source github` / `--source gitee` 只发布单源；`--dry-run` 只构建不联网；所有选中源构建前统一预检（名称唯一/type/参数/out 冲突，`zip_url_base` 占位符白名单与 http(s) 校验、`--expires` 格式/时间窗口、`--min-version` 格式且不高于 `--version`，与 `make_release.py` 共享校验函数，失败时 `release/` 下零新文件）；正式发布前抓取线上 manifest 做版本单调检查（GitHub 有 token 时分页枚举全部 Release，只纳入存在同名 manifest 附件的 Release，不回退 tag，稳定清单 `latest.json` 跳过 prerelease/预发布 tag，beta 清单 `latest-beta.json` 只看同名附件；无 token 404 会与公开 API 交叉确认；线上更高默认拒绝，离线可显式 `--offline-check`）；发布后按源回读校验：GitHub 查 Release API 附件（有 asset id 比对字节，附件列表分页）、Gitee 查 Contents API 与 zip 附件大小，static 需加 `--verify-static` 才回读 `manifest_url`（`--no-verify` 可跳过）；替换附件失败会恢复旧包重试 2 次，恢复失败或 zip 成功但 manifest 上传/提交失败会提示“需立即重试同版本发布”；Gitee manifest 提交 409/422 刷新最新 sha 重试一次；同版本自动重发（`--republish`），降级必须显式 `--allow-downgrade`；多源失败或全部被跳过会返回非零并汇总提示补发命令。`--expires` 必须晚于 now+1h 且晚于 `published_at`；不传 `--notes` 保留已有说明，`--notes ""` 才清空；幂等请求的 `Retry-After` 支持秒数与 HTTP-date，manifest URL 回读外层重试不与内部默认重试叠加。
- CI 中缺某源 token 时用 `--skip-missing-tokens` 告警跳过（至少一个源完成发布才算成功）；`workflow` 示例先校验输入版本大于当前配置版本、再 `bump_version.py --config "$env:CONFIG_JSON"`，发布成功后才会创建/校验 tag，并显式触发 `mirror-gitee.yml`；`mirror-gitee.yml` 缺 `GITEE_*` Secrets 直接失败，分支/tag 推送不使用 `--force`，推送后 `git ls-remote gitee` 校验一致。

发布后检查清单：
- [ ] `release/<source>/<zip>` 存在，manifest `sha256`/`size`/`version` 正确且带 `signature`。
- [ ] GitHub Release 附件包含 zip 与 `latest.json`；Gitee Release 含 zip、仓库 `update/latest.json` 已更新。
- [ ] 客户端 `autoupdate_config.py` 的 `MANIFEST_URLS` 与 `TRUSTED_KEYS` 和配置一致。
- [ ] 安装目录在用户可写位置（推荐 `%LOCALAPPDATA%\Programs\<App>`）；更新不删除包外文件，但用户数据仍建议放 `%APPDATA%` / `%LOCALAPPDATA%`，避免与更新包同路径被覆盖。
- [ ] 明确备份保留份数（默认 `backup_keep_count=3`，1..50）；更新成功不会立刻删除本轮备份。

## 硬性约束

- 所有项目身份/路径/仓库/URL 写入 `autoupdate.json` 与 `autoupdate_config.py`，不要写死进 `updater/app_updater.py`。
- 发版必须用 `bump_version.py` 同步配置与客户端版本；`publish_release.py` 会拒绝版本不一致（客户端也有循环自更新兜底）。
- 更新覆盖使用 `robocopy /E /IS`（不使用 `/PURGE`），保留安装目录内不在更新包中的文件；仅失败回滚用 `/PURGE` 恢复备份精确状态。成功后按 `backup_keep_count` 保留最近备份并清理更旧备份，`install_halt`/未消费结果引用的备份受保护。
- 开发态禁止安装替换：库内已检查 `sys.frozen` 与 staging 必须位于更新器工作目录内；默认 `balanced` 下管理员/elevated 进程仅告警不拒绝（`policy="strict"` 或显式 `allow_elevated_install=False` 才恢复硬拒绝；提权状态探测失败按 elevated 处理 fail-closed；显式开启前须自行确保工作目录 ACL 仅当前用户可写）；Windows 通过绝对路径 `%SystemRoot%\System32\cmd.exe` 且在 `System32` 启动批处理（`/d /s /c ""<bat>""` 字符串传参，重启 exe 带 `/D "%APPDIR%"` 恢复工作目录）；活动 `apply_update_*.lock`（24h 内）存在时 `install()` 与 `cleanup()` 都会拒绝/跳过，`install()` 用 `O_CREAT|O_EXCL` 原子创建自己的锁（pid/时间），并发安装只有一个能成功。
- GitHub 是唯一事实源，Gitee 只是镜像：Issue/PR 提交 GitHub；不要直接向 Gitee 推送分支或改写 tag。
- 降级与抗回滚：`bump_version.py` / `publish_release.py` 默认拒绝降级，线上版本更高也拒绝（`--allow-downgrade` 仅人工应急）；客户端只按已安装并消费的 `installed_version` / `installed_published_at` 检查回退 manifest（`highest_seen_*` 仅提示；默认 `balanced` 仅告警放行，`policy="strict"` 或显式 `allow_rollback=False` 才硬拒绝；`allow_rollback=True` 人工应急且不降低水位，确认后可 `reset_rollback_state()`），`expires` 过期直接拒绝；`rollback_failed` 消费后会持久化 `install_halt` 并暂停新更新，必须人工恢复后调用 `clear_install_halt()`。
- 模板升级会按 meta 选项（`include_tests`/`include_ci`）补齐新测试/脚手架；不要删改 `.autoupdate-template.json`，升级时本地改过的文件默认保留并报冲突。渠道名、应用名、manifest 文件名均不得使用 Windows 保留名（CON/NUL 等）或尾随 `.-`；manifest 文件名只允许 `[A-Za-z0-9._-]+\.json`（拒绝空格与非法字符），`channel` 入口统一小写归一；未 frozen 的开发态必须显式传入 `exe_name='YourApp.exe'`。
- `keygen.py --force` 覆盖前会备份旧私钥（`.bak.<时间戳>`，POSIX 0600；Windows 用 `icacls` 收紧 ACL，失败告警）；`bump_version.py` 同步 `autoupdate.json`、客户端配置与 `pyproject.toml`，支持 `--dry-run/--check`，tag 创建失败会回滚文件；`make_release.py` 对密钥/凭据文件（`keys/`、`*.key`、`*.pem`、`.env*`、`id_rsa` 等）无条件拒绝打包，`publish_release.py` 默认启用 `--fail-on-sensitive` 并脱敏日志 URL。
- `autoupdate.json` 可提交；`keys/`、`*.key`、真实 token 绝不提交。发布到外部用户前给 exe 做 Authenticode 签名，并通过 `exe_verifier` 校验。
- 远程更新源只允许 HTTPS；`http`/本地路径需显式开启不安全选项且仅限本地测试。
- Gitee 社区版单个附件 ≤ 100MB；超出请改用静态源/Release 分卷或 GitHub。
- 正式发布必须签名；`allow_unsigned=True` 只用于测试。
- 用户确认参数前不要擅自覆盖已有 `autoupdate.json` / 工具文件；初始化 `--force` 与升级 `--overwrite-local` 只在明确同意后使用（升级 `--force` 只表示保留本地修改并继续）。

## 参考文件

- `docs/复用指南.md`：初始化参数、配置 schema、发布脚本、CI、故障排查。
- `examples/main_with_autoupdate.py`：Tkinter 接入示例。
- `examples/workflows/publish-release.yml`：GitHub Actions 自动构建发布示例。
- `autoupdate.example.json`：配置模板。
- `docs/技术方案.md`：更新器架构、安全模型、API 细节。
- `tools/make_release.py`：单源构建（支持 `--config` 读取默认值）。
