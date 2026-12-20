# Changelog

本文件记录所有重要变更。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本遵循语义化版本。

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