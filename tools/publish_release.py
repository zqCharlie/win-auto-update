#!/usr/bin/env python3
"""按 autoupdate.json 一次性构建并发布多源更新（GitHub Release / Gitee Release / 静态源）。

示例：
  python tools/publish_release.py --version 1.1.0 --dry-run
  python tools/publish_release.py --version 1.1.0 --notes "修复问题"
  python tools/publish_release.py --version 1.1.0 --source gitee

环境变量（真实发布时需要；--dry-run 不需要）：
  GITHUB_TOKEN  GitHub PAT（repo 权限；CI 中可用 GITHUB_TOKEN）
  GITEE_TOKEN   Gitee 私人令牌（projects / releases / contents 权限）

所有仓库、URL、应用名、路径均来自配置文件（默认 autoupdate.json），不在代码里写死。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))
import make_release as mr  # noqa: E402

_REPO_RE = mr.re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_API = "https://api.github.com"
_GITHUB_UPLOAD = "https://uploads.github.com"
_GITEE_API = "https://gitee.com/api/v5"


def _ensure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _http_request(method: str, url: str, *, headers: dict | None = None,
                  data: bytes | None = None, timeout: int = 120) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception as exc:
        raise SystemExit(f"请求失败 {method} {url.split('?')[0]}: {exc}") from exc


def _expect(status: int, body: bytes, action: str, ok=(200, 201)) -> bytes:
    if status not in ok:
        text = body[:500].decode("utf-8", "replace")
        raise SystemExit(f"{action} 失败：HTTP {status} {text}")
    return body


def _json_or_fail(status: int, body: bytes, action: str, ok=(200, 201)) -> dict:
    raw = _expect(status, body, action, ok)
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise SystemExit(f"{action} 返回非 JSON: {raw[:300]!r}") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"{action} 返回格式异常")
    return data


def _split_repo(repo: str, label: str) -> tuple[str, str]:
    text = str(repo or "").strip()
    if not _REPO_RE.match(text):
        raise SystemExit(f"非法的 {label} 仓库（需要 owner/repo）: {repo!r}")
    owner, name = text.split("/", 1)
    return owner, name


def _format_url_base(template: str | None, version: str, tag: str) -> str | None:
    if not template:
        return None
    try:
        return str(template).format(version=version, tag=tag)
    except (KeyError, IndexError, ValueError) as exc:
        raise SystemExit(f"zip_url_base 模板非法: {template!r}（可用 {version}/{tag} 占位）") from exc


def _github_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "win-auto-update-publisher",
    }


def publish_github(repo: str, tag: str, version: str, notes: str, assets: list[Path], token: str) -> None:
    owner, name = _split_repo(repo, "GitHub")
    headers = _github_headers(token)
    base = f"{_GITHUB_API}/repos/{owner}/{name}"
    status, body = _http_request("GET", f"{base}/releases/tags/{urllib.parse.quote(tag, safe='')}", headers=headers)
    if status == 404:
        payload = json.dumps({
            "tag_name": tag,
            "name": tag,
            "body": notes,
            "draft": False,
            "prerelease": "-" in version,
        }).encode("utf-8")
        headers_json = {**headers, "Content-Type": "application/json"}
        release = _json_or_fail(*_http_request("POST", f"{base}/releases", headers=headers_json, data=payload),
                                f"GitHub 创建 Release {tag}")
    else:
        release = _json_or_fail(status, body, f"GitHub 查询 Release {tag}")
    release_id = release.get("id")
    if not release_id:
        raise SystemExit(f"GitHub Release {tag} 缺少 id")
    if notes:
        payload = json.dumps({"body": notes}).encode("utf-8")
        headers_json = {**headers, "Content-Type": "application/json"}
        _json_or_fail(*_http_request("PATCH", f"{base}/releases/{release_id}", headers=headers_json, data=payload),
                      f"GitHub 更新 Release {tag}")

    status, body = _http_request("GET", f"{base}/releases/{release_id}/assets?per_page=100", headers=headers)
    _expect(status, body, "GitHub 查询附件")
    try:
        existing_list = json.loads(body.decode("utf-8"))
    except Exception:
        existing_list = []
    if not isinstance(existing_list, list):
        existing_list = []
    by_name = {str(a.get("name")): a for a in existing_list if isinstance(a, dict) and a.get("id")}

    for asset in assets:
        old = by_name.get(asset.name)
        if old:
            _expect(*_http_request("DELETE", f"{base}/releases/assets/{old['id']}", headers=headers),
                    f"GitHub 删除旧附件 {asset.name}")
        data = asset.read_bytes()
        upload_url = (
            f"{_GITHUB_UPLOAD}/repos/{owner}/{name}/releases/{release_id}/assets"
            f"?name={urllib.parse.quote(asset.name, safe='')}"
        )
        ctype = "application/json" if asset.suffix.lower() == ".json" else "application/zip"
        _json_or_fail(*_http_request(
            "POST", upload_url, headers={**headers, "Content-Type": ctype}, data=data
        ), f"GitHub 上传附件 {asset.name}")
        print(f"[publish] GitHub {repo} {tag}: {asset.name} ({len(data)} bytes)")


def _gitee_url(path: str, token: str, params: dict | None = None) -> str:
    query = {"access_token": token}
    if params:
        query.update({k: str(v) for k, v in params.items()})
    return f"{_GITEE_API}/repos/{path}?{urllib.parse.urlencode(query)}"


def _gitee_req(method: str, repo: str, path: str, token: str, *,
               params: dict | None = None, form: dict | None = None,
               data: bytes | None = None, headers: dict | None = None) -> tuple[int, bytes]:
    url = _gitee_url(f"{repo}/{path.lstrip('/')}" if not path.startswith("repos/") else path, token, params)
    hdrs = headers or {}
    if form is not None:
        data = urllib.parse.urlencode({k: str(v) for k, v in form.items() if v is not None}).encode("utf-8")
        hdrs = {"Content-Type": "application/x-www-form-urlencoded", **hdrs}
    return _http_request(method, url, headers=hdrs, data=data)


def _multipart_file(field: str, filename: str, data: bytes) -> tuple[bytes, str]:
    boundary = "----winAutoUpdate" + uuid.uuid4().hex
    lines = [
        f"--{boundary}".encode(),
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"'.encode("utf-8"),
        b"Content-Type: application/octet-stream",
        b"",
        data,
        f"--{boundary}--".encode(),
        b"",
    ]
    return b"\r\n".join(lines), f"multipart/form-data; boundary={boundary}"


def _gitee_commit_manifest(repo: str, branch: str, rel_path: str, manifest_path: Path, app: str, tag: str, token: str) -> None:
    rel = rel_path.strip("/")
    encoded = urllib.parse.quote(rel, safe="")
    status, body = _gitee_req("GET", repo, f"contents/{encoded}", token, params={"ref": branch})
    old_sha = None
    same = False
    if status == 200:
        try:
            info = json.loads(body.decode("utf-8"))
            old_sha = info.get("sha")
            if old_sha and info.get("content"):
                remote = base64.b64decode(info["content"])
                same = remote == manifest_path.read_bytes()
        except Exception:
            pass
    elif status != 404:
        _expect(status, body, f"Gitee 查询 {rel}")
    if same:
        print(f"[publish] Gitee {repo} {branch}:{rel} 已是最新，跳过提交")
        return
    form = {
        "content": base64.b64encode(manifest_path.read_bytes()).decode("ascii"),
        "message": f"chore: 更新 {app} 更新清单 {tag}",
        "branch": branch,
    }
    if old_sha:
        form["sha"] = old_sha
        method = "PUT"
    else:
        method = "POST"
    status, body = _gitee_req(method, repo, f"contents/{encoded}", token, form=form)
    _json_or_fail(status, body, f"Gitee 提交 {rel} ({method})")


def publish_gitee(repo: str, branch: str, tag: str, version: str, notes: str,
                  zip_path: Path, manifest_path: Path, manifest_rel_path: str,
                  app: str, token: str) -> None:
    _split_repo(repo, "Gitee")
    status, body = _gitee_req("GET", repo, f"releases/tags/{urllib.parse.quote(tag, safe='')}", token)
    existing = None
    if status == 200:
        existing = json.loads(body.decode("utf-8"))
    elif status != 404:
        _expect(status, body, f"Gitee 查询 Release {tag}")
    if existing is None:
        form = {
            "tag_name": tag,
            "name": tag,
            "body": notes,
            "target_commitish": branch,
            "prerelease": "true" if "-" in version else "false",
        }
        status, body = _gitee_req("POST", repo, "releases", token, form=form)
        release = _json_or_fail(status, body, f"Gitee 创建 Release {tag}")
    else:
        release = existing

    release_id = release.get("id")
    if not release_id:
        raise SystemExit(f"Gitee Release {tag} 缺少 id")
    assets = release.get("assets") or []
    if isinstance(assets, dict):
        assets = assets.get("assets") or []
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        asset_name = str(asset.get("name") or asset.get("file_name") or "")
        if asset_name != zip_path.name:
            continue
        asset_id = asset.get("id") or asset.get("attach_file_id")
        if asset_id:
            st, bd = _gitee_req("DELETE", repo, f"releases/{tag}/attach_files/{asset_id}", token)
            if st not in (200, 204):
                # 兼容部分实例使用 release_id 作为路径参数
                _gitee_req("DELETE", repo, f"releases/{release_id}/attach_files/{asset_id}", token)
    data = zip_path.read_bytes()
    mp_data, ctype = _multipart_file("file", zip_path.name, data)
    status, body = _gitee_req(
        "POST", repo, f"releases/{release_id}/attach_files", token,
        data=mp_data, headers={"Content-Type": ctype},
    )
    _json_or_fail(status, body, f"Gitee 上传附件 {zip_path.name}")
    print(f"[publish] Gitee {repo} {tag}: {zip_path.name} ({len(data)} bytes)")

    _gitee_commit_manifest(repo, branch, manifest_rel_path, manifest_path, app, tag, token)
    print(f"[publish] Gitee {repo} {branch}:{manifest_rel_path.lstrip('/')}")


def _resolve_path(base: Path, value) -> Path | None:
    if not value:
        return None
    p = Path(str(value)).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


def _norm_sources(selected: list[str] | None, sources: list[dict]) -> list[dict]:
    names = [s.get("name") for s in sources]
    if not selected:
        return sources
    wanted = []
    for item in selected:
        for part in str(item).split(","):
            part = part.strip()
            if part:
                wanted.append(part)
    if "all" in wanted:
        return sources
    unknown = [w for w in wanted if w not in names]
    if unknown:
        raise SystemExit(f"未知 --source: {unknown}；可选: {names} 或 all")
    return [s for s in sources if s.get("name") in wanted]


def main(argv: list | None = None) -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="按配置构建并发布 GitHub/Gitee 自动更新")
    ap.add_argument("--config", default="autoupdate.json", help="项目配置（默认 autoupdate.json）")
    ap.add_argument("--version", default=None, help="发布版本（默认配置 app.version）")
    ap.add_argument("--src", default=None, type=Path, help="PyInstaller 产物（默认配置 paths.dist）")
    ap.add_argument("--exe", default=None, help="exe 文件名（默认配置 app.exe）")
    ap.add_argument("--notes", default=None, help="更新说明")
    ap.add_argument("--sign-key", default=None, help="Ed25519 私钥文件（默认配置 paths.sign_key）")
    ap.add_argument("--min-version", default=None, help="低于该版本的客户端强制更新")
    ap.add_argument("--mandatory", action="store_true", help="标记强制更新")
    ap.add_argument("--exclude", action="append", default=[], help="额外排除 glob（可多次指定）")
    ap.add_argument("--source", action="append", default=None, help="只发布指定源（可多次/逗号分隔；默认 all）")
    ap.add_argument("--dry-run", action="store_true", help="只构建产物并显示将上传的内容，不联网")
    ap.add_argument("--force", action="store_true", help="允许覆盖同/低版本产物")
    args = ap.parse_args(argv)

    cfg, base = mr.load_project_config(args.config)
    cfg_app = cfg.get("app") if isinstance(cfg.get("app"), dict) else {}
    cfg_paths = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
    cfg_release = cfg.get("release") if isinstance(cfg.get("release"), dict) else {}
    sources = cfg.get("sources")
    if not isinstance(sources, list) or not sources:
        raise SystemExit("配置缺少 sources 列表（可参考 autoupdate.example.json）")
    selected_sources = _norm_sources(args.source, sources)

    # 应用名/版本等统一校验
    app_name = mr._validate_name(str(cfg_app.get("name") or ""), mr._APP_RE, "app.name")
    version = mr._normalize_version(args.version or cfg_app.get("version"), "version")
    exe_name = mr._validate_name(args.exe or cfg_app.get("exe") or f"{app_name}.exe", mr._EXE_RE, "exe")
    platform = mr._validate_name(str(cfg_app.get("platform") or "win64"), mr._PLATFORM_RE, "platform")
    manifest_name = mr._validate_name(
        str(cfg_paths.get("manifest_name") or "latest.json"),
        mr.re.compile(r"^[^\\/:*?\"<>|]+\.json$"), "manifest_name",
    )
    src = Path(args.src).expanduser().resolve() if args.src else _resolve_path(base, cfg_paths.get("dist"))
    if not src:
        raise SystemExit("缺少 --src 或配置 paths.dist")
    if not src.exists():
        raise SystemExit(f"找不到产物 --src: {src}")

    sign_key = Path(args.sign_key).expanduser().resolve() if args.sign_key else _resolve_path(base, cfg_paths.get("sign_key"))
    if sign_key and not sign_key.is_file():
        if args.dry_run:
            print(f"[warn] 签名私钥不存在: {sign_key}；dry-run 将生成未签名 manifest")
            sign_key = None
        else:
            raise SystemExit(f"找不到签名私钥: {sign_key}（正式发布必须签名；请先运行 tools/keygen.py）")
    if not sign_key and not args.dry_run:
        raise SystemExit("未配置签名私钥；请用 --sign-key 或配置 paths.sign_key（正式发布禁止未签名）")

    notes = args.notes if args.notes is not None else (cfg_release.get("notes") or "")
    base_out = _resolve_path(base, cfg_paths.get("out") or "release")
    assert base_out is not None

    for source in selected_sources:
        if not isinstance(source, dict):
            raise SystemExit("sources 中每一项必须是对象")
        sname = str(source.get("name") or "").strip()
        stype = str(source.get("type") or "").strip()
        if not sname or not mr.re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$", sname):
            raise SystemExit(f"非法 source.name: {source.get('name')!r}")
        tag_prefix = str(source.get("tag_prefix") or "v")
        tag = f"{tag_prefix}{version}"
        repo = str(source.get("repo") or "").strip()
        branch = str(source.get("branch") or "main").strip()
        if stype in ("github-release", "gitee-release"):
            _split_repo(repo, stype)
        if not branch:
            raise SystemExit(f"source {sname} 缺少 branch")

        out_dir = _resolve_path(base, source.get("out")) or (base_out / sname)
        assert out_dir is not None
        build_args = [
            "--app", app_name,
            "--version", version,
            "--src", str(src),
            "--exe", exe_name,
            "--out", str(out_dir),
            "--platform", platform,
            "--manifest-name", manifest_name,
            "--notes", notes,
        ]
        if sign_key:
            build_args += ["--sign-key", str(sign_key)]
        if args.min_version:
            build_args += ["--min-version", args.min_version]
        if args.mandatory:
            build_args.append("--mandatory")
        if args.force:
            build_args.append("--force")
        for pat in args.exclude:
            build_args += ["--exclude", pat]

        url_base = _format_url_base(source.get("zip_url_base"), version, tag)
        if not url_base and stype == "gitee-release":
            url_base = f"https://gitee.com/{repo}/releases/download/{tag}"
        if url_base:
            build_args += ["--url-base", url_base]

        print(f"\n=== [{sname}] 构建 {stype} 产物 ===")
        mr.main(build_args)
        zip_path = out_dir / f"{app_name}-{version}-{platform}.zip"
        manifest_path = out_dir / manifest_name
        if not zip_path.is_file() or not manifest_path.is_file():
            raise SystemExit(f"构建完成但缺少产物: {zip_path} / {manifest_path}")
        assets = [zip_path, manifest_path]

        if args.dry_run:
            print(f"[dry-run] {sname}: 将上传/提交 {[p.name for p in assets]}（manifest.url 见上）")
            continue
        if stype == "github-release":
            token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
            if not token:
                raise SystemExit("缺少环境变量 GITHUB_TOKEN（或 GH_TOKEN）")
            publish_github(repo, tag, version, notes, assets, token)
        elif stype == "gitee-release":
            token = os.environ.get("GITEE_TOKEN")
            if not token:
                raise SystemExit("缺少环境变量 GITEE_TOKEN")
            manifest_rel = str(source.get("manifest_path") or f"update/{manifest_name}")
            publish_gitee(repo, branch, tag, version, notes, zip_path, manifest_path,
                          manifest_rel, app_name, token)
        elif stype == "static":
            print(f"[manual] static 源 {sname}: 请自行把 {zip_path.name} 与 {manifest_name} 上传到对应静态地址。")
        else:
            raise SystemExit(f"source {sname} 的 type 不支持自动发布: {stype!r}（可选 github-release / gitee-release / static）")

    print("\n[publish] 完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())