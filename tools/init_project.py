#!/usr/bin/env python3
"""把 win-auto-update 初始化为一个具体软件的自动更新配置。

两种用法（APP_NAME / REPO 按目标项目替换，不要写死示例名）：
  1) 克隆本仓库后，直接在仓库根目录执行，生成 autoupdate.json / autoupdate_config.py：
       APP_NAME=YourApp; REPO=yourname/YourApp
       python tools/init_project.py --app "$APP_NAME" --exe "$APP_NAME.exe" --version 1.0.0 \
           --github-repo "$REPO" --gitee-repo "$REPO" \
           --sign-key keys/update_private.key

  2) 给已有工程接入（复制 updater、发布工具、配置与接入说明到目标目录）：
       python tools/init_project.py --target "../$APP_NAME" --app "$APP_NAME" \
           --exe "$APP_NAME.exe" --github-repo "$REPO" --gitee-repo "$REPO" \
           --sign-key "../$APP_NAME/keys/update_private.key"

所有项目身份、路径、仓库与 manifest 地址都写入生成的文件，不在 updater 代码里硬编码。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "updater") not in sys.path:
    sys.path.insert(0, str(_ROOT / "updater"))

from app_updater import (  # noqa: E402
    APP_NAME_RE,
    PLATFORM_RE,
    VERSION_RE,
    ed25519_publickey,
    public_key_id,
    validate_exe_name,
    validate_manifest_name,
)
from app_updater import __version__ as TEMPLATE_VERSION  # noqa: E402

_APP_RE = APP_NAME_RE
_PLATFORM_RE = PLATFORM_RE
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")

_COPY_FILES = [
    "updater/app_updater.py",
    "tools/init_project.py",
    "tools/keygen.py",
    "tools/make_release.py",
    "tools/publish_release.py",
    "tools/bump_version.py",
]
_COPY_EXTRA_FILES = [
    "tools/self_test.py",
    "examples/main_with_autoupdate.py",
    "examples/workflows/publish-release.yml",
    "tests/test_updater.py",
    "tests/test_ed25519.py",
    "tests/test_release.py",
    "tests/test_windows_bat_smoke.py",
    "tests/test_init_and_publish.py",
]
_GITIGNORE_MARKER = "# win-auto-update"
_GITIGNORE_LINES = [
    "keys/", "*.key", "*.key.bak.*", ".env", ".env.*", "*.pem", "*.p12", "*.pfx",
    "release/", "__pycache__/",
]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _copy_plan(include_tests: bool) -> list[str]:
    return list(_COPY_FILES) + (list(_COPY_EXTRA_FILES) if include_tests else [])


def _merge_gitignore(existing: str, extra_lines: list[str] | None = None) -> tuple[str, bool]:
    lines = existing.splitlines()
    stripped = {ln.strip() for ln in lines}
    wanted = list(_GITIGNORE_LINES)
    for extra in extra_lines or []:
        extra = str(extra or "").strip()
        if extra and extra not in wanted:
            wanted.append(extra)
    missing = [ln for ln in wanted if ln not in stripped]
    if not missing:
        return existing, False
    out = existing
    if out and not out.endswith("\n"):
        out += "\n"
    if _GITIGNORE_MARKER not in lines:
        if out and not out.endswith("\n\n"):
            out += "\n"
        out += _GITIGNORE_MARKER + "\n"
    out += "\n".join(missing) + "\n"
    return out, True


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _validate(value: str, regex: re.Pattern, label: str) -> str:
    text = str(value or "").strip()
    if not regex.match(text):
        raise SystemExit(f"非法的 {label}: {value!r}")
    return text


def _validate_branch(value: str, label: str = "--branch") -> str:
    """与 publish_release._validate_branch 一致：拒绝 ..、绝对路径与首尾斜杠。"""
    text = str(value or "").strip()
    if (not text or ".." in text or "//" in text or text.startswith("/") or text.endswith("/")
            or not _BRANCH_RE.match(text)):
        raise SystemExit(f"非法的 {label}: {value!r}")
    return text


def _read_trusted_key(sign_key: Path | None) -> tuple[dict[str, str], str]:
    if sign_key is None:
        return {"<key_id>": "<64位十六进制Ed25519公钥>"}, "keys/update_private.key"
    try:
        seed = bytes.fromhex(sign_key.read_text("utf-8").strip())
    except OSError as exc:
        raise SystemExit(f"无法读取 --sign-key {sign_key}: {exc}") from exc
    except ValueError as exc:
        raise SystemExit("签名私钥格式错误：应为 64 位十六进制 Ed25519 种子") from exc
    if len(seed) != 32:
        raise SystemExit("签名私钥长度错误：Ed25519 种子必须是 32 字节（64 位十六进制）")
    pub = ed25519_publickey(seed)
    return {public_key_id(pub): pub.hex()}, str(sign_key)


def _build_config(app: str, exe: str, version: str, platform: str,
                  github_repo: str | None, gitee_repo: str | None,
                  branch: str, manifest_name: str, dist: str, out: str,
                  sign_key_text: str, client_config: str = "autoupdate_config.py") -> dict:
    sources = []
    if github_repo:
        sources.append({
            "name": "github",
            "type": "github-release",
            "repo": github_repo,
            "branch": branch,
            "tag_prefix": "v",
            "manifest_url": f"https://github.com/{github_repo}/releases/latest/download/{manifest_name}",
        })
    if gitee_repo:
        sources.append({
            "name": "gitee",
            "type": "gitee-release",
            "repo": gitee_repo,
            "branch": branch,
            "tag_prefix": "v",
            "manifest_url": f"https://gitee.com/{gitee_repo}/raw/{branch}/update/{manifest_name}",
            "zip_url_base": f"https://gitee.com/{gitee_repo}/releases/download/{{tag}}",
            "manifest_path": f"update/{manifest_name}",
        })
    return {
        "schema_version": 1,
        "template_version": TEMPLATE_VERSION,
        "app": {
            "name": app,
            "exe": exe,
            "version": version,
            "platform": platform,
        },
        "paths": {
            "dist": dist,
            "out": out,
            "sign_key": sign_key_text,
            "manifest_name": manifest_name,
            "client_config": client_config,
        },
        "release": {
            "notes": "",
        },
        "sources": sources,
    }


def _render_client_config(app: str, exe: str, version: str, manifest_urls: list[str],
                          trusted_keys: dict[str, str], channel: str = "stable") -> str:
    urls = "\n".join(f'    "{u}",' for u in manifest_urls)
    keys = "\n".join(f'    "{k}": "{v}",' for k, v in trusted_keys.items())
    return f'''"""由 tools/init_project.py 生成：项目专属自动更新配置（可提交到仓库，不含私钥）。

