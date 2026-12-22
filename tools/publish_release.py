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
构建时固定启用 --fail-on-sensitive：密钥/凭据文件始终拒绝，配置/数据文件默认拒绝；
日志中的 URL 会脱敏 userinfo/query/fragment。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import random
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

_TOOLS = Path(__file__).resolve().parent
if str(_TOOLS) not in sys.path:
    sys.path.insert(0, str(_TOOLS))
import make_release as mr  # noqa: E402

_REPO_RE = mr.re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TAG_PREFIX_RE = mr.re.compile(r"^[A-Za-z0-9._-]{0,16}$")
_BRANCH_RE = mr.re.compile(r"^[A-Za-z0-9._/-]+$")
_MANIFEST_PATH_RE = mr.re.compile(r"^[A-Za-z0-9._/-]+\.json$")
_CLIENT_VERSION_RE = mr.re.compile(r"""^APP_VERSION\s*=\s*['"]([^'"]+)['"]""", mr.re.M)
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


def _redact_url(url: str) -> str:
    """日志中隐藏 URL 的 userinfo、query、fragment，避免泄露签名/访问 token。"""
    try:
        sp = urllib.parse.urlsplit(str(url))
    except Exception:
        return "<invalid-url>"
    if sp.scheme.lower() in ("http", "https"):
        host = sp.hostname or ""
        if ":" in host:
            host = f"[{host}]"  # IPv6 字面量保留方括号
        if sp.port:
            host += f":{sp.port}"
        return urllib.parse.urlunsplit((sp.scheme, host, sp.path, "", ""))
    if sp.scheme.lower() == "file":
        return "file://" + sp.path
    return urllib.parse.urlunsplit((sp.scheme, "", sp.path, "", "")) or "<invalid-url>"


_RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
_RETRYABLE_METHODS = {"GET", "HEAD", "DELETE", "PUT"}


def _parse_retry_after(value) -> float:
    """解析 Retry-After：支持秒数与 HTTP-date；非法/过去时间返回 0。"""
    if value is None:
        return 0.0
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        seconds = float(text)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt is None:
            return 0.0
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return 0.0


def _http_request(method: str, url: str, *, headers: dict | None = None,
                  data: bytes | None = None, timeout: int = 120,
                  retries: int | None = None) -> tuple[int, bytes]:
    """HTTP 请求：对 GET/HEAD/DELETE/PUT 的 429/5xx/网络错误指数退避 + 抖动重试，尊重 Retry-After。

    非幂等 POST（创建 Release 等）不自动重试，避免重复创建；错误信息统一用脱敏 URL（去 userinfo/query/fragment）。
    """
    upper = method.upper()
    attempts = (3 if retries is None else max(1, int(retries))) if upper in _RETRYABLE_METHODS else 1
    redacted = _redact_url(url)
    last_err = ""
    for attempt in range(attempts):
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        retry_after = 0.0
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status, body = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            status, body = exc.code, exc.read()
            retry_after = _parse_retry_after(exc.headers.get("Retry-After"))
        except Exception as exc:
            last_err = f"请求失败 {method} {redacted}: {exc}"
            if attempt < attempts - 1:
                time.sleep(min(3.0, 0.5 * (2 ** attempt)) + random.uniform(0, 0.15))
                continue
            raise SystemExit(last_err) from exc
        if status in _RETRY_STATUS and attempt < attempts - 1:
            delay = retry_after if retry_after > 0 else min(3.0, 0.5 * (2 ** attempt)) + random.uniform(0, 0.15)
            time.sleep(min(delay, 10.0))
            continue
        return status, body
    raise SystemExit(last_err or f"请求失败 {method} {redacted}")


def _expect(status: int, body: bytes, action: str, ok=(200, 201, 204)) -> bytes:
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


def _format_url_base(template: str | None, version: str, tag: str,
                     name: str = "App-0.0.0-win64.zip") -> str | None:
    if not template:
        return None
    return mr.validate_url_template(str(template), version, tag, name, "zip_url_base")


def _validate_tag_prefix(value: str, label: str = "tag_prefix") -> str:
    if not isinstance(value, str) or not _TAG_PREFIX_RE.match(value):
        raise SystemExit(f"非法的 {label}: {value!r}（仅允许字母数字与 ._-，0-16 位）")
    return value


def _validate_branch(value: str, label: str = "branch") -> str:
    if (
        not isinstance(value, str)
        or not value
        or ".." in value
        or not _BRANCH_RE.match(value)
        or value.startswith("/")
        or value.endswith("/")
    ):
        raise SystemExit(f"非法的 {label}: {value!r}")
    return value


def _validate_manifest_path(value: str, label: str = "manifest_path") -> str:
    text = str(value or "").strip()
    parts = text.split("/")
    if (
        not text
        or text.startswith("/")
        or text.endswith("/")
        or "\\" in text
        or ".." in parts
        or any(p in ("", ".", "..") for p in parts)
        or not _MANIFEST_PATH_RE.match(text)
    ):
        raise SystemExit(f"非法的 {label}: {value!r}（必须是仓库内相对路径且以 .json 结尾）")
    try:
        mr.validate_manifest_name(parts[-1], label)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    return text


def _read_client_version(base: Path, client_config: str) -> str | None:
    p = base / client_config
    if not p.is_file():
        return None
    try:
        text = p.read_text("utf-8")
    except OSError:
        return None
    m = _CLIENT_VERSION_RE.search(text)
    return m.group(1).strip() if m else None


