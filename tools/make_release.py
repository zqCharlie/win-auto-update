#!/usr/bin/env python3
"""把 PyInstaller 的产物打成更新 zip，并生成 latest.json（配合 updater/app_updater.py 使用）。

用法（在 Windows / CI 上执行）：
  # onefile：--src 是单个 exe
  python tools/make_release.py --app YourApp --version 1.4.1 --src dist/YourApp.exe --notes "修复若干问题" \
      --sign-key keys/update_private.key

  # onedir：--src 是产物目录（目录里要有 exe）
  python tools/make_release.py --app YourApp --version 1.4.1 --src dist/YourApp --exe YourApp.exe \
      --notes "修复若干问题" --sign-key keys/update_private.key

  # 推荐：配置化复用（app / exe / platform / dist / out / sign_key 从 autoupdate.json 读取）
  python tools/make_release.py --config autoupdate.json --version 1.4.1

  # Gitee 版 manifest：绝对 url，提交到 Gitee 仓库的 update/latest.json
  python tools/make_release.py --config autoupdate.json --version 1.4.1 \
      --out release/gitee --url-base https://gitee.com/<owner>/<repo>/releases/download/v1.4.1

安全说明：
  - --sign-key 指向 Ed25519 私钥种子（64 位十六进制，可由 tools/keygen.py 生成）；
    签名覆盖除 signature/key_id/source 外的全部 manifest 字段。
  - 不传 --sign-key 会生成未签名 manifest（仅限本地测试，客户端默认拒绝）。
  - 严格校验版本号 / app / exe；输出目录安全顺序落盘（新 zip -> 原子替换 manifest -> 清理旧 zip）、
    版本回退保护；成品 zip 回读校验；与客户端一致的 manifest/解压上限校验。
"""
from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
import urllib.parse
import zipfile
from datetime import datetime, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "updater") not in sys.path:
    sys.path.insert(0, str(_ROOT / "updater"))
from app_updater import (
    _DEFAULT_MAX_EXTRACT_BYTES,
    _DEFAULT_MAX_EXTRACT_ENTRIES,
    _MAX_MANIFEST_BYTES,
    APP_NAME_RE,
    PLATFORM_RE,
    VERSION_RE,
    _validate_zip_member_name,
    canonical_manifest_bytes,
    ed25519_publickey,
    ed25519_sign,
    parse_version,
    public_key_id,
    validate_exe_name,
    validate_manifest_name,
)
from app_updater import is_stable_channel_manifest as _is_stable_channel_manifest

GITEE_MAX_FILE_BYTES = 100 * 1024 * 1024  # Gitee 社区版单附件 100MB
MAX_MANIFEST_BYTES = _MAX_MANIFEST_BYTES
MAX_EXTRACT_BYTES = _DEFAULT_MAX_EXTRACT_BYTES
MAX_EXTRACT_ENTRIES = _DEFAULT_MAX_EXTRACT_ENTRIES
_APP_RE = APP_NAME_RE
_PLATFORM_RE = PLATFORM_RE
_EXCLUDE_DIRS = {"__pycache__", ".git", ".idea", ".vscode"}
_EXCLUDE_NAMES = {".DS_Store", "Thumbs.db", "desktop.ini"}
_EXCLUDE_SUFFIXES = {".pdb", ".log", ".tmp", ".pyc", ".pyo"}
_WARN_SUFFIXES = {".json", ".ini", ".yaml", ".yml", ".db", ".sqlite", ".sqlite3", ".cfg", ".conf", ".toml"}
# 密钥/凭据类文件绝不进入公开更新包（无论是否启用 --fail-on-sensitive）
_SECRET_SUFFIXES = {
    ".key", ".pem", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".ppk",
}
_SECRET_NAMES = {
    ".env", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_rsa.pub", "id_dsa.pub",
    "id_ecdsa.pub", "id_ed25519.pub", ".npmrc", ".pypirc", ".netrc", ".git-credentials",
    "credentials", "credentials.json", "secrets", "secrets.json", "token", "token.txt",
}
_SECRET_DIRS = {"keys", ".ssh", ".aws", ".gnupg", ".kube"}
_SECRET_NAME_TOKENS = ("private_key", "private-key", "secret_key", "signing_key", "signing-key")


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_version(value: str, label: str = "--version") -> str:
    text = str(value or "").strip().lstrip("vV")
    if not text or not VERSION_RE.match(text):
        raise SystemExit(f"非法的 {label}: {value!r}（需要形如 1.2.0 或 1.2.0-beta.1）")
    return text


