# win-auto-update

Windows exe 自动在线更新（无服务器 · Python 3.10+ / PyInstaller）。更新包与 `latest.json` 放在任意静态可读位置（GitHub / Gitee Releases、OSS/COS、共享盘、本地目录），exe 自己完成 **检查 → 验签 → 下载 → SHA256 校验 → 解压 → 退出 → 事务式替换（备份/失败回滚） → 重启**。

> **定位说明（v1.4.0 起）**：本仓库是可复用的自动更新模板/项目技能，不是业务 App，也不把任何具体项目的应用名、路径或仓库写死在更新器里。新项目克隆模板或对已有工程运行 `tools/init_project.py`，生成项目专属的 `autoupdate.json` 与 `autoupdate_config.py`；再用 `tools/publish_release.py` 发布到自己的 GitHub/Gitee 更新源。README 中的 `YourApp`、`<owner>/<repo>` 仅用于演示；仓库 Release 是源码版本，不包含业务更新包。

> **GitHub 是唯一事实源，Gitee 只是只读镜像**：<https://github.com/zqCharlie/win-auto-update>（`main`）；Gitee 镜像：<https://gitee.com/zqcharlie9/win-auto-update>。**Issue / PR 请提交到 GitHub**。配置 `GITEE_SSH_KEY` / `GITEE_REPO` 后 mirror workflow 单向快进同步 `main` 与 tag；未配置 Secrets 时镜像 job 直接失败（不再告警跳过），推送后会 `git ls-remote gitee` 校验一致，tag 已存在且指向不同会报错而不强制覆盖。

## 安全提示（务必先读）

- **manifest 默认必须带 Ed25519 签名**：客户端需配置 `trusted_keys = {"<key_id>": "<公钥>"}`，未签名 / 被篡改 / 未知 `key_id` 的 manifest 会被拒绝。`allow_unsigned=True` 仅限本地测试。
- **远程更新源默认只允许 https**；`http` 需显式 `allow_insecure_http=True`，`file://`、UNC、本地盘符需显式 `allow_local_sources=True`。
- **安装目录必须在用户可写位置**（推荐 `%LOCALAPPDATA%\Programs\<App>`）。**更新拒绝策略（v1.5.0）**：默认 `policy="balanced"` 下，管理员/elevated 进程、受保护目录（如 `Program Files`）与抗回滚水位只告警不阻断（输出 `[policy][warn]`）；受保护目录仍受可写性/磁盘检查约束。安全敏感或企业管控场景请显式传 `policy="strict"` 恢复 v1.4.7 的全部硬拒绝，或按规则配置如 `policy={"elevated_install": "block"}`（详见下文与 `docs/技术方案.md`）。更新覆盖只覆盖更新包内同名文件，**不会删除安装目录里不在更新包内的文件**；但用户数据仍建议放 `%APPDATA%` / `%LOCALAPPDATA%` 下自己的子目录，避免与更新包同路径而被覆盖。
- 替换过程先备份、失败自动回滚；**更新成功默认保留最近 3 份整目录备份**（`backup_keep_count=1..50`），仅自动清理更旧备份，`install_halt` 与未消费结果引用的备份始终保留。结果写入 `update_result.txt`（含 `status=rollback_failed` / `wait_timeout` 等），请在新版本启动时调用 `consume_update_result()` 读取并提示用户。`rollback_failed` 被消费后会持久化 `install_halt` 到 `state.json`，后续 `install()` 仍拒绝新更新，人工恢复安装目录后必须显式调用 `clear_install_halt()` 才解除；`rolled_back` 会按备份恢复并重启旧版。
- 面向外部用户分发前，请为 exe 做 Authenticode 代码签名，并通过 `AutoUpdater(..., exe_verifier=...)` 校验签名者；杀毒软件可能拦截自动替换自身 exe。
- **抗回滚/冻结保护**：manifest 可选 `expires`（UTC ISO8601，过期即拒绝）与 `published_at`（UTC）；客户端以**已成功安装并消费**的 `installed_version` / `installed_published_at` 作为水位基线（`highest_seen_*` 仅作日志提示，不阻断正常更新），按 `channel` 隔离工作目录与 `state.json`。v1.5.0 默认 `rollback_guard="warn"`：低于水位或 `published_at` 回退的候选/下载/安装复核会告警放行且不降低水位；`policy="strict"` 恢复硬拒绝（`rollback_blocked` / 原错误）；人工应急也可用 `allow_rollback=True` 或 `rollback_guard="allow"`，确认后调用 `reset_rollback_state()`。`expires` 只缓解冻结攻击，无法替代短周期检查与密钥保护。
- 预发布版本按 SemVer 2.0 比较：`1.2.0-beta.1 < 1.2.0-beta.2 < 1.2.0`；`app_name` / `channel` / manifest 文件名统一拒绝 Windows 保留名（`CON`、`NUL` 等）、尾随点/连字符、路径分隔符与空格；`app_name` 仅允许字母数字与 `._-`（1–64 位），manifest 文件名仅允许 `[A-Za-z0-9._-]+.json`；`channel` 入口统一小写归一（`Stable` 与 `stable` 等价）。
- 私钥不要提交到仓库：用 `tools/keygen.py` 生成后离线保存或放 CI Secret；`keygen.py` 会尽量收紧权限（Windows 使用 `icacls`），`*.key.bak.*`、`.env*`、`*.pem` 等已纳入 `.gitignore`；`make_release.py` 发现密钥/凭据文件会直接拒绝打包。

