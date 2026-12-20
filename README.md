# win-auto-update

Windows exe 自动在线更新（无服务器 · Python 3.10+ / PyInstaller）。更新包与 `latest.json` 放在任意静态可读位置（GitHub / Gitee Releases、OSS/COS、共享盘、本地目录），exe 自己完成 **检查 → 验签 → 下载 → SHA256 校验 → 解压 → 退出 → 事务式替换（备份/失败回滚） → 重启**。

> **定位说明**：本仓库是通用更新器库/模板，不是可直接分发的业务 App。README 中的 `MyApp`、`<owner>/<repo>` 与 GitHub/Gitee manifest 地址均为示例/占位符；仓库 Release 是源码版本，不包含 `MyApp` 更新包。接入后请用 `tools/make_release.py` 自行发布 zip 与已签名 `latest.json`。

> GitHub 为唯一事实源：<https://github.com/zqCharlie/win-auto-update>（`main`）；Gitee 同步镜像：<https://gitee.com/zqcharlie9/win-auto-update>（当前人工同步；配置 `GITEE_SSH_KEY` / `GITEE_REPO` 后由 mirror workflow 单向自动同步）。请到 GitHub 提 Issue / PR。

## 安全提示（务必先读）

- **manifest 默认必须带 Ed25519 签名**：客户端需配置 `trusted_keys = {"<key_id>": "<公钥>"}`，未签名 / 被篡改 / 未知 `key_id` 的 manifest 会被拒绝。`allow_unsigned=True` 仅限本地测试。
- **远程更新源默认只允许 https**；`http` 需显式 `allow_insecure_http=True`，`file://`、UNC、本地盘符需显式 `allow_local_sources=True`。
- **安装目录必须在用户可写位置**（推荐 `%LOCALAPPDATA%\Programs\<App>`），不要装进 `Program Files`；**用户数据不要放安装目录**（替换会镜像式删除旧文件，数据请放 `%APPDATA%` / `%LOCALAPPDATA%` 下自己的子目录）。
- 替换过程先备份、失败自动回滚；结果写入 `update_result.txt`（含 `status=wait_timeout` 安全中止），请在新版本启动时调用 `consume_update_result()` 读取并提示用户。
- 面向外部用户分发前，请为 exe 做 Authenticode 代码签名，并通过 `AutoUpdater(..., exe_verifier=...)` 校验签名者；杀毒软件可能拦截自动替换自身 exe。
- 预发布版本按 SemVer 2.0 比较：`1.2.0-beta.1 < 1.2.0-beta.2 < 1.2.0`；`app_name` 仅允许字母数字与 `._-`（1–64 位）。
- 私钥不要提交到仓库：用 `tools/keygen.py` 生成后离线保存或放 CI Secret。

更多安全模型与漏洞报告方式见 [SECURITY.md](SECURITY.md)。

## 30 秒快速开始

1. 拷贝 `updater/app_updater.py` 到你的工程（单文件、零第三方依赖，`from app_updater import AutoUpdater`）。
2. 生成签名密钥（私钥文件不要进仓库）：

```bash
python tools/keygen.py --out keys/update_private.key
# 终端会打印 key_id、公钥以及客户端 trusted_keys 配置
```

3. 打包并发布（会生成 `MyApp-1.2.1-win64.zip` 与带 `signature`/`key_id` 的 `latest.json`）：

```bash
python tools/make_release.py --app MyApp --version 1.2.1 --src dist/MyApp \
    --sign-key keys/update_private.key --notes "修复若干问题"
```

4. 客户端接入（完整线程安全 Tkinter 示例见 `examples/main_with_autoupdate.py`）：

```python
from app_updater import AutoUpdater

updater = AutoUpdater(
    app_name="MyApp",
    current_version="1.2.1",
    manifest_urls=[
        "https://gitee.com/<owner>/<repo>/raw/main/update/latest.json",
        "https://github.com/<owner>/<repo>/releases/latest/download/latest.json",
    ],
    trusted_keys={"<key_id>": "<64位十六进制Ed25519公钥>"},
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

5. 本地端到端自测（无需外网 / 真实 exe）：`python tools/self_test.py`；单元测试：`python -m unittest discover -s tests -v`。

> 首次发版前示例里的 `<owner>/<repo>`、`<key_id>` 占位符保持原样，程序会提示配置，不会去请求必然 404 的地址。

## 多数据源（如实说明）

`manifest_urls` 中的源会被**并发探测**（上次成功的源优先调度）：单源超时 `source_timeout`（默认 5s），总预算 `check_budget`（默认 8s）；返回结果中取**版本号最高**的一个。某个源失败（断网/404/签名失败/格式错误）只记脱敏日志并跳过；全部失败返回 `None` 且不记节流时间。效果是「多源取最新、单源故障自动兜底」，而不是严格的「主源失败才用备源」。

- 相对 `url` 相对于「提供该 manifest 的源」解析；
- Gitee 没有 `latest/download` 固定别名：把 `latest.json` 提交到仓库（如 `update/latest.json`），用 raw 地址 `https://gitee.com/<owner>/<repo>/raw/<默认分支>/update/latest.json`，zip 的绝对地址用 `--url-base https://gitee.com/<owner>/<repo>/releases/download/<tag>` 生成；
- Gitee 社区版附件单文件 ≤ 100MB，`make_release.py` 会对 Gitee 超限直接报错。

## 目录结构

```
win-auto-update/
├── README.md                 # 本文件：定位、快速开始、安全提示、文档索引
├── LICENSE                   # MIT
├── SECURITY.md               # 安全模型与私密报告
├── CHANGELOG.md              # 版本变更
├── pyproject.toml            # requires-python >= 3.10、工具配置
├── updater/app_updater.py    # 客户端单文件模块（Ed25519 验签、校验、替换）
├── tools/make_release.py     # 发布端：打包 zip、回读校验、生成并签名 latest.json
├── tools/keygen.py           # 生成 Ed25519 更新签名密钥
├── tools/self_test.py        # 本地端到端自测
├── examples/main_with_autoupdate.py  # 线程安全 Tkinter 接入示例
├── docs/技术方案.md          # 架构、API、发布、复用、调整、验收（唯一细节来源）
├── tests/                    # unittest 测试集
└── .github/workflows/        # CI（Windows/Linux × 3.10–3.14，ruff + unittest + self_test）与 Gitee 镜像
```

## 文档索引

| 文档 | 内容 |
|---|---|
| [docs/技术方案.md](docs/技术方案.md) | 架构、信任链与签名、manifest 字段、API 参数、事务式替换、发布流程、复用与二次开发、风险与验收清单 |
| [SECURITY.md](SECURITY.md) | 威胁模型、支持版本、私密漏洞报告、密钥轮换 |
| [CHANGELOG.md](CHANGELOG.md) | 版本变更与 1.1.x → 1.2.x 迁移说明 |
| [examples/main_with_autoupdate.py](examples/main_with_autoupdate.py) | 可直接改造的主程序接入示例 |

## 许可

[MIT](LICENSE) © 2026 zqCharlie