在你的主程序里：
    from app_updater import AutoUpdater
    import autoupdate_config as cfg
    updater = AutoUpdater(
        app_name=cfg.APP_NAME,
        current_version=cfg.APP_VERSION,
        exe_name=cfg.EXE_NAME,
        manifest_urls=cfg.MANIFEST_URLS,
        trusted_keys=cfg.TRUSTED_KEYS,
        channel=cfg.STATE_CHANNEL,
        backup_keep_count=cfg.BACKUP_KEEP_COUNT,
        policy=getattr(cfg, "UPDATE_POLICY", "balanced"),
    )
"""
from __future__ import annotations

APP_NAME = "{app}"
EXE_NAME = "{exe}"
APP_VERSION = "{version}"
# 通道隔离：不同通道使用独立状态目录与抗回滚水位（beta 等前缀通道互不影响）
STATE_CHANNEL = "{channel}"
# 更新成功后保留最近几份整目录备份（1..50）；更旧的由 consume_update_result/cleanup 自动清理
BACKUP_KEEP_COUNT = 3
# 更新策略："balanced"（默认，易误伤项仅告警不阻断）| "strict"（v1.4.7 行为，全部阻断）
# 也可写成字典按规则覆盖，如 {{"elevated_install": "block", "rollback_guard": "block"}}
UPDATE_POLICY = "balanced"
MANIFEST_URLS = [
{urls}
]
TRUSTED_KEYS = {{
{keys}
}}
'''


def _render_guide(app: str, exe: str, version: str, github_repo: str | None,
                  gitee_repo: str | None, branch: str, manifest_name: str,
                  config_name: str = "autoupdate.json", client_name: str = "autoupdate_config.py") -> str:
    lines = [
        f"# {app} 自动更新接入说明",
        "",
        f"由 `tools/init_project.py` 生成；应用名 `{app}`，exe `{exe}`，初始版本 `{version}`。",
        "",
        "## 1. 客户端接入",
        "",
        f"将 `updater/app_updater.py` 与 `{client_name}`（导入名通常为 `{Path(client_name).stem}`）一起打进 exe，并在主程序启动时：",
        "",
        "```python",
        "from app_updater import AutoUpdater",
        f"import {Path(client_name).stem} as cfg",
        "",
        "updater = AutoUpdater(",
        "    app_name=cfg.APP_NAME,",
        "    current_version=cfg.APP_VERSION,",
        "    exe_name=cfg.EXE_NAME,",
        "    manifest_urls=cfg.MANIFEST_URLS,",
        "    trusted_keys=cfg.TRUSTED_KEYS,",
        "    channel=cfg.STATE_CHANNEL,",
        "    backup_keep_count=getattr(cfg, \"BACKUP_KEEP_COUNT\", 3),",
        "    policy=getattr(cfg, \"UPDATE_POLICY\", \"balanced\"),",
        "    log=print,",
        ")",
        "```",
        "",
        "先执行 `python tools/keygen.py --out keys/update_private.key` 生成密钥，",
        f"再把打印出的公钥填到 `{client_name}` 的 `TRUSTED_KEYS`（若初始化时已传 `--sign-key` 会自动填好）。",
        "私钥不要提交到仓库。",
        "",
        "## 2. 打包并发布",
        "",
        f"把 PyInstaller 产物放到 `paths.dist`（当前配置见 `{config_name}`），然后：",
        "",
        "```bash",
        "# 1) 同步版本号（修改配置与客户端常量，避免版本不一致循环自更新）",
        f"python tools/bump_version.py {version} --config {config_name}",
        "",
        "# 2) 先生成并本地校验（不联网，推荐先跑）",
        f"python tools/publish_release.py --config {config_name} --version {version} --dry-run",
        "",
        "# 3) 真实上传（需要 GITHUB_TOKEN / GITEE_TOKEN，见下）",
        f"python tools/publish_release.py --config {config_name} --version {version} --notes \"{version} 更新说明\"",
        "```",
        "",
        f"只生成单个源的清单也可继续使用 `tools/make_release.py --config {config_name} --version ...`。",
        "",
        "## 3. 更新源",
        "",
    ]
    if github_repo:
        lines += [
            f"- GitHub：`{github_repo}`（分支 `{branch}`）；Release 附件放 zip 与 `{manifest_name}`，",
            f"  客户端清单地址 `https://github.com/{github_repo}/releases/latest/download/{manifest_name}`。",
            "  上传前设置环境变量 `GITHUB_TOKEN`（repo 权限的 PAT）。",
        ]
    if gitee_repo:
        lines += [
            f"- Gitee：`{gitee_repo}`（分支 `{branch}`）；zip 放发行版附件，清单提交到 `update/{manifest_name}`，",
            f"  客户端清单地址 `https://gitee.com/{gitee_repo}/raw/{branch}/update/{manifest_name}`。",
            "  上传前设置环境变量 `GITEE_TOKEN`（Gitee 私人令牌，projects/releases 权限）。",
        ]
    lines += [
        "",
        f"也可以直接编辑 `{config_name}` 中的 `sources` 增加 OSS/COS/自建静态站点等源；",
        f"`type=\"static\"` 的源只生成 `zip + {manifest_name}`，上传步骤由你自行完成。",
        "",
    ]
    return "\n".join(lines)


def _paths_equal(a: bytes, b: Path) -> bool:
    try:
        return b.is_file() and b.read_bytes() == a
    except OSError:
        return False


def _render_scaffold(app: str, config_name: str, version: str = "0.1.0",
                     client_name: str = "autoupdate_config.py",
                     guide_name: str = "AUTOUPDATE.md") -> dict[str, str]:
    """--with-ci 生成的可运行工程骨架（CI / 发布 workflow / pyproject / SECURITY / README）。"""
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "-", app).lower() or "app"
    ci = """name: CI