更多安全模型与漏洞报告方式见 [SECURITY.md](SECURITY.md)。

## 30 秒快速开始（复用模板）

1. 克隆/复制本仓库到你的工程，生成签名密钥（私钥不要进仓库）：

```bash
# 按实际项目修改变量（Windows PowerShell 用 $APP_NAME = "YourApp"; $REPO = "yourname/$APP_NAME"）
APP_NAME="YourApp"
REPO="yourname/$APP_NAME"
git clone https://github.com/zqCharlie/win-auto-update.git "$APP_NAME"
cd "$APP_NAME"
# 新项目：切断模板历史与继承的 tag，换成自己的远端（保留模板仓库本身时改用方式 B）
rm -rf .git && git init -b main
python tools/keygen.py --out keys/update_private.key
# 终端会打印 key_id、公钥以及客户端 trusted_keys 配置
```

2. 初始化你的项目配置（`--target ../已有工程` 可给已有工程复制接入工具与配置）：

```bash
python tools/init_project.py --app "$APP_NAME" --exe "$APP_NAME.exe" --version 1.0.0 \
    --github-repo "$REPO" --gitee-repo "$REPO" \
    --sign-key keys/update_private.key
# 需要同时生成 CI / publish-release workflow / pyproject.toml / SECURITY.md / README.md 骨架时加 --with-ci
```

生成：`autoupdate.json`（发布配置：应用名/exe/路径/更新源，含 `template_version`）、`autoupdate_config.py`（客户端常量，已含 `MANIFEST_URLS`、`STATE_CHANNEL="stable"`、`BACKUP_KEEP_COUNT=3`、`UPDATE_POLICY="balanced"` 与自动推导的 `TRUSTED_KEYS`）、`AUTOUPDATE.md`（本项目接入说明）、`.autoupdate-template.json`（模板版本与文件哈希，用于后续升级）；同时复制 `updater/app_updater.py`、`tools/*`、`examples/` 与回归测试到目标工程，并在 `.gitignore` 追加 `keys/`、`*.key`、`*.key.bak.*`、`.env*`、`*.pem`、`*.p12`、`*.pfx`、`release/`、`dist/`、`*.spec`、`__pycache__/`。若 `--sign-key` 在目标目录外，配置只写约定相对路径 `keys/update_private.key`，发布时用 `AUTOUPDATE_SIGN_KEY` 或把私钥放回约定路径。`--with-ci` 会额外生成 `.github/workflows/publish-release.yml`：测试、构建与 dry-run 完成后才从 `UPDATE_SIGN_KEY` secret 恢复签名私钥（支持 64 位 hex 或 base64 32 字节），发布结束自动清理临时文件；workflow action 固定 commit SHA、PyInstaller/pip 固定版本。

3. 客户端接入（完整线程安全 Tkinter 示例见 `examples/main_with_autoupdate.py`）：