def _verify_manifest_url(url: str, manifest_path: Path, attempts: int = 5, delay: float = 1.5) -> None:
    """发布后回读线上 manifest，核对 version/sha256/size 与本地一致。"""
    local = json.loads(manifest_path.read_text("utf-8"))
    last_err = ""
    for attempt in range(max(1, attempts)):
        sep = "&" if "?" in url else "?"
        req_url = f"{url}{sep}_={int(time.time() * 1000)}"
        try:
            status, body = _http_request(
                "GET", req_url,
                headers={"Cache-Control": "no-cache", "User-Agent": "win-auto-update-publisher"},
                timeout=30, retries=1,
            )
            if status == 200:
                data = json.loads(body.decode("utf-8-sig"))
                if not isinstance(data, dict):
                    last_err = "线上 manifest 不是对象"
                elif data.get("version") != local.get("version"):
                    last_err = f"version 不一致: 线上={data.get('version')!r} 本地={local.get('version')!r}"
                elif data.get("sha256") != local.get("sha256"):
                    last_err = "sha256 不一致"
                elif data.get("size") != local.get("size"):
                    last_err = "size 不一致"
                else:
                    print(f"[verify] {_redact_url(url)} version={data.get('version')} sha256={str(data.get('sha256'))[:12]}...")
                    return
            else:
                last_err = f"HTTP {status}"
        except Exception as exc:
            last_err = str(exc)
        if attempt < attempts - 1:
            time.sleep(delay)
    raise SystemExit(f"发布后回读校验失败 {_redact_url(url)}: {last_err}")


def _verify_github_release(repo: str, tag: str, manifest_path: Path, zip_path: Path, token: str) -> None:
    """GitHub 发布后按 Release API 校验附件（不依赖 releases/latest 别名，兼容 prerelease 与回填旧版本）。"""
    owner, name = _split_repo(repo, "GitHub")
    base = f"{_GITHUB_API}/repos/{owner}/{name}"
    headers = _github_headers(token)
    status, body = _http_request("GET", f"{base}/releases/tags/{urllib.parse.quote(tag, safe='')}",
                                 headers=headers)
    release = _json_or_fail(status, body, f"GitHub 发布后查询 Release {tag}")
    if release.get("draft"):
        raise SystemExit(f"GitHub 发布后校验失败：Release {tag} 仍是 draft")
    assets = release.get("assets") or []
    if not isinstance(assets, list):
        assets = []
    by_name = {str(a.get("name")): a for a in assets if isinstance(a, dict)}
    for local in (manifest_path, zip_path):
        asset = by_name.get(local.name)
        if not asset:
            raise SystemExit(f"GitHub 发布后校验失败：Release {tag} 缺少附件 {local.name}")
        size = asset.get("size")
        if size is not None:
            try:
                if int(size) != local.stat().st_size:
                    raise SystemExit(
                        f"GitHub 发布后校验失败：附件 {local.name} 大小 {size} != 本地 {local.stat().st_size}"
                    )
            except (TypeError, ValueError):
                pass
        asset_id = asset.get("id")
        if asset_id:
            st, downloaded = _http_request(
                "GET", f"{base}/releases/assets/{asset_id}",
                headers={**headers, "Accept": "application/octet-stream"}, timeout=120,
            )
            if st != 200:
                raise SystemExit(f"GitHub 发布后校验失败：下载附件 {local.name} 返回 HTTP {st}")
            if downloaded != local.read_bytes():
                raise SystemExit(f"GitHub 发布后校验失败：附件 {local.name} 内容与本地不一致")
    print(f"[verify] GitHub {repo} {tag}: 附件 {manifest_path.name} / {zip_path.name} 已存在且内容一致")


def _gitee_contents_get(repo: str, rel_path: str, token: str, params: dict | None = None) -> tuple[int, bytes, str]:
    """兼容 Gitee Contents API 对斜杠编码的两种路由：先 %2F，再保留 /。"""
    rel = rel_path.strip("/")
    variants = [urllib.parse.quote(rel, safe=""), urllib.parse.quote(rel, safe="/")]
    first = None
    for idx, variant in enumerate(dict.fromkeys(variants)):
        status, body = _gitee_req("GET", repo, f"contents/{variant}", token, params=params)
        if first is None:
            first = (status, body, variant)
        if 200 <= status < 300:
            return status, body, variant
        if idx == 0 and status not in (404, 405):
            return status, body, variant
        # idx > 0：只有非 404/405 且 < 500 的错误才覆盖第一路由的结果；
        # 5xx 回落为第一路由（第一路由 404 时按未发布继续，未发布时第二路由 500 不阻断发布）
        if idx > 0 and status not in (404, 405) and status < 500:
            return status, body, variant
    assert first is not None
    return first


def _verify_gitee_manifest(repo: str, branch: str, rel_path: str, manifest_path: Path, token: str,
                           zip_path: Path | None = None, tag: str | None = None) -> None:
    """Gitee 发布后按 Contents API 校验仓库内 manifest 字节（绕过 raw CDN 缓存）。"""
    _split_repo(repo, "Gitee")
    rel = rel_path.strip("/")
    status, body, _variant = _gitee_contents_get(repo, rel, token, {"ref": branch})
    info = _json_or_fail(status, body, f"Gitee 发布后读取 {rel}")
    content = info.get("content")
    if not isinstance(content, str) or not content:
        raise SystemExit(f"Gitee 发布后校验失败：{rel} 缺少 content")
    try:
        remote = base64.b64decode(content)
    except Exception as exc:
        raise SystemExit(f"Gitee 发布后校验失败：{rel} content 不是合法 base64") from exc
    if remote != manifest_path.read_bytes():
        raise SystemExit(f"Gitee 发布后校验失败：{branch}:{rel} 内容与本地 manifest 不一致")
    if zip_path is not None and tag:
        st, bd = _gitee_req("GET", repo, f"releases/tags/{urllib.parse.quote(tag, safe='')}", token)
        if st != 200:
            raise SystemExit(f"Gitee 发布后校验失败：查询 Release {tag} 返回 HTTP {st}")
        try:
            rel_info = json.loads(bd.decode("utf-8"))
        except Exception as exc:
            raise SystemExit(f"Gitee 发布后校验失败：Release {tag} 返回非 JSON: {exc}") from exc
        assets = rel_info.get("assets") or []
        if isinstance(assets, dict):
            assets = assets.get("assets") or []
        found = None
        for a in assets if isinstance(assets, list) else []:
            if isinstance(a, dict) and str(a.get("name") or a.get("file_name") or "") == zip_path.name:
                found = a
                break
        if found is None:
            raise SystemExit(f"Gitee 发布后校验失败：Release {tag} 缺少附件 {zip_path.name}")
        a_size = found.get("size")
        if a_size is not None:
            try:
                if int(a_size) != zip_path.stat().st_size:
                    raise SystemExit(
                        f"Gitee 发布后校验失败：附件 {zip_path.name} 大小 {a_size} != 本地 {zip_path.stat().st_size}"
                    )
            except (TypeError, ValueError):
                pass
        print(f"[verify] Gitee {repo} {tag}: 附件 {zip_path.name} 已存在且大小一致")
    print(f"[verify] Gitee {repo} {branch}:{rel} API 内容与本地 manifest 一致")