on:
  push:
  pull_request:

concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true

jobs:
  test:
    runs-on: ${{ matrix.os }}
    timeout-minutes: 20
    strategy:
      fail-fast: false
      matrix:
        os: [ubuntu-latest, windows-latest]
        python-version: ["3.11", "3.12"]
    steps:
      - uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262  # v4.4.0
      - uses: actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065  # v5.6.0
        with:
          python-version: ${{ matrix.python-version }}
      - name: Install tools
        run: python -m pip install --upgrade pip ruff coverage
      - name: Ruff
        run: ruff check .
      - name: Tests with coverage
        run: python -c "import pathlib,subprocess,sys; d=pathlib.Path('tests'); (subprocess.run([sys.executable,'-m','coverage','run','--source=updater,tools','-m','unittest','discover','-s','tests'],check=True), subprocess.run([sys.executable,'-m','coverage','report','--omit=tools/self_test.py','--fail-under=80'],check=True)) if d.is_dir() else None"
      - name: Self test
        run: python -c "import pathlib,subprocess,sys; p=pathlib.Path('tools/self_test.py'); subprocess.run([sys.executable,str(p)],check=True) if p.is_file() else None"
"""
    pyproject = f"""[project]
name = "{safe_name}"
version = "{version}"
requires-python = ">=3.10"