```python
from app_updater import AutoUpdater
import autoupdate_config as cfg

updater = AutoUpdater(
    app_name=cfg.APP_NAME,
    current_version=cfg.APP_VERSION,
    exe_name=cfg.EXE_NAME,
    manifest_urls=cfg.MANIFEST_URLS,
    trusted_keys=cfg.TRUSTED_KEYS,
    channel=cfg.STATE_CHANNEL,               # stable / beta 等通道隔离状态与工作目录
    backup_keep_count=3,                     # 成功后保留最近 3 份备份（1..50），只清理更旧备份
    policy=getattr(cfg, "UPDATE_POLICY", "balanced"),  # 默认 balanced（仅告警）；"strict" 恢复 v1.4.7 硬拒绝
    log=print,
)
result = updater.consume_update_result()   # 上次替换结果：失败时提示用户；成功后保留最近备份并清理更旧备份
# 返回 status=rollback_failed 时：提示用户从备份/日志恢复，确认后调用 updater.clear_install_halt()
# 文档/UI 需要区分 check() 无更新原因时，可读 updater.get_last_check_status()
updater.cleanup()
# 推荐用 UpdateSession 在一次更新流程中统一持有实例锁（防止中途 cleanup 删下载包/staging）
with updater.session() as session:
    if session.check():                    # 并发探测全部源，取最高版本；不抛异常
        session.download(progress=lambda done, total: True)
        session.extract()
        session.install()                  # 返回后主程序必须马上退出（sys.exit(0) / os._exit(0)）
```

   `policy` 可配置项：`elevated_install` / `protected_install_dir` / `rollback_guard`，每项取 `"block"` / `"warn"` / `"allow"`；预设 `"balanced"`（默认，三项均为 `warn`）、`"strict"`（三项均为 `block`）。也可传规则字典部分覆盖（未写键仍为 `warn`）。`warn` 不阻断，只在日志与 `get_policy_warnings()` / `last_check_status["policy_warnings"]` 记录。

4. 打包并发布（产物默认在 `release/<source>/`：`$APP_NAME-1.0.0-win64.zip` 与已签名 `latest.json`；工作流示例会自动从 `autoupdate.json` 读取应用名、exe 名与产物路径）：

```bash
pyinstaller --noconfirm --onedir --name "$APP_NAME" main.py

# 版本单一来源：一次同步 autoupdate.json 与 autoupdate_config.py 的 APP_VERSION
python tools/bump_version.py 1.0.0

# 先构建各源产物并校验，不联网（会校验配置/客户端版本与 --version 一致）
python tools/publish_release.py --version 1.0.0 --dry-run

# 正式上传：Windows PowerShell 用 $env:GITHUB_TOKEN / $env:GITEE_TOKEN；Linux/macOS 用 export
python tools/publish_release.py --version 1.0.0 --notes "修复若干问题"
```

`publish_release.py` 按 `autoupdate.json` 的 `sources` 逐源构建并发布：
- `github-release`：用 `GITHUB_TOKEN`/`GH_TOKEN` 创建/更新 Release，替换上传 zip 与 `latest.json`；有 token 的线上版本检查分页走 Releases API，只按同名 manifest 附件判定通道（stable `latest.json` 跳过 prerelease/预发布 tag，beta `latest-beta.json` 只看同名附件），无 token 遇到 404 会与公开 API 交叉确认，私有仓库/权限不足显式失败而非误判未发布；
- `gitee-release`：用 `GITEE_TOKEN` 创建 Release、上传 zip 附件，并把 manifest 提交到 `update/latest.json`（raw 可读）；每次发布会向目标分支提交一条 `chore: 更新 ... 更新清单` 提交（预期行为，可用 source `branch` 指向独立分支隔离）；
- `static`：只生成产物并打印手动上传提示（OSS/COS/自建静态站点）；加 `--verify-static` 时回读 `manifest_url` 校验 version/sha256/size，否则标记 manual 提示手工校验。

发布命令支持 `--expires <UTC时间>`（必须晚于当前时间 1 小时以上且晚于 `published_at`）；`--notes` 未传时保留已有 Release 说明，显式 `--notes ""` 才清空；`make_release.py` 遇到密钥/凭据文件（`keys/`、`*.key`、`*.pem`、`.env*`、`id_rsa` 等）无条件拒绝打包，`publish_release.py` 默认启用 `--fail-on-sensitive` 同时拒绝疑似配置/数据文件；发布日志 URL 已脱敏 query/userinfo。