def load_project_config(path: str | Path) -> tuple[dict, Path]:
    """读取 autoupdate.json；返回 (配置, 配置所在目录)。"""
    p = Path(path)
    if not p.is_file():
        raise SystemExit(f"找不到配置文件: {p}")
    try:
        data = json.loads(p.read_text("utf-8"))
    except Exception as exc:
        raise SystemExit(f"配置文件不是合法 JSON: {p} ({exc})") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"配置文件顶层必须是 JSON 对象: {p}")
    return data, p.resolve().parent


def _config_path(base: Path | None, value):
    if not value:
        return None
    p = Path(str(value)).expanduser()
    return p if p.is_absolute() or base is None else (base / p).resolve()


def _validate_name(value: str, regex: re.Pattern, label: str) -> str:
    text = str(value or "").strip()
    if not regex.match(text):
        raise SystemExit(f"非法的 {label}: {value!r}")
    return text


def _should_exclude(rel: Path, patterns: list) -> bool:
    parts = rel.parts
    if any(p in _EXCLUDE_DIRS for p in parts):
        return True
    if rel.name in _EXCLUDE_NAMES:
        return True
    if rel.suffix.lower() in _EXCLUDE_SUFFIXES:
        return True
    posix = rel.as_posix()
    for pat in patterns:
        if fnmatch.fnmatch(posix, pat) or fnmatch.fnmatch(rel.name, pat):
            return True
    return False


def _secret_kind(rel: Path) -> str | None:
    """识别不应进入公开更新包的密钥/凭据文件；返回命中示例名，未命中返回 None。"""
    name = rel.name.lower()
    parts = [p.lower() for p in rel.parts[:-1]]
    if any(part in _SECRET_DIRS for part in parts):
        return rel.as_posix()
    if ".key.bak." in name or ".pem.bak." in name:
        return rel.as_posix()
    if name in _SECRET_NAMES or name.startswith(".env"):
        return name
    if rel.suffix.lower() in _SECRET_SUFFIXES or rel.suffix.lower() == ".env":
        return name
    if any(tok in name for tok in _SECRET_NAME_TOKENS):
        return name
    return None


def _warn_sensitive_file(rel: Path, warned: set, fail_on_sensitive: bool = False) -> None:
    secret = _secret_kind(rel)
    if secret is not None:
        msg = f"更新包内包含疑似私钥/密钥/凭据文件: {rel.as_posix()}，拒绝打包"
        raise SystemExit(f"[error] {msg}（密钥类文件不允许进入更新包）")
    suffix = rel.suffix.lower()
    if suffix in _WARN_SUFFIXES and suffix not in warned:
        warned.add(suffix)
        msg = f"更新包内包含疑似配置/数据文件: {rel.as_posix()}，请确认用户数据未放在安装目录"
        if fail_on_sensitive:
            raise SystemExit(f"[error] {msg}（--fail-on-sensitive 已启用）")
        print(f"[warn] {msg}")