def _tag_version(text: str) -> str | None:
    m = mr.re.search(r"(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)", str(text or ""))
    if not m:
        return None
    return m.group(1) if VERSION_RE_OK(m.group(1)) else None


def _github_online_versions(repo: str, token: str, manifest_name: str, timeout: int = 30) -> list[str]:
    """通过 GitHub Releases API（带 token）枚举与 manifest_name 对应的版本。

    - 分页读取全部 Release（per_page=100）；
    - 只纳入资产列表中存在同名 manifest 附件的 Release，找不到不回退 tag（源码 tag Release 不参与）；
    - 稳定通道清单（latest.json）额外跳过 prerelease=True 或 tag 带 SemVer 预发布后缀的 Release，
      避免 v1.5.0-beta.1 的 beta 发布拦截 stable 1.4.4；beta 通道清单（latest-beta.json）只看同名附件。
    """
    owner, name = _split_repo(repo, "GitHub")
    base = f"{_GITHUB_API}/repos/{owner}/{name}"
    headers = _github_headers(token)
    releases: list = []
    page = 1
    while page <= 50:
        status, body = _http_request(
            "GET", f"{base}/releases?per_page=100&page={page}", headers=headers, timeout=timeout
        )
        if status in (401, 403):
            raise SystemExit(f"GitHub 线上版本检查失败：token 无权限（HTTP {status}），请检查 GITHUB_TOKEN repo 权限")
        if status == 404:
            raise SystemExit(
                f"GitHub 线上版本检查失败：仓库 {repo} 不存在或 token 无权限访问"
                "（HTTP 404；私有仓库必须提供 GITHUB_TOKEN）"
            )
        if status != 200:
            raise SystemExit(f"GitHub 线上版本检查失败：查询 Releases 返回 HTTP {status}")
        try:
            chunk = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise SystemExit(f"GitHub 线上版本检查失败：Releases 返回非 JSON ({exc})") from exc
        if not isinstance(chunk, list):
            raise SystemExit("GitHub 线上版本检查失败：Releases 返回格式异常")
        releases.extend(chunk)
        if len(chunk) < 100:
            break
        page += 1
    stable_manifest = mr.is_stable_channel_manifest(manifest_name)
    versions: list[str] = []
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        tag_name = str(rel.get("tag_name") or "")
        if stable_manifest:
            if rel.get("prerelease"):
                continue
            tv_tag = _tag_version(tag_name)
            if tv_tag and "-" in tv_tag:
                continue
            tag_body = tag_name.strip()
            if tag_body[:1] in ("v", "V"):
                tag_body = tag_body[1:]
            try:
                if VERSION_RE_OK(tag_body) and mr.parse_version(tag_body)[3] == 0:
                    continue
            except Exception:
                pass
        for asset in rel.get("assets") or []:
            if not isinstance(asset, dict) or str(asset.get("name") or "") != manifest_name:
                continue
            aid = asset.get("id")
            if not aid:
                continue
            st, bd = _http_request(
                "GET", f"{base}/releases/assets/{aid}",
                headers={**headers, "Accept": "application/octet-stream"}, timeout=timeout,
            )
            if st != 200:
                raise SystemExit(f"GitHub 线上版本检查失败：读取 {tag_name} 的 {manifest_name} 返回 HTTP {st}")
            try:
                data = json.loads(bd.decode("utf-8-sig"))
                v = str(data.get("version") or "").strip()
            except Exception as exc:
                raise SystemExit(f"GitHub 线上版本检查失败：{manifest_name} 解析失败 ({exc})") from exc
            if not VERSION_RE_OK(v):
                raise SystemExit(f"GitHub 线上 manifest version 不合法: {v!r}")
            versions.append(v)
            break
    return versions

def _fetch_online_version(source: dict, stype: str, branch: str, token: str | None,
                          timeout: int = 30) -> str | None:
    """抓取线上 manifest 版本用于发布前单调性检查。

    - GitHub：有 token 时走 Releases API（含 prerelease，私有仓库可用）；无 token 时 URL 404 会再用公开 API 区分
      “确实未发布”与“私有仓库/无权限/地址错误”，无法确认时显式失败而不是静默当作未发布。
    - Gitee：有 token 且有 manifest_path 时走 Contents API 双路由（%2F / 保留 /），均 404 才视为未发布。
    - static：仅按 manifest_url 回读（404 仍视为未发布，static 无仓库 API 可交叉确认）。
    """
    url = str(source.get("manifest_url") or "").strip()
    repo = str(source.get("repo") or "").strip()
    if stype == "gitee-release" and token and source.get("manifest_path"):
        rel = _validate_manifest_path(str(source["manifest_path"]))
        status, body, _variant = _gitee_contents_get(repo, rel, token, {"ref": branch})
        if status == 404:
            return None
        if status == 200:
            try:
                info = json.loads(body.decode("utf-8"))
                remote = json.loads(base64.b64decode(info["content"]).decode("utf-8"))
                v = str(remote.get("version") or "").strip()
            except Exception as exc:
                raise SystemExit(f"线上 Gitee manifest 解析失败: {exc}") from exc
            if not VERSION_RE_OK(v):
                raise SystemExit(f"线上 Gitee manifest version 不合法: {v!r}")
            return v
        text = body[:300].decode("utf-8", "replace")
        raise SystemExit(f"抓取线上 Gitee manifest 失败：HTTP {status} {text}")
    if stype == "github-release" and token and repo and Path(urllib.parse.urlsplit(url).path or "/latest.json").name:
        manifest_name = Path(urllib.parse.urlsplit(url).path or "/latest.json").name
        if not manifest_name.endswith(".json"):
            manifest_name = "latest.json"
        versions = _github_online_versions(repo, token, manifest_name, timeout=timeout)
        if not versions:
            return None
        return max(versions, key=mr.parse_version)
    if not url:
        return None
    sep = "&" if "?" in url else "?"
    req_url = f"{url}{sep}_={int(time.time() * 1000)}"
    status, body = 0, b""
    for attempt in range(2):
        status, body = _http_request("GET", req_url, headers={
            "Cache-Control": "no-cache", "Pragma": "no-cache", "User-Agent": "win-auto-update-publisher",
        }, timeout=timeout)
        if status == 404 and attempt == 0:
            time.sleep(1.0)
            continue
        break
    if status == 404:
        if stype == "github-release" and repo:
            api_headers = {"Accept": "application/vnd.github+json", "User-Agent": "win-auto-update-publisher"}
            api_url = f"{_GITHUB_API}/repos/{repo}/releases?per_page=1"
            if token:
                api_headers = _github_headers(token)
            api_st, api_bd = _http_request("GET", api_url, headers=api_headers, timeout=timeout)
            if api_st == 200:
                try:
                    rels = json.loads(api_bd.decode("utf-8"))
                except Exception:
                    rels = None
                if isinstance(rels, list) and not rels:
                    return None
                raise SystemExit(
                    "线上 manifest_url 返回 404，但 GitHub 仓库已有 Release，无法确认线上版本；"
                    "请配置 GITHUB_TOKEN（私有仓库必需）或检查 manifest_url"
                )
            if api_st in (401, 403, 404):
                raise SystemExit(
                    f"线上 manifest_url 返回 404，且无法确认 GitHub 仓库 {repo} 是否未发布"
                    f"（Releases API HTTP {api_st}；私有仓库/限流请提供 GITHUB_TOKEN）"
                )
            raise SystemExit(f"GitHub 线上版本检查失败：Releases API HTTP {api_st}")
        return None
    if status != 200:
        raise SystemExit(f"抓取线上 manifest 失败 {_redact_url(url)}: HTTP {status}")
    try:
        data = json.loads(body.decode("utf-8-sig"))
        v = str(data.get("version") or "").strip()
    except Exception as exc:
        raise SystemExit(f"线上 manifest 解析失败 {_redact_url(url)}: {exc}") from exc
    if not VERSION_RE_OK(v):
        raise SystemExit(f"线上 manifest version 不合法 {_redact_url(url)}: {v!r}")
    return v