[tool.ruff]
line-length = 120
target-version = "py310"

[tool.ruff.lint]
select = ["E4", "E7", "E9", "F", "I"]
per-file-ignores = {{ "tests/*.py" = ["E402"], "tools/*.py" = ["E402"] }}
"""
    security = f"""# 安全说明

`{app}` 使用 `win-auto-update` 生成的 Ed25519 签名在线更新链路。

- 客户端只信任 `{client_name}` 中 `TRUSTED_KEYS` 登记的公钥；
- 私钥不要提交到仓库，发布时通过 `paths.sign_key` 或 `AUTOUPDATE_SIGN_KEY` 提供；CI 中放 GitHub Secret `UPDATE_SIGN_KEY`，workflow 仅在测试/构建完成后的发布阶段前恢复私钥并在结束时删除；
- 发布 workflow 固定 action commit SHA 与 PyInstaller 版本；`make_release.py` 发现密钥/凭据文件会直接拒绝打包，`publish_release.py` 默认启用 `--fail-on-sensitive`；
- 密钥轮换：先在新版本内置新旧两把公钥 -> 切换签名私钥 -> 下个版本移除旧公钥；
- 发布配置见 `{config_name}`；客户端配置见 `{client_name}`；更新协议、抗回滚与回滚失败暂停说明见项目 `{guide_name}`。
"""
    readme = f"""# {app}

由 `win-auto-update` 模板初始化的自动更新接入工程。