def make_zip(src: Path, dst: Path, patterns: list | None = None, *, fail_on_sensitive: bool = False) -> list:
    """zip 内保持 exe 在根层级；返回写入的相对路径列表。"""
    patterns = patterns or []
    dst.parent.mkdir(parents=True, exist_ok=True)
    names = []
    warned = set()
    if src.is_file() and src.is_symlink():
        raise SystemExit(f"--src 是符号链接，拒绝打包: {src}")
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        if src.is_file():
            rel = Path(src.name)
            if _should_exclude(rel, patterns):
                raise SystemExit(f"--exclude 排除了唯一输入文件: {src.name}")
            _warn_sensitive_file(rel, warned, fail_on_sensitive)
            zf.write(src, src.name)
            names.append(src.name)
        else:
            all_paths = sorted(src.rglob("*"))
            for p in all_paths:
                if p.is_symlink():
                    raise SystemExit(f"源目录包含符号链接，拒绝打包: {p}")
            src_root = src.resolve()
            for p in all_paths:
                if not p.is_file():
                    continue
                rel = p.relative_to(src)
                if _should_exclude(rel, patterns):
                    continue
                resolved = p.resolve()
                if src_root != resolved and src_root not in resolved.parents:
                    raise SystemExit(f"源文件越出了 --src 目录，拒绝打包: {p}")
                _warn_sensitive_file(rel, warned, fail_on_sensitive)
                zf.write(p, rel.as_posix())
                names.append(rel.as_posix())
    return names


def guess_exe(src: Path) -> str:
    if src.is_file():
        return src.name
    exes = sorted(p.name for p in src.iterdir() if p.is_file() and p.suffix.lower() == ".exe")
    if len(exes) == 1:
        return exes[0]
    raise SystemExit(f"无法自动确定 exe：目录 {src} 下找到 {exes or '0 个 exe'}，请用 --exe 指定")


def verify_zip(zip_path: Path, exe_name: str, expected_names: list) -> None:
    """成品回读校验：根层级有 exe、无非法路径/符号链接、条目与写入清单一致。"""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_EXTRACT_ENTRIES:
                raise SystemExit(f"成品 zip 校验失败：条目数超过客户端上限（{MAX_EXTRACT_ENTRIES}）")
            names = []
            seen = set()
            total = 0
            for info in infos:
                try:
                    name = _validate_zip_member_name(info.filename)
                except Exception as exc:
                    raise SystemExit(f"成品 zip 校验失败：{exc}") from exc
                key = unicodedata.normalize("NFC", name).casefold()
                if key in seen:
                    raise SystemExit("成品 zip 校验失败：存在重复或规范化后冲突的条目")
                seen.add(key)
                names.append(name)
                if info.flag_bits & 0x1:
                    raise SystemExit(f"成品 zip 校验失败：加密条目 {info.filename}")
                mode = (info.external_attr >> 16) & 0xFFFF
                if mode and stat.S_ISLNK(mode):
                    raise SystemExit(f"成品 zip 校验失败：符号链接 {info.filename}")
                total += info.file_size
            if total > MAX_EXTRACT_BYTES:
                raise SystemExit(f"成品 zip 校验失败：解压后总大小超过客户端上限（{MAX_EXTRACT_BYTES} 字节）")
            if exe_name not in names:
                raise SystemExit(f"成品 zip 校验失败：根层级缺少 {exe_name}")
            if sorted(names) != sorted(expected_names):
                raise SystemExit("成品 zip 校验失败：条目清单与写入内容不一致")
            bad = zf.testzip()
            if bad is not None:
                raise SystemExit(f"成品 zip 校验失败：损坏条目 {bad}")
    except zipfile.BadZipFile as exc:
        raise SystemExit(f"成品 zip 校验失败：{exc}") from exc


def _load_private_key(path: Path) -> bytes:
    try:
        text = path.read_text("utf-8").strip()
    except OSError as exc:
        raise SystemExit(f"无法读取签名私钥 {path}: {exc}") from exc
    try:
        seed = bytes.fromhex(text)
    except ValueError as exc:
        raise SystemExit("签名私钥格式错误：应为 64 位十六进制 Ed25519 种子（可用 tools/keygen.py 生成）") from exc
    if len(seed) != 32:
        raise SystemExit("签名私钥长度错误：Ed25519 种子必须是 32 字节（64 位十六进制）")
    return seed


