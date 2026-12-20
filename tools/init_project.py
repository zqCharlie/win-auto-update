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
import json
import re
import shutil
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "updater") not in sys.path:
    sys.path.insert(0, str(_ROOT / "updater"))

from app_updater import VERSION_RE, ed25519_publickey, public_key_id  # noqa: E402

_APP_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_EXE_RE = re.compile(r'^[^\\/:*?"<>|\x00-\x1f]+\.exe$', re.IGNORECASE)
_PLATFORM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_MANIFEST_NAME_RE = re.compile(r"^[^\\/:*?\"<>|]+\.json$")

_COPY_FILES = [
    "updater/app_updater.py",
    "tools/init_project.py",
    "tools/keygen.py",
    "tools/make_release.py",
    "tools/publish_release.py",
]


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
                  sign_key_text: str) -> dict:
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
        },
        "release": {
            "notes": "",
        },
        "sources": sources,
    }


def _render_client_config(app: str, exe: str, version: str, manifest_urls: list[str],
                          trusted_keys: dict[str, str]) -> str:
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
    )
"""
from __future__ import annotations

APP_NAME = "{app}"
EXE_NAME = "{exe}"
APP_VERSION = "{version}"
MANIFEST_URLS = [
{urls}
]
TRUSTED_KEYS = {{
{keys}
}}
'''


def _render_guide(app: str, exe: str, version: str, github_repo: str | None,
                  gitee_repo: str | None, branch: str, manifest_name: str) -> str:
    lines = [
        f"# {app} 自动更新接入说明",
        "",
        f"由 `tools/init_project.py` 生成；应用名 `{app}`，exe `{exe}`，初始版本 `{version}`。",
        "",
        "## 1. 客户端接入",
        "",
        "将 `updater/app_updater.py` 与 `autoupdate_config.py` 一起打进 exe，并在主程序启动时：",
        "",
        "```python",
        "from app_updater import AutoUpdater",
        "import autoupdate_config as cfg",
        "",
        "updater = AutoUpdater(",
        "    app_name=cfg.APP_NAME,",
        "    current_version=cfg.APP_VERSION,",
        "    exe_name=cfg.EXE_NAME,",
        "    manifest_urls=cfg.MANIFEST_URLS,",
        "    trusted_keys=cfg.TRUSTED_KEYS,",
        "    log=print,",
        ")",
        "```",
        "",
        "先执行 `python tools/keygen.py --out keys/update_private.key` 生成密钥，",
        "再把打印出的公钥填到 `autoupdate_config.py` 的 `TRUSTED_KEYS`（若初始化时已传 `--sign-key` 会自动填好）。",
        "私钥不要提交到仓库。",
        "",
        "## 2. 打包并发布",
        "",
        "把 PyInstaller 产物放到 `paths.dist`（当前配置见 `autoupdate.json`），然后：",
        "",
        "```bash",
        "# 先生成并本地校验（不联网，推荐先跑）",
        f"python tools/publish_release.py --version {version} --dry-run",
        "",
        "# 真实上传（需要 GITHUB_TOKEN / GITEE_TOKEN，见下）",
        f"python tools/publish_release.py --version {version} --notes \"{version} 更新说明\"",
        "```",
        "",
        "只生成单个源的清单也可继续使用 `tools/make_release.py --config autoupdate.json --version ...`。",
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
        "也可以直接编辑 `autoupdate.json` 中的 `sources` 增加 OSS/COS/自建静态站点等源；",
        "`type=\"static\"` 的源只生成 `zip + latest.json`，上传步骤由你自行完成。",
        "",
    ]
    return "\n".join(lines)


def _paths_equal(a: bytes, b: Path) -> bool:
    try:
        return b.is_file() and b.read_bytes() == a
    except OSError:
        return False


def main(argv: list | None = None) -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="初始化具体软件的自动更新配置（模板可复用）")
    ap.add_argument("--app", required=True, help="应用名（字母数字与 ._-，1-64 位）")
    ap.add_argument("--exe", default=None, help="主 exe 文件名（默认 <app>.exe）")
    ap.add_argument("--version", default="1.0.0", help="初始应用版本（默认 1.0.0）")
    ap.add_argument("--platform", default="win64", help="平台标识（默认 win64）")
    ap.add_argument("--github-repo", default=None, help="GitHub 仓库 owner/repo")
    ap.add_argument("--gitee-repo", default=None, help="Gitee 仓库 owner/repo")
    ap.add_argument("--branch", default="main", help="更新源仓库默认分支（默认 main）")
    ap.add_argument("--manifest-name", default="latest.json", help="manifest 文件名（默认 latest.json）")
    ap.add_argument("--dist", default=None, help="PyInstaller 产物路径（默认 dist/<app>）")
    ap.add_argument("--out", default="release", help="发布产物输出目录（默认 release）")
    ap.add_argument("--sign-key", default=None, help="可选：已有 Ed25519 私钥文件，用于自动填充客户端公钥")
    ap.add_argument("--target", default=None, help="目标工程目录；省略则初始化当前克隆仓库")
    ap.add_argument("--force", action="store_true", help="允许覆盖已存在的配置/工具文件")
    ap.add_argument("--print-only", action="store_true", help="只打印计划，不写文件")
    args = ap.parse_args(argv)

    app = _validate(args.app, _APP_RE, "--app")
    exe = _validate(args.exe or f"{app}.exe", _EXE_RE, "--exe")
    version = str(args.version).strip().lstrip("vV")
    if not VERSION_RE.match(version):
        raise SystemExit(f"非法的 --version: {args.version!r}")
    platform = _validate(args.platform, _PLATFORM_RE, "--platform")
    manifest_name = _validate(args.manifest_name, _MANIFEST_NAME_RE, "--manifest-name")
    branch = _validate(args.branch, _BRANCH_RE, "--branch")
    github_repo = _validate(args.github_repo, _REPO_RE, "--github-repo") if args.github_repo else None
    gitee_repo = _validate(args.gitee_repo, _REPO_RE, "--gitee-repo") if args.gitee_repo else None
    if not github_repo and not gitee_repo:
        raise SystemExit("至少提供 --github-repo 或 --gitee-repo；其它静态源可稍后在 autoupdate.json 中补充")

    target = Path(args.target).expanduser().resolve() if args.target else _ROOT.resolve()
    if target.exists() and not target.is_dir():
        raise SystemExit(f"--target 不是目录: {target}")

    key_path = Path(args.sign_key).expanduser().resolve() if args.sign_key else None
    trusted_keys, sign_key_text = _read_trusted_key(key_path)
    if key_path is not None:
        try:
            sign_key_text = key_path.relative_to(target).as_posix()
        except ValueError:
            sign_key_text = str(key_path)
    if not key_path:
        sign_key_text = "keys/update_private.key"

    dist = args.dist or f"dist/{app}"
    config = _build_config(app, exe, version, platform, github_repo, gitee_repo,
                           branch, manifest_name, dist, args.out, sign_key_text)
    manifest_urls = [s["manifest_url"] for s in config["sources"]]
    generated = {
        "autoupdate.json": (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        "autoupdate_config.py": _render_client_config(app, exe, version, manifest_urls, trusted_keys).encode("utf-8"),
        "AUTOUPDATE.md": _render_guide(app, exe, version, github_repo, gitee_repo, branch, manifest_name).encode("utf-8"),
    }

    copies: list[tuple[Path, Path]] = []
    if args.target:
        for rel in _COPY_FILES:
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

    print(f"[init] target: {target}")
    for name, data in generated.items():
        print(f"[init] write {target / name} ({len(data)} bytes)")
    if copies:
        for src, dst in copies:
            print(f"[init] copy  {src.relative_to(_ROOT)} -> {dst}")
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

    print(f"[ok] 已初始化 {app}；下一步：")
    print("  1) 接入 autoupdate_config.py 与 updater/app_updater.py 到主程序")
    if "<key_id>" in str(trusted_keys):
        print("  2) 执行 python tools/keygen.py --out keys/update_private.key 并填写 TRUSTED_KEYS")
    else:
        print(f"  2) 私钥已绑定，勿提交；发布时使用 {sign_key_text}")
    print(f"  3) 打包后执行 python tools/publish_release.py --version {version} --dry-run")
    print("  4) 配置 GITHUB_TOKEN / GITEE_TOKEN 后去掉 --dry-run 正式发布")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())