- 配置：`{config_name}`、`{client_name}`
- 发布：`python tools/bump_version.py <version> --config {config_name}`，再运行 `tools/publish_release.py`
- 接入说明：`{guide_name}`
"""
    out = {
        ".github/workflows/ci.yml": ci,
        "pyproject.toml": pyproject,
        "SECURITY.md": security,
        "README.md": readme,
    }
    wf = _ROOT / "examples" / "workflows" / "publish-release.yml"
    if wf.is_file():
        text = wf.read_text("utf-8")
        # 模板默认使用稳定通道文件名；按实际 config/client/guide 精确替换，支持 --config-prefix 多通道
        text = text.replace("autoupdate_config.py", client_name)
        text = text.replace("autoupdate.json", config_name)
        text = text.replace("AUTOUPDATE.md", guide_name)
        out[".github/workflows/publish-release.yml"] = text
    return out


def _upgrade_target(target: Path, *, force: bool, overwrite_local: bool = False,
                    print_only: bool = False) -> int:
    meta_path = target / ".autoupdate-template.json"
    if not meta_path.is_file():
        raise SystemExit(f"找不到 {meta_path}，无法执行 --upgrade；请确认该工程由 init_project 初始化")
    try:
        meta = json.loads(meta_path.read_text("utf-8"))
    except Exception as exc:
        raise SystemExit(f"模板元数据损坏 {meta_path}: {exc}") from exc
    old_files = meta.get("files") if isinstance(meta.get("files"), dict) else {}
    options = meta.get("options") if isinstance(meta.get("options"), dict) else {}
    if "include_tests" in options:
        include_tests = bool(options.get("include_tests"))
    else:
        # 旧版 meta 没有 options：tests/ 存在且旧记录包含测试文件时推断为包含测试
        include_tests = (target / "tests").is_dir() and any(k.startswith("tests/") for k in old_files)
    include_ci = bool(options.get("include_ci", False))
    app = str(meta.get("app") or "")
    config_name = str(meta.get("config_name") or "autoupdate.json")
    app_version = "0.1.0"
    client_name = str(meta.get("client_name") or "")
    guide_name = str(meta.get("guide_name") or "")
    try:
        cfg = json.loads((target / config_name).read_text("utf-8"))
        app = app or str((cfg.get("app") or {}).get("name") or "")
        app_version = str((cfg.get("app") or {}).get("version") or app_version)
        cfg_paths = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
        client_name = client_name or str(cfg_paths.get("client_config") or "")
    except Exception:
        app = app or "App"
    if not client_name:
        if config_name.startswith("autoupdate-") and config_name.endswith(".json"):
            client_name = "autoupdate_config_" + config_name[len("autoupdate-"):-len(".json")].replace("-", "_") + ".py"
        else:
            client_name = "autoupdate_config.py"
    if not guide_name:
        if config_name.startswith("autoupdate-") and config_name.endswith(".json"):
            guide_name = "AUTOUPDATE_" + config_name[len("autoupdate-"):-len(".json")].replace("-", "_").upper() + ".md"
        else:
            guide_name = "AUTOUPDATE.md"
    scaffold = _render_scaffold(app, config_name, app_version, client_name, guide_name) if include_ci else {}

    def source_bytes(rel: str) -> bytes:
        if rel in scaffold:
            return scaffold[rel].encode("utf-8")
        return (_ROOT / rel).read_bytes()

    # 按初始化选项集合升级：老工程新增的模板测试/脚手架也能被补齐；--no-tests 工程不会补回 tests
    rels = [rel for rel in _COPY_FILES if (_ROOT / rel).is_file()]
    if include_tests:
        rels += [rel for rel in _COPY_EXTRA_FILES if (_ROOT / rel).is_file()]
    rels += list(scaffold)
    to_update, unchanged, conflicts = [], [], []
    for rel in rels:
        dst = target / rel
        src_bytes = source_bytes(rel)
        if dst.is_file():
            cur = dst.read_bytes()
            if cur == src_bytes:
                unchanged.append(rel)
                continue
            if old_files.get(rel) == _sha256_bytes(cur):
                to_update.append(rel)
            else:
                conflicts.append(rel)
        else:
            to_update.append(rel)
    overwritten: list[str] = []
    kept: list[str] = []
    if conflicts:
        if overwrite_local:
            overwritten = list(conflicts)
            to_update.extend(conflicts)
        elif force:
            # --force 在 --upgrade 下只表示“允许继续”，不覆盖本地修改
            kept = list(conflicts)
        elif print_only:
            # --print-only 只打印完整计划（将更新 / 将保留的冲突），exit 0 且不写任何文件
            kept = list(conflicts)
        else:
            listed = "\n".join(f"  - {r}（本地已修改）" for r in conflicts)
            raise SystemExit(
                "以下文件在本地有改动，拒绝升级：\n" + listed +
                "\n可加 --force 保留本地修改并继续升级其他未修改文件；"
                "加 --overwrite-local 则强制用模板覆盖本地修改。"
            )
    print(f"[upgrade] target: {target}")
    print(f"[upgrade] template {meta.get('template_version', '?')} -> {TEMPLATE_VERSION}")
    print(
        f"[upgrade] update={to_update} unchanged={unchanged} "
        f"conflicts_kept={kept} conflicts_overwritten={overwritten}"
    )
    if print_only:
        if to_update:
            print("[upgrade] 将更新: " + ", ".join(to_update))
        if kept:
            print("[upgrade] 将保留本地修改（冲突）: " + ", ".join(kept))
        if overwritten:
            print("[upgrade] 将覆盖本地修改: " + ", ".join(overwritten))
    if str(meta.get("template_version", "?")) != TEMPLATE_VERSION:
        print(f"[warn] 模板版本变化 {meta.get('template_version', '?')} -> {TEMPLATE_VERSION}，建议查看 CHANGELOG.md")
    all_template = set(_copy_plan(True)) | set(_render_scaffold("App", "autoupdate.json"))
    removed_kept = sorted(set(old_files) - all_template)
    if removed_kept:
        print(f"[upgrade] 模板已移除但工程仍保留（不自动删除）: {removed_kept}")
    if print_only:
        print("[upgrade] --print-only: 未写入文件")
        return 0
    for rel in to_update:
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(source_bytes(rel))
    # 基线始终记录模板源文件哈希（不是磁盘实际哈希）：
    # 被保留的本地修改不会变成“新模板基线”，下次升级仍会被判为冲突。
    new_files = {rel: _sha256_bytes(source_bytes(rel)) for rel in rels}
    meta = {
        "schema_version": 1,
        "template_version": TEMPLATE_VERSION,
        "app": app,
        "config_name": config_name,
        "client_name": client_name,
        "guide_name": guide_name,
        "options": {"include_tests": include_tests, "include_ci": include_ci},
        "files": new_files,
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", "utf-8")
    parts = [f"已升级到模板 {TEMPLATE_VERSION}"]
    if kept:
        parts.append(f"保留本地修改 {len(kept)} 个（{', '.join(kept)}）")
    if overwritten:
        parts.append(f"已按 --overwrite-local 覆盖 {len(overwritten)} 个")
    print("[ok] " + "；".join(parts))
    return 0

def main(argv: list | None = None) -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="初始化具体软件的自动更新配置（模板可复用）")
    ap.add_argument("--app", default=None, help="应用名（字母数字与 ._-，1-64 位；--upgrade 时可省略）")
    ap.add_argument("--exe", default=None, help="主 exe 文件名（默认 <app>.exe）")
    ap.add_argument("--version", default="1.0.0", help="初始应用版本（默认 1.0.0）")
    ap.add_argument("--platform", default="win64", help="平台标识（默认 win64）")
    ap.add_argument("--github-repo", default=None, help="GitHub 仓库 owner/repo")
    ap.add_argument("--gitee-repo", default=None, help="Gitee 仓库 owner/repo")
    ap.add_argument("--branch", default="main", help="更新源仓库默认分支（默认 main）")
    ap.add_argument("--manifest-name", default=None, help="manifest 文件名（默认 latest.json；带 --config-prefix 时默认 latest-<prefix>.json）")
    ap.add_argument("--dist", default=None, help="PyInstaller 产物路径（默认 dist/<app>）")
    ap.add_argument("--out", default=None, help="发布产物输出目录（默认 release；带 --config-prefix 时默认 release-<prefix>）")
    ap.add_argument("--sign-key", default=None, help="可选：已有 Ed25519 私钥文件，用于自动填充客户端公钥")
    ap.add_argument("--target", default=None, help="目标工程目录；省略则初始化当前克隆仓库")
    ap.add_argument("--force", action="store_true",
                    help="初始化时覆盖冲突文件；--upgrade 时允许存在本地修改并保留它们（只升级未修改的模板文件）")
    ap.add_argument("--overwrite-local", action="store_true",
                    help="--upgrade 时强制用模板覆盖本地修改的文件（危险，不可恢复）")
    ap.add_argument("--print-only", action="store_true", help="只打印计划，不写文件")
    ap.add_argument("--config-prefix", default=None,
                    help="可选通道前缀，如 beta：生成 autoupdate-beta.json / autoupdate_config_beta.py / AUTOUPDATE_BETA.md")
    ap.add_argument("--no-tests", action="store_true", help="不复制 tests/examples/self_test（已有工程可减少冲突）")
    ap.add_argument("--with-ci", action="store_true",
                    help="同时生成 .github/workflows/ci.yml、pyproject.toml、SECURITY.md、README.md 工程骨架")
    ap.add_argument("--upgrade", action="store_true", help="升级目标工程内未修改的模板文件（需存在 .autoupdate-template.json）")
    args = ap.parse_args(argv)

    target = Path(args.target).expanduser().resolve() if args.target else _ROOT.resolve()
    if target.exists() and not target.is_dir():
        raise SystemExit(f"--target 不是目录: {target}")
    if args.upgrade:
        if not args.target:
            print("[warn] --upgrade 未指定 --target，将升级当前仓库根目录")
        return _upgrade_target(target, force=args.force, overwrite_local=args.overwrite_local,
                               print_only=args.print_only)

    app = _validate(args.app, _APP_RE, "--app")
    try:
        exe = validate_exe_name(args.exe or f"{app}.exe", "--exe")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    version = str(args.version).strip().lstrip("vV")
    if not VERSION_RE.match(version):
        raise SystemExit(f"非法的 --version: {args.version!r}")
    platform = _validate(args.platform, _PLATFORM_RE, "--platform")
    branch = _validate_branch(args.branch, "--branch")
    github_repo = _validate(args.github_repo, _REPO_RE, "--github-repo") if args.github_repo else None
    gitee_repo = _validate(args.gitee_repo, _REPO_RE, "--gitee-repo") if args.gitee_repo else None
    if not github_repo and not gitee_repo:
        raise SystemExit("至少提供 --github-repo 或 --gitee-repo；其它静态源可稍后在 autoupdate.json 中补充")

    prefix = None
    if args.config_prefix:
        prefix = _validate(args.config_prefix, _PREFIX_RE, "--config-prefix")
        safe_prefix = prefix.replace("-", "_")
        config_name = f"autoupdate-{prefix}.json"
        client_name = f"autoupdate_config_{safe_prefix}.py"
        guide_name = f"AUTOUPDATE_{prefix.upper().replace('-', '_')}.md"
    else:
        config_name = "autoupdate.json"
        client_name = "autoupdate_config.py"
        guide_name = "AUTOUPDATE.md"

    # 通道隔离：带 --config-prefix 时默认使用独立 manifest 文件名与独立 out 目录，避免覆盖已初始化的主配置/产物
    raw_manifest = args.manifest_name if args.manifest_name is not None else (f"latest-{prefix}.json" if prefix else "latest.json")
    try:
        manifest_name = validate_manifest_name(raw_manifest, "--manifest-name")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    out_dir = args.out if args.out is not None else (f"release-{prefix}" if prefix else "release")
    channel = prefix or "stable"

    key_path = Path(args.sign_key).expanduser().resolve() if args.sign_key else None
    trusted_keys, sign_key_text = _read_trusted_key(key_path)
    if key_path is not None:
        try:
            sign_key_text = key_path.relative_to(target).as_posix()
        except ValueError:
            sign_key_text = "keys/update_private.key"
            print(
                "[warn] --sign-key 位于目标目录外，配置中改为约定相对路径 keys/update_private.key；"
                "请把私钥放到该路径，或发布时设置环境变量 AUTOUPDATE_SIGN_KEY"
            )
    if not key_path:
        sign_key_text = "keys/update_private.key"

    dist = args.dist or f"dist/{app}"
    config = _build_config(app, exe, version, platform, github_repo, gitee_repo,
                           branch, manifest_name, dist, out_dir, sign_key_text, client_name)
    manifest_urls = [s["manifest_url"] for s in config["sources"]]
    generated = {
        config_name: (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        client_name: _render_client_config(app, exe, version, manifest_urls, trusted_keys, channel=channel).encode("utf-8"),
        guide_name: _render_guide(app, exe, version, github_repo, gitee_repo, branch, manifest_name,
                                 config_name, client_name).encode("utf-8"),
    }
    if args.with_ci:
        for rel, text in _render_scaffold(app, config_name, version, client_name, guide_name).items():
            generated[rel] = text.encode("utf-8")

    copies: list[tuple[Path, Path]] = []
    if args.target:
        for rel in _copy_plan(not args.no_tests):
            src = _ROOT / rel
            if not src.is_file():
                raise SystemExit(f"模板文件缺失: {src}")
            dst = target / rel
            copies.append((src, dst))

    conflicts = []
    for name, data in generated.items():
        dest = target / name
        if dest.exists() and not _paths_equal(data, dest):
            conflicts.append(dest)
    for src, dst in copies:
        if dst.exists() and not _paths_equal(src.read_bytes(), dst):
            conflicts.append(dst)
    if conflicts and not args.force and not args.print_only:
        listed = "\n".join(f"  - {p}" for p in conflicts)
        raise SystemExit(f"以下文件已存在且内容不同（确认覆盖请加 --force）:\n{listed}")

    gitignore_path = target / ".gitignore"
    existing_gi = gitignore_path.read_text("utf-8") if gitignore_path.is_file() else ""
    out_gi = str(out_dir).replace("\\", "/").strip()
    if out_gi and not out_gi.startswith("/") and not out_gi.endswith("/") and not out_gi.startswith("~"):
        out_gi = out_gi.rstrip("/") + "/"
    extra_gi = ["dist/", "*.spec"]
    if out_gi and ":" not in out_gi:
        extra_gi.append(out_gi)
    new_gi, gi_changed = _merge_gitignore(existing_gi, extra_gi)
    meta_path = target / ".autoupdate-template.json"
    meta_files = {rel: _sha256_bytes((_ROOT / rel).read_bytes()) for rel in _copy_plan(not args.no_tests)}
    if args.with_ci:
        scaffold_rels = set(_render_scaffold(app, config_name, version, client_name, guide_name))
        meta_files.update({rel: _sha256_bytes(data) for rel, data in generated.items()
                           if rel in scaffold_rels})
    meta = {
        "schema_version": 1,
        "template_version": TEMPLATE_VERSION,
        "app": app,
        "config_name": config_name,
        "client_name": client_name,
        "guide_name": guide_name,
        "options": {"include_tests": not args.no_tests, "include_ci": bool(args.with_ci)},
        "files": meta_files,
    }
    meta_bytes = (json.dumps(meta, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    print(f"[init] target: {target}")
    for name, data in generated.items():
        print(f"[init] write {target / name} ({len(data)} bytes)")
    if copies:
        for src, dst in copies:
            print(f"[init] copy  {src.relative_to(_ROOT)} -> {dst}")
    if gi_changed:
        print(f"[init] update {gitignore_path}（追加 {_GITIGNORE_MARKER} 忽略项）")
    print(f"[init] write {meta_path}")
    print(f"[init] app={app} exe={exe} version={version} platform={platform} branch={branch}")
    print(f"[init] sources={[s['name'] for s in config['sources']]} manifest={manifest_name}")
    if "<key_id>" in str(trusted_keys):
        print("[init] 尚未绑定公钥：请先生成密钥，把公钥填到 autoupdate_config.py 的 TRUSTED_KEYS（或重跑并传 --sign-key）。")
    else:
        print(f"[init] trusted key_id={next(iter(trusted_keys))}")

    if args.print_only:
        print("[init] --print-only: 未写入文件")
        return 0

    target.mkdir(parents=True, exist_ok=True)
    for src, dst in copies:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or not _paths_equal(src.read_bytes(), dst):
            shutil.copy2(src, dst)
    for name, data in generated.items():
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and _paths_equal(data, dest):
            continue
        dest.write_bytes(data)
    if gi_changed:
        gitignore_path.write_text(new_gi, "utf-8")
    meta_path.write_bytes(meta_bytes)

    print(f"[ok] 已初始化 {app}；下一步：")
    print("  1) 接入 autoupdate_config.py 与 updater/app_updater.py 到主程序")
    if "<key_id>" in str(trusted_keys):
        print("  2) 执行 python tools/keygen.py --out keys/update_private.key 并填写 TRUSTED_KEYS")
    else:
        print(f"  2) 私钥已绑定，勿提交；发布时使用 {sign_key_text}")
    print(f"  3) 打包后执行 python tools/publish_release.py --config {config_name} --version {version} --dry-run")
    print(f"  4) 配置 GITHUB_TOKEN / GITEE_TOKEN 后去掉 --dry-run 正式发布（继续使用 --config {config_name}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())