def build_manifest(args, zip_path: Path, exe_name: str) -> dict:
    zip_name = zip_path.name
    url_base = args.url_base
    if url_base:
        sp = urllib.parse.urlsplit(url_base)
        if sp.scheme.lower() not in ("http", "https") or not sp.netloc or sp.query or sp.fragment:
            raise SystemExit("非法的 --url-base：必须是 http(s)://host/path，且不能带 query/fragment")
        if sp.scheme.lower() == "http":
            print(f"[warn] --url-base 使用明文 http://（{url_base}）；客户端默认拒绝明文 HTTP 下载，请改用 https://")
        quoted = urllib.parse.quote(zip_name, safe="")
        base_clean = url_base.rstrip("/")
        last_seg = urllib.parse.unquote(urllib.parse.urlsplit(base_clean).path.rsplit("/", 1)[-1])
        if last_seg == zip_name:
            # 模板里已用 {name} 或显式写出 zip 文件名（如 .../downloads/{version}/{name}），本身就是完整地址
            zip_url = base_clean
        else:
            zip_url = f"{base_clean}/{quoted}"
    else:
        zip_url = zip_name

    manifest = {
        "version": args._version,
        "url": zip_url,
        "sha256": sha256_of(zip_path),
        "size": zip_path.stat().st_size,
        "exe": exe_name,
        "notes": args.notes,
        "mandatory": bool(args.mandatory),
        "published_at": args._published_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }
    if args.expires:
        manifest["expires"] = args.expires
    if args.min_version:
        manifest["min_version"] = args._min_version

    if args.sign_key:
        seed = _load_private_key(Path(args.sign_key))
        pub = ed25519_publickey(seed)
        # key_id 必须是公钥指纹，与客户端 trusted_keys 构造期校验一致（不支持任意别名）
        kid = public_key_id(pub)
        sig = ed25519_sign(seed, canonical_manifest_bytes(manifest))
        manifest["signature"] = sig.hex()
        manifest["key_id"] = kid
    return manifest


def _existing_version(manifest_path: Path) -> str | None:
    try:
        data = json.loads(manifest_path.read_text("utf-8"))
        v = data.get("version")
        return str(v) if v else None
    except Exception:
        return None


