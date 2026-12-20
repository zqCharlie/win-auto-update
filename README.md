# win-auto-update

Windows exe 自动在线更新（无服务器 · Python 3.10+ / PyInstaller）。更新包与 `latest.json` 放在任意静态可读位置（GitHub / Gitee Releases、OSS/COS、共享盘、本地目录），exe 自己完成 **检查 → 验签 → 下载 → SHA256 校验 → 解压 → 退出 → 事务式替换（备份/失败回滚） → 重启**。

> **定位说明（v1.3.0 起）**：本仓库是可复用的自动更新模板/项目技能，不是业务 App，也不把任何具体项目的应用名、路径或仓库写死在更新器里。新项目克隆模板或对已有工程运行 `tools/init_project.py`，生成项目专属的 `autoupdate.json` 与 `autoupdate_config.py`；再用 `tools/publish_release.py` 发布到自己的 GitHub/Gitee 更新源。README 中的 `MyApp`、`<owner>/<repo>` 仅用于演示；仓库 Release 是源码版本，不包含业务更新包。

> GitHub 为唯一事实源：<https://github.com/zqCharlie/win-auto-update>（`main`）；Gitee 同步镜像：<https://gitee.com/zqcharlie9/win-auto-update>（配置 `GITEE_SSH_KEY` / `GITEE_REPO` 后由 mirror workflow 单向自动同步）。请到 GitHub 提 Issue / PR。

## 安全提示（务必先读）

- **manifest 默认必须带 Ed25519 签名**：客户端需配置 `trusted_keys = {"<key_id>": "<公钥>"}`，未签名 / 被篡改 / 未知 `key_id` 的 manifest 会被拒绝。`allow_unsigned=True` 仅限本地测试。
- **远程更新源默认只允许 https**；`http` 需显式 `allow_insecure_http=True`，`file://`、UNC、本地盘符需显式 `allow_local_sources=True`。
- **安装目录必须在用户可写位置**（推荐 `%LOCALAPPDATA%\Programs\<App>`），不要装进 `Program Files`；**用户数据不要放安装目录**（替换会镜像式删除旧文件，数据请放 `%APPDATA%` / `%LOCALAPPDATA%` 下自己的子目录）。
- 替换过程先备份、失败自动回滚；结果写入 `update_result.txt`（含 `status=wait_timeout` 安全中止），请在新版本启动时调用 `consume_update_result()` 读取并提示用户。
- 面向外部用户分发前，请为 exe 做 Authenticode 代码签名，并通过 `AutoUpdater(..., exe_verifier=...)` 校验签名者；杀毒软件可能拦截自动替换自身 exe。
- 预发布版本按 SemVer 2.0 比较：`1.2.0-beta.1 < 1.2.0-beta.2 < 1.2.0`；`app_name` 仅允许字母数字与 `._-`（1–64 位）。
- 私钥不要提交到仓库：用 `tools/keygen.py` 生成后离线保存或放 CI Secret。

更多安全模型与漏洞报告方式见 [SECURITY.md](SECURITY.md)。

## 30 秒快速开始（复用模板）

1. 克隆/复制本仓库到你的工程，生成签名密钥（私钥不要进仓库）：

```bash
# 按实际项目修改变量（Windows PowerShell 用 $APP_NAME = "YourApp"; $REPO = "yourname/$APP_NAME"）
APP_NAME="YourApp"
REPO="yourname/$APP_NAME"
git clone https://github.com/zqCharlie/win-auto-update.git "$APP_NAME"
cd "$APP_NAME"
python tools/keygen.py --out keys/update_private.key
# 终端会打印 key_id、公钥以及客户端 trusted_keys 配置
```

2. 初始化你的项目配置（`--target ../已有工程` 可给已有工程复制接入工具与配置）：

```bash
python tools/init_project.py --app "$APP_NAME" --exe "$APP_NAME.exe" --version 1.0.0 \
    --github-repo "$REPO" --gitee-repo "$REPO" \
    --sign-key keys/update_private.key
```