发布前会校验版本一致性（不一致直接拒绝并提示先跑 `bump_version.py`），并抓取各源**线上 manifest 版本**做单调性检查：线上更高版本默认拒绝，`--republish`/同版本仅允许等于，`--allow-downgrade` 才放行；线上抓取失败默认失败（离线环境可显式 `--offline-check`）。**GitHub 有 token 时按 manifest 附件归属通道**：分页枚举全部 Release，只纳入存在同名 manifest 附件的 Release（纯源码 tag Release 忽略、不回退 tag）；稳定清单 `latest.json` 跳过 prerelease 或预发布 tag，`latest-beta.json` 只看同名附件，因此发布 stable 1.4.4 不会被 1.5.0-beta.1 拦截。同版本重发自动按 `--republish` 处理（dry-run 后直接正式发布不会失败），更低版本默认拒绝；`bump_version.py` 同样默认拒绝降级，需显式 `--allow-downgrade`。所有选中源在构建前统一预检（名称唯一/type/参数/out 冲突，`zip_url_base` 模板占位符与 http(s) 校验、`--expires` 格式与时间窗口、`--min-version` 格式且不得高于发布版本——全部复用 `make_release.py` 的共享校验函数，失败时 `release/` 下零新文件）。正式发布后按源回读校验：GitHub 查 Release API 附件（有 asset id 时下载比对字节，兼容 prerelease/回填旧版本，附件列表分页），Gitee 查 Contents API 内容并校验 Release zip 附件大小，static 仅在 `--verify-static` 时回读 `manifest_url`（`--no-verify` 可跳过）；Gitee 已有 Release 会尽力同步说明/预发布标记，替换附件失败会尝试恢复旧包（最多 2 次），恢复失败或 zip 成功但 manifest 上传/提交失败会明确提示“需立即重试同版本发布”；Gitee manifest 提交遇到 409/422 会刷新最新 sha 重试一次。多源结果末尾汇总，全部源被跳过（没有任何源完成发布）也返回非零并提示 `--source <name>` 补发。幂等 HTTP 请求（GET/DELETE/PUT）对 429/5xx/网络错误自动指数退避+抖动重试并尊重 `Retry-After`（支持秒数与 HTTP-date），POST 不重试；manifest URL 回读外层 5 次重试与内部请求重试不叠加。`--skip-missing-tokens` 与 `--dry-run` 不发起线上检查。

5. 本地端到端自测（无需外网 / 真实 exe）：`python tools/self_test.py`（覆盖 `UpdateSession` 与临时目录 `publish_release --dry-run`）；单元测试：`python -m unittest discover -s tests -v`（当前 202 项：199 通过、3 项 Windows-only 跳过）；静态检查：`ruff check .`；CI 启用 `coverage` 且门槛 `--fail-under=80`。

6. 升级已接入工程的模板文件（默认不覆盖本地改过的文件）：`python tools/init_project.py --target . --upgrade`；本地有改动时加 `--force` 表示保留本地修改并继续升级其他未改文件，只有明确要覆盖本地修改时才加 `--overwrite-local`；只看计划加 `--print-only`（有本地冲突时也会打印“将更新/将保留本地修改”的完整计划并 exit 0，不写文件）。模板元数据记录 `schema_version`、`config_name`、`client_name`、`guide_name` 与初始化选项（`include_tests` / `include_ci`），升级会按选项补齐新版本新增的测试与脚手架并保持多通道文件名（老元数据缺少 options 时自动推断）。

> 自动发布工作流（`examples/workflows/publish-release.yml`）已加并发保护，只允许在分支上 dispatch；配置文件名通过 `CONFIG_JSON` / `CLIENT_CONFIG` 环境变量传入（`init_project --with-ci --config-prefix beta` 会自动替换为 beta 文件名，校验/同步版本/提交/发布均带 `--config "$env:CONFIG_JSON"`）；先校验输入版本大于当前配置版本；在测试/构建/dry-run 完成后才从仓库 Secret `UPDATE_SIGN_KEY`（64 位 hex 或 base64 32 字节）恢复签名私钥到临时文件并通过 `AUTOUPDATE_SIGN_KEY` 传给发布脚本，结束后 `always()` 清理；workflow 固定 action SHA 与 PyInstaller 版本；**`notes` 留空时不传 `--notes`**（保留线上已有 Release 说明），填写才覆盖；版本提交连同 `pyproject.toml` 一起提交并推送分支，**发布与回读校验成功后才创建/校验 tag**（已存在 tag 只校验指向、不 force 移动）；发布后显式 `gh workflow run mirror-gitee.yml`（可配 `MIRROR_TOKEN`）。

> beta 通道提示：GitHub 的 `releases/latest` 只指向非 prerelease，beta 版本请使用 Gitee/static 源或独立清单地址；可用 `init_project.py --config-prefix beta` 生成 `autoupdate-beta.json` / `autoupdate_config_beta.py` / `AUTOUPDATE_BETA.md`，默认派生 `latest-beta.json`、`release-beta` 与客户端 `STATE_CHANNEL="beta"`，避免覆盖稳定通道配置并隔离本机状态；`--with-ci` 生成的 workflow 也会引用 beta 文件名。