def VERSION_RE_OK(value: str) -> bool:
    try:
        mr.parse_version(value)
        return bool(value)
    except ValueError:
        return False


def _github_headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "win-auto-update-publisher",
    }


def _github_list_paginated(url: str, headers: dict, action: str, timeout: int = 60) -> list:
    """分页读取 GitHub 列表接口（per_page=100），最多 50 页，避免大仓库只取第一页。"""
    items: list = []
    page = 1
    while page <= 50:
        sep = "&" if "?" in url else "?"
        status, body = _http_request("GET", f"{url}{sep}per_page=100&page={page}", headers=headers, timeout=timeout)
        _expect(status, body, action)
        try:
            chunk = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise SystemExit(f"{action} 返回非 JSON: {exc}") from exc
        if not isinstance(chunk, list):
            raise SystemExit(f"{action} 返回格式异常")
        items.extend(chunk)
        if len(chunk) < 100:
            break
        page += 1
    return items


def publish_github(repo: str, tag: str, version: str, notes: str, assets: list[Path], token: str,
                   target_commitish: str | None = None) -> None:
    owner, name = _split_repo(repo, "GitHub")
    headers = _github_headers(token)
    base = f"{_GITHUB_API}/repos/{owner}/{name}"
    status, body = _http_request("GET", f"{base}/releases/tags/{urllib.parse.quote(tag, safe='')}", headers=headers)
    if status == 404:
        create_payload = {
            "tag_name": tag,
            "name": tag,
            "body": notes if notes is not None else "",
            "draft": False,
            "prerelease": "-" in version,
        }
        if target_commitish:
            create_payload["target_commitish"] = target_commitish
        payload = json.dumps(create_payload).encode("utf-8")
        headers_json = {**headers, "Content-Type": "application/json"}
        release = _json_or_fail(*_http_request("POST", f"{base}/releases", headers=headers_json, data=payload),
                                f"GitHub 创建 Release {tag}")
    else:
        release = _json_or_fail(status, body, f"GitHub 查询 Release {tag}")
    release_id = release.get("id")
    if not release_id:
        raise SystemExit(f"GitHub Release {tag} 缺少 id")
    patch: dict = {"prerelease": "-" in version}
    if notes is not None:
        # None = 保持已有 Release 说明不动；显式 "" = 清空旧说明
        patch["body"] = notes
    payload = json.dumps(patch).encode("utf-8")
    headers_json = {**headers, "Content-Type": "application/json"}
    _json_or_fail(*_http_request("PATCH", f"{base}/releases/{release_id}", headers=headers_json, data=payload),
                  f"GitHub 更新 Release {tag}")

    existing_list = _github_list_paginated(
        f"{base}/releases/{release_id}/assets", headers, "GitHub 查询附件"
    )
    by_name = {str(a.get("name")): a for a in existing_list if isinstance(a, dict) and a.get("id")}

    for asset in assets:
        old = by_name.get(asset.name)
        old_bytes = None
        if old:
            # 替换前尽量备份旧附件字节，上传失败时恢复，避免 Release 处于缺包状态
            st, bd = _http_request("GET", f"{base}/releases/assets/{old['id']}",
                                   headers={**headers, "Accept": "application/octet-stream"})
            if st == 200:
                old_bytes = bd
            _expect(*_http_request("DELETE", f"{base}/releases/assets/{old['id']}", headers=headers),
                    f"GitHub 删除旧附件 {asset.name}")
        data = asset.read_bytes()
        upload_url = (
            f"{_GITHUB_UPLOAD}/repos/{owner}/{name}/releases/{release_id}/assets"
            f"?name={urllib.parse.quote(asset.name, safe='')}"
        )
        ctype = "application/json" if asset.suffix.lower() == ".json" else "application/zip"
        try:
            _json_or_fail(*_http_request(
                "POST", upload_url, headers={**headers, "Content-Type": ctype}, data=data
            ), f"GitHub 上传附件 {asset.name}")
        except BaseException as exc:
            restore_err = ""
            if old_bytes is not None:
                for attempt in range(2):
                    try:
                        st, bd = _http_request(
                            "POST", upload_url, headers={**headers, "Content-Type": ctype}, data=old_bytes
                        )
                        if 200 <= st < 300:
                            restore_err = ""
                            break
                        restore_err = f"HTTP {st}"
                    except Exception as rexc:
                        restore_err = str(rexc)
                    if attempt == 0:
                        time.sleep(1.0)
                    else:
                        print(f"[error] GitHub 恢复旧附件 {asset.name} 失败（{restore_err}）；旧附件字节曾在内存中备份")
            if asset.suffix.lower() == ".json":
                raise SystemExit(
                    f"GitHub 附件（zip）已上传/替换，但 manifest 上传失败，需立即重试同版本发布: {exc}"
                    + (f"；旧 manifest 恢复失败：{restore_err}" if restore_err else "")
                ) from exc
            if restore_err:
                raise SystemExit(
                    f"GitHub 上传附件 {asset.name} 失败且旧附件恢复失败（{restore_err}），"
                    f"Release 当前可能缺少/保留旧包，需立即重试同版本发布: {exc}"
                ) from exc
            raise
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
    status, body, encoded = _gitee_contents_get(repo, rel, token, {"ref": branch})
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
    if method == "PUT" and status in (409, 422):
        # 并发提交导致 sha 过期：重新 GET 最新 sha 后重试一次；若线上内容已与本地一致则幂等跳过
        time.sleep(0.5)
        st2, bd2, enc2 = _gitee_contents_get(repo, rel, token, {"ref": branch})
        if st2 == 200:
            try:
                info2 = json.loads(bd2.decode("utf-8"))
                if info2.get("content") and base64.b64decode(info2["content"]) == manifest_path.read_bytes():
                    print(f"[publish] Gitee {repo} {branch}:{rel} 已被其他提交更新为相同内容，跳过")
                    return
                new_sha = info2.get("sha")
                if new_sha:
                    form["sha"] = new_sha
                    encoded = enc2
                    status, body = _gitee_req("PUT", repo, f"contents/{encoded}", token, form=form)
            except Exception:
                pass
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
            "body": notes if notes is not None else "",
            "target_commitish": branch,
            "prerelease": "true" if "-" in version else "false",
        }
        status, body = _gitee_req("POST", repo, "releases", token, form=form)
        release = _json_or_fail(status, body, f"Gitee 创建 Release {tag}")
    else:
        release = existing
        # 已有 Release 时尽力同步说明/预发布标记（API 不同实例路径可能不同，失败仅告警）
        upd_form = {"name": tag, "prerelease": "true" if "-" in version else "false"}
        if notes is not None:
            # None = 保持已有 Release 说明不动；显式 "" = 清空旧说明
            upd_form["body"] = notes
        st, bd = _gitee_req("PATCH", repo, f"releases/{tag}", token, form=upd_form)
        if st not in (200, 201):
            rid = existing.get("id")
            if rid:
                st, bd = _gitee_req("PATCH", repo, f"releases/{rid}", token, form=upd_form)
        if st in (200, 201):
            try:
                release = json.loads(bd.decode("utf-8"))
            except Exception:
                pass
        else:
            print(f"[warn] Gitee {repo} {tag}: 更新已有 Release 说明返回 HTTP {st}（已继续发布附件）")

    release_id = release.get("id")
    if not release_id:
        raise SystemExit(f"Gitee Release {tag} 缺少 id")
    assets = release.get("assets") or []
    if isinstance(assets, dict):
        assets = assets.get("assets") or []
    replaced_backups: dict[str, bytes | None] = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        asset_name = str(asset.get("name") or asset.get("file_name") or "")
        if asset_name != zip_path.name:
            continue
        asset_id = asset.get("id") or asset.get("attach_file_id")
        old_bytes = None
        for dl_key in ("browser_download_url", "download_url"):
            dl_url = str(asset.get(dl_key) or "")
            if dl_url.startswith("http"):
                try:
                    dst, dbd = _http_request("GET", dl_url, timeout=60)
                    if dst == 200:
                        old_bytes = dbd
                        break
                except Exception:
                    pass
        if asset_id:
            st, bd = _gitee_req("DELETE", repo, f"releases/{tag}/attach_files/{asset_id}", token)
            if st not in (200, 204, 404):
                # 兼容部分实例使用 release_id 作为路径参数
                st2, bd2 = _gitee_req("DELETE", repo, f"releases/{release_id}/attach_files/{asset_id}", token)
                _expect(st2, bd2, f"Gitee 删除旧附件 {asset_name}", ok=(200, 204, 404))
        replaced_backups[asset_name] = old_bytes
    data = zip_path.read_bytes()
    mp_data, ctype = _multipart_file("file", zip_path.name, data)
    try:
        status, body = _gitee_req(
            "POST", repo, f"releases/{release_id}/attach_files", token,
            data=mp_data, headers={"Content-Type": ctype},
        )
        _json_or_fail(status, body, f"Gitee 上传附件 {zip_path.name}")
    except BaseException as exc:
        old_bytes = replaced_backups.get(zip_path.name)
        restore_err = ""
        if old_bytes is not None:
            restore_data, restore_ctype = _multipart_file("file", zip_path.name, old_bytes)
            for attempt in range(2):
                try:
                    rst, rbd = _gitee_req("POST", repo, f"releases/{release_id}/attach_files", token,
                                          data=restore_data, headers={"Content-Type": restore_ctype})
                    if 200 <= rst < 300:
                        restore_err = ""
                        break
                    restore_err = f"HTTP {rst}"
                except Exception as rexc:
                    restore_err = str(rexc)
                if attempt == 0:
                    time.sleep(1.0)
        if restore_err:
            print(f"[error] Gitee 恢复旧附件 {zip_path.name} 失败（{restore_err}）；需立即重试同版本发布")
            raise SystemExit(
                f"Gitee 上传附件 {zip_path.name} 失败且旧附件恢复失败（{restore_err}），需立即重试同版本发布: {exc}"
            ) from exc
        raise
    print(f"[publish] Gitee {repo} {tag}: {zip_path.name} ({len(data)} bytes)")

    try:
        _gitee_commit_manifest(repo, branch, manifest_rel_path, manifest_path, app, tag, token)
    except BaseException as exc:
        raise SystemExit(
            f"Gitee 附件 {zip_path.name} 已上传，但 manifest 提交失败，需立即重试同版本发布: {exc}"
        ) from exc
    print(f"[publish] Gitee {repo} {branch}:{manifest_rel_path.lstrip('/')}")