生成：`autoupdate.json`（发布配置：应用名/exe/路径/更新源）、`autoupdate_config.py`（客户端常量，已含 `MANIFEST_URLS` 与自动推导的 `TRUSTED_KEYS`）、`AUTOUPDATE.md`（本项目接入说明）。`updater/app_updater.py`、`tools/*` 已就位。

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
    log=print,
)
result = updater.consume_update_result()   # 上次替换结果：失败时提示用户；成功后自动清理 backup
updater.cleanup()
manifest = updater.check()                 # 并发探测全部源，取最高版本；不抛异常
if manifest:
    updater.download(progress=lambda done, total: True)
    updater.extract()
    updater.install()                      # 返回后主程序必须马上退出（sys.exit(0) / os._exit(0)）
```

4. 打包并发布（产物默认在 `release/<source>/`：`$APP_NAME-1.0.0-win64.zip` 与已签名 `latest.json`；工作流示例会自动从 `autoupdate.json` 读取应用名、exe 名与产物路径）：

```bash
pyinstaller --noconfirm --onedir --name "$APP_NAME" main.py

# 先构建各源产物并校验，不联网
python tools/publish_release.py --version 1.0.0 --dry-run

# 正式上传：Windows PowerShell 用 $env:GITHUB_TOKEN / $env:GITEE_TOKEN；Linux/macOS 用 export
python tools/publish_release.py --version 1.0.0 --notes "修复若干问题"
```

`publish_release.py` 按 `autoupdate.json` 的 `sources` 逐源构建并发布：
- `github-release`：用 `GITHUB_TOKEN`/`GH_TOKEN` 创建/更新 Release，替换上传 zip 与 `latest.json`；
- `gitee-release`：用 `GITEE_TOKEN` 创建 Release、上传 zip 附件，并把 manifest 提交到 `update/latest.json`（raw 可读）；
- `static`：只生成产物并打印手动上传提示（OSS/COS/自建静态站点）。

5. 本地端到端自测（无需外网 / 真实 exe）：`python tools/self_test.py`；单元测试：`python -m unittest discover -s tests -v`；静态检查：`ruff check .`。

> 首次发版前，如果尚未初始化，`autoupdate_config.py` 不存在时示例会回退到占位符并提示配置，不会去请求必然 404 的地址。

## 多数据源（如实说明）

`manifest_urls` 中的源会被**并发探测**（上次成功的源优先调度）：单源超时 `source_timeout`（默认 5s），总预算 `check_budget`（默认 8s）；返回结果中取**版本号最高**的一个。某个源失败（断网/404/签名失败/格式错误）只记脱敏日志并跳过；全部失败返回 `None` 且不记节流时间。效果是「多源取最新、单源故障自动兜底」，而不是严格的「主源失败才用备源」。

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
├── tools/init_project.py     # 初始化/复制接入：生成 autoupdate.json、客户端配置与接入说明
├── tools/make_release.py     # 发布端：打包 zip、回读校验、生成并签名 latest.json（支持 --config）
├── tools/publish_release.py  # 多源发布：GitHub Release / Gitee Release / static（--dry-run）
├── tools/keygen.py           # 生成 Ed25519 更新签名密钥
├── tools/self_test.py        # 本地端到端自测
├── examples/main_with_autoupdate.py  # 线程安全 Tkinter 接入示例（优先读生成配置）
├── examples/workflows/publish-release.yml # GitHub Actions 自动发布示例
├── docs/技术方案.md          # 架构、API、安全模型、发布、调整与验收
├── docs/复用指南.md          # 新项目复用、配置 schema、发布与排障
├── tests/                    # unittest 测试集（含初始化/发布/Windows bat 冒烟）
└── .github/workflows/        # CI（Windows/Linux × 3.10–3.14，ruff + unittest + self_test）与 Gitee 镜像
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