> 首次发版前，如果尚未初始化，`autoupdate_config.py` 不存在时示例会回退到占位符并提示配置，不会去请求必然 404 的地址。

## 多数据源（如实说明）

`manifest_urls` 中的源会被**并发探测**（上次成功的源优先调度）：单源超时 `source_timeout`（默认 5s），总预算 `check_budget`（默认 8s）；返回结果中取**版本号最高**的一个。某个源失败（断网/404/签名失败/格式错误）只记脱敏日志并跳过；全部失败返回 `None` 且不记节流时间，并在随后 `failure_backoff` 窗口内打印跳过日志（`force=True` 可立即重试）。效果是「多源取最新、单源故障自动兜底」，而不是严格的「主源失败才用备源」。

- 全部源失败时记录 `last_failure` 并做短退避（默认 600 秒，`force=True` 可绕过），不污染成功节流 `last_check`；
- `check()` 返回 `None` 时可通过 `get_last_check_status()` 获取结构化原因（`throttled/backoff/failed/up_to_date/rollback_blocked/install_not_effective/not_checked`）；每次 `check()` 都会清空旧 `_manifest`，`download()` 前会重新校验版本高于当前、未过期、未越过已安装水位与 `max_download_size` 上限（manifest 缺 `size` 时也按上限强制拦截）；
- 相对 `url` 相对于「提供该 manifest 的源」解析；
- Gitee 没有 `latest/download` 固定别名：`publish_release.py` 会把 `latest.json` 提交到配置里的 `manifest_path`（默认 `update/latest.json`），用 raw 地址 `https://gitee.com/<owner>/<repo>/raw/<branch>/update/latest.json`；zip 的绝对地址用 `zip_url_base` 展开为 `https://gitee.com/<owner>/<repo>/releases/download/<tag>`；
- Gitee 社区版单个附件限制 100MB，超限时 `make_release.py` 会提前报错。

## 目录结构

```
win-auto-update/
├── README.md                 # 本文件：定位、快速开始、安全提示、文档索引
├── SKILL.md                  # 项目技能说明（给 AI 助手/新项目按步骤复用）
├── LICENSE                   # MIT
├── SECURITY.md               # 安全模型与私密报告
├── CHANGELOG.md              # 版本变更
├── pyproject.toml            # requires-python >= 3.10、工具配置
├── autoupdate.example.json   # autoupdate.json 配置模板
├── updater/app_updater.py    # 客户端单文件模块（Ed25519 验签、校验、替换）
├── tools/init_project.py     # 初始化/复制接入：生成配置、.gitignore、模板元数据与升级入口
├── tools/bump_version.py     # 同步 autoupdate.json 与客户端 APP_VERSION（可选本地 tag）
├── tools/make_release.py     # 发布端：打包 zip、回读校验、生成并签名 latest.json（支持 --config）
├── tools/publish_release.py  # 多源发布：GitHub Release / Gitee Release / static（--dry-run）
├── tools/keygen.py           # 生成 Ed25519 更新签名密钥
├── tools/self_test.py        # 本地端到端自测
├── examples/main_with_autoupdate.py  # 线程安全 Tkinter 接入示例（优先读生成配置）
├── examples/workflows/publish-release.yml # GitHub Actions 自动发布示例
├── docs/技术方案.md          # 架构、API、安全模型、发布、调整与验收
├── docs/复用指南.md          # 新项目复用、配置 schema、发布与排障
├── tests/                    # unittest 测试集（含初始化/发布/Windows bat 冒烟）
└── .github/workflows/        # CI（Windows/Linux × 3.10–3.14，ruff + unittest + coverage 门槛 + self_test）与 Gitee 镜像（无 --force，推送后校验）
```

## 文档索引

| 文档 | 内容 |
|---|---|
| [SKILL.md](SKILL.md) | 作为项目技能使用时的分步指引与硬性约束 |
| [docs/复用指南.md](docs/复用指南.md) | 两种接入方式、`init_project.py` 参数、`autoupdate.json` schema、发布/CI/排障 |
| [docs/技术方案.md](docs/技术方案.md) | 架构、信任链与签名、manifest 字段、API 参数、事务式替换、发布流程、验收清单 |
| [SECURITY.md](SECURITY.md) | 威胁模型、支持版本、私密漏洞报告、密钥轮换 |
| [CHANGELOG.md](CHANGELOG.md) | 版本变更与升级说明 |
| [examples/main_with_autoupdate.py](examples/main_with_autoupdate.py) | 可直接改造的主程序接入示例 |

## 许可

[MIT](LICENSE) © 2026 zqCharlie