def _ensure_utf8_stdio() -> None:
    """避免 Windows 非 UTF-8 控制台/CI 打印中文时 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def is_stable_channel_manifest(manifest_name: str) -> bool:
    """发布端复用的通道判定：仅 latest.json 视为稳定通道清单。"""
    return _is_stable_channel_manifest(manifest_name)


_URL_TEMPLATE_FIELDS = {"version", "tag", "name"}


def validate_url_template(template: str, version: str, tag: str, name: str, label: str = "zip_url_base") -> str:
    """校验并渲染下载地址模板：仅允许 {version}/{tag}/{name} 占位符，http(s)、带 netloc、无 query/fragment。"""
    import string
    text = str(template or "").strip()
    if not text:
        raise SystemExit(f"{label} 不能为空")
    try:
        parsed_fields = list(string.Formatter().parse(text))
    except ValueError as exc:
        raise SystemExit(f"{label} 模板非法: {template!r}（{exc}）") from exc
    for _literal, field_name, format_spec, conversion in parsed_fields:
        if field_name is None:
            continue
        if field_name not in _URL_TEMPLATE_FIELDS:
            raise SystemExit(
                f"{label} 模板非法: {template!r}（不支持的占位符 {{{field_name}}}，仅允许 {{version}}/{{tag}}/{{name}}）"
            )
        if format_spec or conversion:
            raise SystemExit(f"{label} 模板非法: {template!r}（占位符不允许格式说明/转换）")
    try:
        rendered = text.format(version=version, tag=tag, name=name)
    except (KeyError, IndexError, ValueError) as exc:
        raise SystemExit(f"{label} 模板非法: {template!r}（可用 {{version}}/{{tag}}/{{name}} 占位）") from exc
    split = urllib.parse.urlsplit(rendered)
    if split.scheme not in ("http", "https") or not split.netloc:
        raise SystemExit(f"{label} 必须是带主机名的 http(s) 地址: {rendered!r}")
    if split.query or split.fragment:
        raise SystemExit(f"{label} 不能包含 query 或 fragment: {rendered!r}")
    return rendered


def normalize_utc_timestamp_arg(label: str, value: str) -> str:
    """把带时区的 ISO8601 时间规范化为 UTC Z 字符串；拒绝无时区/非法格式。"""
    try:
        dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise SystemExit(f"非法的 {label}: {value!r}（需要带时区的 ISO8601，如 2026-01-01T00:00:00Z）") from exc
    if dt.tzinfo is None:
        raise SystemExit(f"非法的 {label}: {value!r}（必须带 UTC 时区）")
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def validate_release_time_args(expires: str | None, published_at: str | None = None, *,
                               now: float | None = None) -> tuple[str | None, str | None]:
    """校验 manifest 的 --expires / --published-at，返回规范化后的 (expires, published_at)。"""
    norm_pub = normalize_utc_timestamp_arg("--published-at", published_at) if published_at else None
    norm_exp = normalize_utc_timestamp_arg("--expires", expires) if expires else None
    if norm_exp:
        expires_ts = datetime.fromisoformat(norm_exp.replace("Z", "+00:00")).timestamp()
        now_ts = time.time() if now is None else float(now)
        if expires_ts <= now_ts + 3600:
            raise SystemExit(f"--expires ({norm_exp}) 必须晚于当前时间至少 1 小时，否则客户端会直接拒绝该 manifest")
        pub_ts = (datetime.fromisoformat(norm_pub.replace("Z", "+00:00")).timestamp()
                  if norm_pub else now_ts)
        if expires_ts <= pub_ts:
            raise SystemExit(f"--expires ({norm_exp}) 必须晚于 --published-at")
    return norm_exp, norm_pub


def validate_min_version(min_version: str | None, version: str) -> str | None:
    """校验 --min-version 的 SemVer 格式且不得高于发布版本。"""
    if not min_version:
        return None
    normalized = _normalize_version(min_version, "--min-version")
    if parse_version(normalized) > parse_version(version):
        raise SystemExit(
            f"--min-version ({normalized}) 不能高于 --version ({version})，否则语义矛盾"
        )
    return normalized


def main(argv: list | None = None) -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="打包更新 zip 并生成（可签名）latest.json")
    ap.add_argument("--config", default=None, help="autoupdate.json 路径（默认自动探测当前目录）")
    ap.add_argument("--app", default=None, help="应用名（可来自配置）")
    ap.add_argument("--version", default=None, help="新版本号（可来自配置 app.version）")
    ap.add_argument("--src", default=None, type=Path, help="PyInstaller 产物：单个 exe 或 onedir 目录")
    ap.add_argument("--exe", default=None, help="安装目录内的 exe 文件名（可来自配置）")
    ap.add_argument("--out", default=None, type=Path, help="输出目录（可来自配置 paths.out，默认 release）")
    ap.add_argument("--platform", default=None, help="zip 文件名平台标识（可来自配置，默认 win64）")
    ap.add_argument("--notes", default=None, help="更新说明（展示给用户，可含换行）")
    ap.add_argument("--mandatory", action="store_true", help="标记为强制更新")
    ap.add_argument("--min-version", default=None, help="低于该版本的客户端一律强制更新，如 1.5.0")
    ap.add_argument("--published-at", default=None, help="manifest 发布时间（UTC ISO8601，默认当前 UTC 时间；测试可覆盖）")
    ap.add_argument("--expires", default=None, help="可选：manifest 过期时间（UTC ISO8601，过期后客户端拒绝）")
    ap.add_argument("--url-base", default=None, help="zip 下载目录前缀；给出后 manifest.url 为绝对地址")
    ap.add_argument("--manifest-name", default=None, help="manifest 文件名（可来自配置，默认 latest.json）")
    ap.add_argument("--sign-key", default=None, help="Ed25519 私钥种子文件（可来自配置）")
    ap.add_argument("--exclude", action="append", default=[], help="额外排除的 glob 模式（可多次指定）")
    ap.add_argument("--fail-on-sensitive", action="store_true",
                    help="更新包内出现疑似配置/数据文件时直接失败（默认仅告警）；密钥/凭据文件始终拒绝")
    ap.add_argument("--republish", action="store_true", help="允许覆盖同版本旧 manifest（仅等于现有版本；不含降级）")
    ap.add_argument("--allow-downgrade", action="store_true", help="显式允许生成低于现有 manifest 的版本（危险，会回退最新清单）")
    ap.add_argument("--force", action="store_true", help="已弃用：等同 --republish，仅允许同版本重发，不再允许降级")
    args = ap.parse_args(argv)

    config_path = args.config
    if config_path is None and Path("autoupdate.json").is_file():
        config_path = "autoupdate.json"
    cfg, cfg_base = load_project_config(config_path) if config_path else ({}, None)
    cfg_app = cfg.get("app") if isinstance(cfg.get("app"), dict) else {}
    cfg_paths = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
    cfg_release = cfg.get("release") if isinstance(cfg.get("release"), dict) else {}

    args.app = args.app or cfg_app.get("name")
    args.version = args.version or cfg_app.get("version")
    args.exe = args.exe or cfg_app.get("exe")
    args.platform = args.platform or cfg_app.get("platform") or "win64"
    args.manifest_name = args.manifest_name or cfg_paths.get("manifest_name") or "latest.json"
    args.notes = args.notes if args.notes is not None else (cfg_release.get("notes") or "")
    if args.src is None:
        args.src = _config_path(cfg_base, cfg_paths.get("dist"))
    elif cfg_base and not args.src.is_absolute():
        args.src = (cfg_base / args.src).resolve()
    if args.out is None:
        args.out = _config_path(cfg_base, cfg_paths.get("out")) or Path("release")
    elif not args.out.is_absolute() and cfg_base:
        args.out = (cfg_base / args.out).resolve()
    if args.sign_key is None:
        env_key = os.environ.get("AUTOUPDATE_SIGN_KEY")
        if env_key:
            args.sign_key = env_key
        else:
            key_cfg = _config_path(cfg_base, cfg_paths.get("sign_key"))
            args.sign_key = str(key_cfg) if key_cfg and key_cfg.exists() else None
            if key_cfg and not key_cfg.exists():
                print(f"[warn] 配置中的 sign_key 不存在: {key_cfg}；将生成未签名 manifest")
    for required, flag in ((args.app, "--app"), (args.version, "--version"), (args.src, "--src")):
        if not required:
            raise SystemExit(f"缺少 {flag}（可命令行传入，或写入 autoupdate.json）")

    args._version = _normalize_version(args.version)
    # 时间参数与 --min-version 使用共享校验函数（发布端预检复用同一实现，避免规则漂移）
    args.expires, args._published_at = validate_release_time_args(args.expires, args.published_at)
    args._min_version = validate_min_version(args.min_version, args._version)
    # --url-base 与 zip_url_base 模板使用同一校验器，非法占位符/非 http(s)/带 query 一律拒绝
    if args.url_base:
        args.url_base = validate_url_template(args.url_base, args._version, f"v{args._version}",
                                              f"{args.app}-{args._version}-{args.platform}.zip", "--url-base")
    app_name = _validate_name(args.app, _APP_RE, "--app")
    platform = _validate_name(args.platform, _PLATFORM_RE, "--platform")
    try:
        manifest_name = validate_manifest_name(args.manifest_name, "--manifest-name")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    src: Path = args.src
    if not src.exists():
        raise SystemExit(f"找不到 --src: {src}")
    if src.is_file():
        if src.suffix.lower() != ".exe":
            raise SystemExit(f"--src 是文件时必须是 .exe：{src.name}")
        exe_name = args.exe or src.name
        try:
            validate_exe_name(exe_name, "--exe")
            validate_exe_name(src.name, "--src")
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        if exe_name.lower() != src.name.lower():
            raise SystemExit(f"--src 是单文件 {src.name}，与 --exe {exe_name} 不一致")
        exe_name = src.name
    else:
        exe_name = args.exe or guess_exe(src)
        try:
            validate_exe_name(exe_name, "--exe")
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
        if not (src / exe_name).is_file():
            raise SystemExit(f"目录 {src} 下没有 {exe_name}，请检查 --exe")
    out: Path = args.out
    out.mkdir(parents=True, exist_ok=True)
    manifest_path = out / manifest_name
    old_ver = _existing_version(manifest_path)
    if args.force and not args.republish:
        print("[warn] --force 已弃用：现在仅等同 --republish（允许同版本重发），不再允许版本降级")
    if old_ver:
        try:
            old_tuple, new_tuple = parse_version(old_ver), parse_version(args._version)
        except Exception:
            old_tuple = new_tuple = None
        if old_tuple is not None and new_tuple is not None:
            if new_tuple < old_tuple:
                if not args.allow_downgrade:
                    raise SystemExit(
                        f"输出目录已有版本 {old_ver} > {args._version}，拒绝版本回退"
                        "（如确需回退请显式加 --allow-downgrade，并确认线上清单风险）"
                    )
                print(f"[warn] 显式允许版本回退: {old_ver} -> {args._version}；请确认不会把线上更新清单降级")
            elif new_tuple == old_tuple and not (args.republish or args.force):
                raise SystemExit(
                    f"输出目录已有同版本 {old_ver}，拒绝重复构建（同版本重发请加 --republish）"
                )

    zip_name = f"{app_name}-{args._version}-{platform}.zip"
    tmp_dir = Path(tempfile.mkdtemp(prefix=".release-tmp-", dir=str(out.parent if out.parent.exists() else ".")))
    try:
        tmp_zip = tmp_dir / zip_name
        names = make_zip(src, tmp_zip, list(args.exclude or []), fail_on_sensitive=args.fail_on_sensitive)
        verify_zip(tmp_zip, exe_name, names)

        manifest = build_manifest(args, tmp_zip, exe_name)
        sp = urllib.parse.urlsplit(args.url_base) if args.url_base else None
        gitee_host = (sp.hostname or "").lower() if sp else ""
        if (gitee_host == "gitee.com" or gitee_host.endswith(".gitee.com")) and manifest["size"] > GITEE_MAX_FILE_BYTES:
            raise SystemExit(
                f"更新包 {manifest['size'] / 1024 / 1024:.1f} MB 超过 Gitee 社区版单附件 100MB 限制；"
                "请改用 OSS/GitHub 或从 Gitee 源移除"
            )

        manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise SystemExit(
                f"manifest 大小 {len(manifest_bytes)} 字节超过客户端上限 {MAX_MANIFEST_BYTES} 字节；请精简 --notes"
            )

        # 安全顺序落盘：新增/替换当前 zip（不先删旧 zip）-> 同目录原子替换 manifest -> 清理旧 zip
        fd, tmp_manifest_name = tempfile.mkstemp(prefix=f".{manifest_name}.", suffix=".tmp", dir=str(out))
        os.close(fd)
        tmp_manifest = Path(tmp_manifest_name)
        try:
            tmp_manifest.write_bytes(manifest_bytes)
            os.replace(tmp_zip, out / zip_name)
            os.replace(tmp_manifest, manifest_path)
        finally:
            try:
                tmp_manifest.unlink()
            except OSError:
                pass
        for old in out.glob(f"{app_name}-*-{platform}.zip"):
            if old.name == zip_name:
                continue
            try:
                old.unlink()
            except OSError:
                pass
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    print(f"[ok] {out / zip_name}  ({manifest['size'] / 1024 / 1024:.2f} MB)")
    print(f"[ok] {manifest_path}")
    print("sha256:", manifest["sha256"])
    print("manifest url:", manifest["url"])
    if args.sign_key:
        print(f"signed: key_id={manifest['key_id']}")
    else:
        print("[warn] 未签名 manifest（仅限内部测试）；客户端默认会拒绝未签名更新，正式发布请加 --sign-key")
    print("下一步：把 zip 和 manifest 上传（GitHub/Gitee Release 附件放一起；Gitee 也可把 manifest 提交进仓库，用 raw 地址）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())