def _resolve_path(base: Path, value) -> Path | None:
    if not value:
        return None
    p = Path(str(value)).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


def _norm_sources(selected: list[str] | None, sources: list[dict]) -> list[dict]:
    names = [s.get("name") for s in sources if isinstance(s, dict)]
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


def _summarize_results(results: list[tuple[str, str, str]]) -> int:
    print("\n[publish] 汇总:")
    failed, skipped = [], []
    completed = []
    for name, status, detail in results:
        print(f"  - {name}: {status}" + (f" ({detail})" if detail else ""))
        if status == "failed":
            failed.append(name)
        elif status == "skipped":
            skipped.append(name)
        elif status in ("ok", "manual", "dry-run"):
            completed.append(name)
    if failed:
        print(f"[publish] 失败源: {', '.join(failed)}；修复后可用 --source {','.join(failed)} 补发（同版本会自动按 --republish 处理）")
        return 1
    if results and not completed:
        print(f"[publish] 没有任何源完成发布（全部被跳过: {', '.join(skipped) or '无'}）；请检查 token 或配置")
        return 1
    return 0


def main(argv: list | None = None) -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="按配置构建并发布 GitHub/Gitee 自动更新")
    ap.add_argument("--config", default="autoupdate.json", help="项目配置（默认 autoupdate.json）")
    ap.add_argument("--version", default=None, help="发布版本（默认配置 app.version）")
    ap.add_argument("--src", default=None, type=Path, help="PyInstaller 产物（默认配置 paths.dist）")
    ap.add_argument("--exe", default=None, help="exe 文件名（默认配置 app.exe）")
    ap.add_argument("--notes", default=None,
                    help="更新说明；不传则保持线上已有 Release 说明不变（传 --notes \"\" 可显式清空）")
    ap.add_argument("--expires", default=None, help="manifest 过期时间（UTC ISO8601，透传给 make_release --expires）")
    ap.add_argument("--sign-key", default=None, help="Ed25519 私钥文件（默认配置 paths.sign_key）")
    ap.add_argument("--min-version", default=None, help="低于该版本的客户端强制更新")
    ap.add_argument("--mandatory", action="store_true", help="标记强制更新")
    ap.add_argument("--exclude", action="append", default=[], help="额外排除 glob（可多次指定）")
    ap.add_argument("--source", action="append", default=None, help="只发布指定源（可多次/逗号分隔；默认 all）")
    ap.add_argument("--dry-run", action="store_true", help="只构建产物并显示将上传的内容，不联网")
    ap.add_argument("--republish", action="store_true", help="允许同版本重发（仅等于现有 manifest 版本；默认发现同版本也会自动重发）")
    ap.add_argument("--allow-downgrade", action="store_true", help="显式允许发布低于现有 manifest 的版本（危险，会回退最新清单）")
    ap.add_argument("--force", action="store_true", help="已弃用：等同 --republish，不再允许降级")
    ap.add_argument("--allow-version-mismatch", action="store_true",
                    help="仅测试：允许 --version 与 autoupdate.json / autoupdate_config.py 不一致")
    ap.add_argument("--no-verify", action="store_true", help="发布后跳过线上 manifest 回读校验")
    ap.add_argument("--offline-check", action="store_true",
                    help="跳过发布前线上版本单调性检查（仅建议离线/测试环境使用）")
    ap.add_argument("--skip-missing-tokens", action="store_true",
                    help="某源缺少 token 时告警并跳过，不视为失败（CI 多源可选发布）")
    ap.add_argument("--verify-static", action="store_true",
                    help="static 源手动上传后回读 manifest_url 校验（需已上传；默认 static 仅提示手动上传）")
    args = ap.parse_args(argv)

    cfg, base = mr.load_project_config(args.config)
    cfg_app = cfg.get("app") if isinstance(cfg.get("app"), dict) else {}
    cfg_paths = cfg.get("paths") if isinstance(cfg.get("paths"), dict) else {}
    cfg_release = cfg.get("release") if isinstance(cfg.get("release"), dict) else {}
    sources = cfg.get("sources")
    if not isinstance(sources, list) or not sources:
        raise SystemExit("配置缺少 sources 列表（可参考 autoupdate.example.json）")
    if not all(isinstance(s, dict) for s in sources):
        raise SystemExit("sources 中每一项必须是对象")
    selected_sources = _norm_sources(args.source, sources)
    if not selected_sources:
        raise SystemExit(
            f"--source 未选择任何有效源: {args.source!r}；可选: {[s.get('name') for s in sources]} 或 all"
        )

    # 应用名/版本等统一校验
    app_name = mr._validate_name(str(cfg_app.get("name") or ""), mr._APP_RE, "app.name")
    version = mr._normalize_version(args.version or cfg_app.get("version"), "version")
    try:
        exe_name = mr.validate_exe_name(str(args.exe or cfg_app.get("exe") or f"{app_name}.exe"), "exe")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    platform = mr._validate_name(str(cfg_app.get("platform") or "win64"), mr._PLATFORM_RE, "platform")
    try:
        manifest_name = mr.validate_manifest_name(str(cfg_paths.get("manifest_name") or "latest.json"), "manifest_name")
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc

    client_config = str(cfg_paths.get("client_config") or "autoupdate_config.py")
    if not args.allow_version_mismatch:
        cfg_version = str(cfg_app.get("version") or "").strip().lstrip("vV")
        if cfg_version != version:
            raise SystemExit(
                f"版本不一致：autoupdate.json app.version={cfg_version!r}，发布版本={version!r}；"
                f"请先运行 python tools/bump_version.py {version}"
            )
        client_version = _read_client_version(base, client_config)
        if client_version is not None and client_version != version:
            raise SystemExit(
                f"版本不一致：{client_config} APP_VERSION={client_version!r}，发布版本={version!r}；"
                f"请先运行 python tools/bump_version.py {version}"
            )
    if "-" in version:
        print("[warn] 当前为预发布版本；GitHub releases/latest 不含 prerelease，beta 通道请使用 Gitee/static 源或独立清单地址")
    src = Path(args.src).expanduser().resolve() if args.src else _resolve_path(base, cfg_paths.get("dist"))
    if not src:
        raise SystemExit("缺少 --src 或配置 paths.dist")
    if not src.exists():
        raise SystemExit(f"找不到产物 --src: {src}")

    env_sign_key = os.environ.get("AUTOUPDATE_SIGN_KEY")
    if args.sign_key:
        sign_key = Path(args.sign_key).expanduser().resolve()
    elif env_sign_key:
        sign_key = Path(env_sign_key).expanduser().resolve()
    else:
        sign_key = _resolve_path(base, cfg_paths.get("sign_key"))
    if sign_key and not sign_key.is_file():
        if args.dry_run:
            print(f"[warn] 签名私钥不存在: {sign_key}；dry-run 仅校验构建，将生成未签名 manifest")
            sign_key = None
        else:
            raise SystemExit(f"找不到签名私钥: {sign_key}（正式发布必须签名；请先运行 tools/keygen.py）")
    if not sign_key and not args.dry_run:
        raise SystemExit("未配置签名私钥；请用 --sign-key 或配置 paths.sign_key（正式发布禁止未签名）")

    # None 表示“未提供更新说明”：保留线上已有 Release 说明；显式 --notes "" 才清空旧说明
    cfg_notes = cfg_release.get("notes")
    notes_explicit = args.notes if args.notes is not None else (cfg_notes if cfg_notes not in (None, "") else None)
    build_notes = notes_explicit if notes_explicit is not None else ""
    expires = args.expires or (cfg_release.get("expires") if isinstance(cfg_release.get("expires"), str) else None)
    # 预检阶段先按 make_release 同一套规则校验时间参数与 --min-version，避免构建到一半才失败
    expires, _ = mr.validate_release_time_args(expires, None)
    min_version = mr.validate_min_version(args.min_version, version)
    base_out = _resolve_path(base, cfg_paths.get("out") or "release")
    assert base_out is not None

    # 预检全部选中源：在任何构建/联网/写入之前发现配置错误，避免部分源已发布、后续源才发现配置非法
    preflight: list[dict] = []
    seen_names: set[str] = set()
    seen_outs: dict[Path, str] = {}
    for source in selected_sources:
        if not isinstance(source, dict):
            raise SystemExit("sources 中每一项必须是对象")
        sname = str(source.get("name") or "").strip()
        stype = str(source.get("type") or "").strip()
        if not sname or not mr.re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$", sname):
            raise SystemExit(f"非法 source.name: {source.get('name')!r}")
        if sname in seen_names:
            raise SystemExit(f"source.name 重复: {sname!r}（每个源必须有唯一名称）")
        seen_names.add(sname)
        if stype not in ("github-release", "gitee-release", "static"):
            raise SystemExit(
                f"source {sname} 的 type 不支持自动发布: {stype!r}（可选 github-release / gitee-release / static）"
            )
        tag_prefix = _validate_tag_prefix(str(source.get("tag_prefix")) if source.get("tag_prefix") is not None else "v",
                                          f"{sname}.tag_prefix")
        tag = f"{tag_prefix}{version}"
        repo = str(source.get("repo") or "").strip()
        branch = _validate_branch(str(source.get("branch") or "main").strip(), f"{sname}.branch")
        if stype in ("github-release", "gitee-release"):
            _split_repo(repo, stype)
        manifest_rel = str(source.get("manifest_path") or f"update/{manifest_name}")
        if stype == "gitee-release":
            manifest_rel = _validate_manifest_path(manifest_rel, f"{sname}.manifest_path")
        if stype == "static" and args.verify_static:
            murl = str(source.get("manifest_url") or "").strip()
            if not murl.startswith(("https://", "http://")):
                raise SystemExit(f"{sname}: --verify-static 需要 static 源配置 http(s) manifest_url")
        if stype == "github-release" and "-" in version and "/releases/latest/download/" in str(source.get("manifest_url") or ""):
            print(f"[warn] {sname}: GitHub releases/latest 不包含 prerelease，客户端将无法通过该地址发现 beta {version}")
        raw_url_base = source.get("zip_url_base")
        if raw_url_base is not None:
            mr.validate_url_template(str(raw_url_base), version, tag,
                                     f"{app_name}-{version}-{platform}.zip", f"{sname}.zip_url_base")
        out_dir = _resolve_path(base, source.get("out")) or (base_out / sname)
        assert out_dir is not None
        out_resolved = out_dir.resolve()
        if out_resolved in seen_outs:
            raise SystemExit(
                f"source {sname} 与 {seen_outs[out_resolved]} 的 out 目录冲突: {out_dir}（每个源必须独立输出目录）"
            )
        seen_outs[out_resolved] = sname
        preflight.append({"source": source, "sname": sname, "stype": stype, "tag_prefix": tag_prefix,
                          "tag": tag, "repo": repo, "branch": branch, "manifest_rel": manifest_rel, "out_dir": out_dir})

    results: list[tuple[str, str, str]] = []
    for plan in preflight:
        source = plan["source"]
        sname = plan["sname"]
        stype = plan["stype"]
        tag_prefix = plan["tag_prefix"]
        tag = plan["tag"]
        repo = plan["repo"]
        branch = plan["branch"]
        manifest_rel = plan["manifest_rel"]
        out_dir = plan["out_dir"]
        token = None
        if not args.dry_run:
            if stype == "github-release":
                token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
                if not token:
                    msg = "缺少环境变量 GITHUB_TOKEN（或 GH_TOKEN）"
                    if args.skip_missing_tokens:
                        print(f"[warn] {sname}: {msg}，已跳过该源")
                        results.append((sname, "skipped", "缺少 GITHUB_TOKEN"))
                        continue
                    raise SystemExit(msg)
            elif stype == "gitee-release":
                token = os.environ.get("GITEE_TOKEN")
                if not token:
                    msg = "缺少环境变量 GITEE_TOKEN"
                    if args.skip_missing_tokens:
                        print(f"[warn] {sname}: {msg}，已跳过该源")
                        results.append((sname, "skipped", "缺少 GITEE_TOKEN"))
                        continue
                    raise SystemExit(msg)
        # 发布前单调性检查：不能只看本地 release/（CI 干净检出为空），必须对比线上 manifest
        if not args.dry_run and not args.offline_check:
            try:
                remote_v = _fetch_online_version(source, stype, branch, token)
            except SystemExit as exc:
                print(f"[error] {sname}: {exc}")
                results.append((sname, "failed", f"线上版本检查失败: {exc}"))
                continue
            except Exception as exc:
                print(f"[error] {sname}: 线上版本检查失败 {exc}")
                results.append((sname, "failed", f"线上版本检查失败: {exc}"))
                continue
            if remote_v:
                try:
                    rv, nv = mr.parse_version(remote_v), mr.parse_version(version)
                except ValueError:
                    rv = nv = None
                if rv is not None and nv is not None and nv < rv:
                    if not args.allow_downgrade:
                        msg = (f"线上已有更高版本 {remote_v} > 待发布 {version}，拒绝降级"
                               "（如确需回退请显式加 --allow-downgrade；离线环境可加 --offline-check）")
                        print(f"[publish] {sname}: {msg}")
                        results.append((sname, "failed", msg))
                        continue
                    print(f"[warn] {sname}: 显式允许线上版本回退 {remote_v} -> {version}（请确认线上清单风险）")
                elif rv is not None and nv is not None and nv == rv:
                    print(f"[publish] {sname}: 线上已是同版本 {remote_v}，将按同版本重发处理（--republish）")
        build_args = [
            "--app", app_name,
            "--version", version,
            "--src", str(src),
            "--exe", exe_name,
            "--out", str(out_dir),
            "--platform", platform,
            "--manifest-name", manifest_name,
            "--notes", build_notes,
            "--fail-on-sensitive",
        ]
        if expires:
            build_args += ["--expires", expires]
        if sign_key:
            build_args += ["--sign-key", str(sign_key)]
        if min_version:
            build_args += ["--min-version", min_version]
        if args.mandatory:
            build_args.append("--mandatory")
        if args.force and not args.republish:
            print("[warn] --force 已弃用：现在仅等同 --republish（同版本重发），不再允许降级")
        # 先看本次输出目录已有 manifest：同版本自动重发（让 dry-run -> 正式发布与 CI 重试可直接成功），
        # 降级仍默认拒绝，只有显式 --allow-downgrade 才透传。
        existing_version = mr._existing_version(out_dir / manifest_name)
        if existing_version:
            try:
                old_v, new_v = mr.parse_version(existing_version), mr.parse_version(version)
            except Exception:
                old_v = new_v = None
            if old_v is not None and new_v is not None:
                if new_v == old_v:
                    build_args.append("--republish")
                    print(f"[publish] {sname}: 输出目录已有同版本 {existing_version}，自动按同版本重发处理")
                elif new_v < old_v:
                    if args.allow_downgrade:
                        build_args.append("--allow-downgrade")
                        print(f"[warn] {sname}: 显式允许版本回退 {existing_version} -> {version}（请确认线上清单风险）")
                    else:
                        print(f"[publish] {sname}: 输出目录已有更高版本 {existing_version}，将按默认降级保护拒绝")
        for pat in args.exclude:
            build_args += ["--exclude", pat]

        url_base = _format_url_base(source.get("zip_url_base"), version, tag,
                                    f"{app_name}-{version}-{platform}.zip")
        if not url_base and stype == "gitee-release":
            url_base = f"https://gitee.com/{repo}/releases/download/{tag}"
        if url_base:
            build_args += ["--url-base", url_base]

        try:
            print(f"\n=== [{sname}] 构建 {stype} 产物 ===")
            mr.main(build_args)
            zip_path = out_dir / f"{app_name}-{version}-{platform}.zip"
            manifest_path = out_dir / manifest_name
            if not zip_path.is_file() or not manifest_path.is_file():
                raise SystemExit(f"构建完成但缺少产物: {zip_path} / {manifest_path}")
            assets = [zip_path, manifest_path]

            if args.dry_run:
                print(f"[dry-run] {sname}: 将上传/提交 {[p.name for p in assets]}（manifest.url 见上）")
                results.append((sname, "dry-run", "产物已构建"))
                continue
            if stype == "github-release":
                publish_github(repo, tag, version, notes_explicit, assets, token, target_commitish=branch)
            elif stype == "gitee-release":
                publish_gitee(repo, branch, tag, version, notes_explicit, zip_path, manifest_path,
                              manifest_rel, app_name, token)
            elif stype == "static":
                print(f"[manual] static 源 {sname}: 请自行把 {zip_path.name} 与 {manifest_name} 上传到对应静态地址。")
                if args.verify_static:
                    manifest_url = str(source.get("manifest_url") or "").strip()
                    try:
                        _verify_manifest_url(manifest_url, manifest_path)
                    except SystemExit as exc:
                        raise SystemExit(f"static 源回读校验失败: {exc}") from exc
                    results.append((sname, "ok", "static 源已上传并回读校验通过"))
                else:
                    results.append((sname, "manual", "static 源需手动上传"))
                continue
            else:
                raise SystemExit(f"source {sname} 的 type 不支持自动发布: {stype!r}（可选 github-release / gitee-release / static）")

            if not args.no_verify:
                if stype == "github-release":
                    _verify_github_release(repo, tag, manifest_path, zip_path, token or "")
                elif stype == "gitee-release":
                    _verify_gitee_manifest(repo, branch, manifest_rel, manifest_path, token or "",
                                           zip_path=zip_path, tag=tag)
                else:
                    manifest_url = str(source.get("manifest_url") or "").strip()
                    if manifest_url:
                        _verify_manifest_url(manifest_url, manifest_path)
                    else:
                        print(f"[verify] {sname}: 未配置 manifest_url，跳过线上回读")
            results.append((sname, "ok", f"{tag} 已发布"))
        except (SystemExit, Exception) as exc:
            print(f"[error] {sname}: {exc}")
            results.append((sname, "failed", str(exc)))

    rc = _summarize_results(results)
    if rc:
        raise SystemExit(1)
    print("[publish] 完成")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())