#!/usr/bin/env python3
"""同步更新版本号：一次改写 autoupdate.json 的 app.version、客户端配置 APP_VERSION 与 pyproject.toml。

用法：
  python tools/bump_version.py 1.1.0
  python tools/bump_version.py 1.1.0 --config autoupdate.json --tag
  python tools/bump_version.py 1.1.0 --dry-run

说明：
  - 配置文件与客户端配置必须同时更新，避免 exe 自报旧版本导致循环自更新；
  - 若配置目录存在 pyproject.toml 且含 [project] version，也同步更新（用于模板/项目元数据一致性）；
  - 所有改动先在内存生成并校验，任一步写入或打 tag 失败都会回滚已写文件；
  - --tag 仅创建本地 annotated tag（v<version>），推送到远端由你自行 git push --tags；
  - publish_release.py 发布前会校验两处版本与 --version 一致。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "updater") not in sys.path:
    sys.path.insert(0, str(_ROOT / "updater"))
from app_updater import VERSION_RE, parse_version  # noqa: E402

_APP_VERSION_RE = re.compile(r"^(APP_VERSION\s*=\s*)(['\"])([^'\"]+)\2", re.M)
_PYPROJECT_VERSION_RE = re.compile(r"^(version\s*=\s*)(['\"])([^'\"]+)\2", re.M)


def _atomic_write(path: Path, text: str) -> None:
    """同目录临时文件 + os.replace 原子写入；临时名含 pid/uuid，异常清理，避免并发互相覆盖。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name = f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(path.parent),
                                         prefix=tmp_name, suffix="", delete=False) as fh:
            tmp_path = Path(fh.name)
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _render_config_version(cfg_path: Path, data: dict, version: str) -> str:
    if not isinstance(data, dict) or not isinstance(data.get("app"), dict):
        raise SystemExit(f"配置文件缺少 app 对象: {cfg_path}")
    data = json.loads(json.dumps(data, ensure_ascii=False))
    data["app"]["version"] = version
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _render_client_version(client_path: Path, text: str, version: str) -> str:
    new_text, count = _APP_VERSION_RE.subn(
        lambda m: f"{m.group(1)}{m.group(2)}{version}{m.group(2)}", text, count=1
    )
    if count != 1:
        raise SystemExit(f"{client_path} 中未找到 APP_VERSION = \"...\" 赋值")
    return new_text


def _render_pyproject_version(text: str, version: str) -> str | None:
    """只更新 [project] 段内的 version；未找到该段/字段时返回 None（不视为错误）。"""
    lines = text.splitlines(keepends=True)
    in_project = False
    hits = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
            continue
        if in_project:
            m = _PYPROJECT_VERSION_RE.match(line)
            if m:
                hits.append((idx, m))
    if not hits:
        return None
    if len(hits) != 1:
        raise SystemExit("pyproject.toml 的 [project] 段内存在多个 version 字段，无法安全同步")
    idx, m = hits[0]
    # 只替换引号内的版本值，保留行尾注释与原有换行符（CRLF/LF）
    line = lines[idx]
    lines[idx] = f"{m.group(1)}{m.group(2)}{version}{m.group(2)}{line[m.end():]}"
    return "".join(lines)


def _validate_tag_prereqs(tag: str, version: str, allow_downgrade: bool) -> None:
    probe = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, text=True)
    if probe.returncode != 0:
        raise SystemExit("--tag 需要在 git 仓库内执行")
    exists = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"], capture_output=True, text=True)
    if exists.returncode == 0:
        raise SystemExit(f"本地 tag 已存在: {tag}")
    if not allow_downgrade:
        listed = subprocess.run(["git", "tag", "-l", "v*"], capture_output=True, text=True)
        newer = []
        for name in listed.stdout.splitlines():
            raw = str(name).strip().lstrip("vV")
            try:
                if VERSION_RE.match(raw) and parse_version(raw) > parse_version(version):
                    newer.append(name)
            except ValueError:
                pass
        if newer:
            raise SystemExit(
                f"拒绝创建低于现存 tag 的版本 {tag}；现存更高 tag: {', '.join(sorted(newer))}"
                "（如确需回退请显式加 --allow-downgrade）"
            )


def main(argv: list | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    ap = argparse.ArgumentParser(description="同步 autoupdate.json 与客户端配置的版本号")
    ap.add_argument("version", help="新版本号（SemVer，如 1.1.0 或 1.2.0-beta.1）")
    ap.add_argument("--config", default="autoupdate.json", help="项目配置（默认 autoupdate.json）")
    ap.add_argument("--client-config", default=None,
                    help="客户端配置（默认读取配置 paths.client_config，否则 autoupdate_config.py）")
    ap.add_argument("--tag", action="store_true", help="同时创建本地 git tag v<version>（不自动 push）")
    ap.add_argument("--allow-downgrade", action="store_true", help="显式允许把版本号降到低于当前版本/现存 tag（危险）")
    ap.add_argument("--dry-run", "--check", dest="dry_run", action="store_true",
                    help="只校验并打印将要修改的文件，不写入、不打 tag")
    args = ap.parse_args(argv)

    version = str(args.version).strip().lstrip("vV")
    if not VERSION_RE.match(version):
        raise SystemExit(f"非法的版本号: {args.version!r}（需要 SemVer，如 1.2.0 或 1.2.0-beta.1）")
    cfg_path = Path(args.config).expanduser().resolve()
    try:
        cfg_text = cfg_path.read_text("utf-8")
        data = json.loads(cfg_text)
    except FileNotFoundError as exc:
        raise SystemExit(f"找不到配置文件: {cfg_path}") from exc
    except Exception as exc:
        raise SystemExit(f"配置文件不是合法 JSON: {cfg_path} ({exc})") from exc
    if not isinstance(data, dict):
        raise SystemExit(f"配置文件顶层必须是 JSON 对象: {cfg_path}")
    cfg_paths = data.get("paths") if isinstance(data.get("paths"), dict) else {}
    client_rel = args.client_config or str(cfg_paths.get("client_config") or "autoupdate_config.py")
    client_path = Path(client_rel)
    if not client_path.is_absolute():
        client_path = (cfg_path.parent / client_path).resolve()

    old_cfg = data.get("app", {}).get("version") if isinstance(data.get("app"), dict) else None
    if not isinstance(old_cfg, str) or not VERSION_RE.match(old_cfg.strip()):
        raise SystemExit(f"当前配置 app.version 非法或缺失: {old_cfg!r}，拒绝在未知基线上升级版本")
    new_tuple, old_tuple = parse_version(version), parse_version(old_cfg.strip())
    if new_tuple < old_tuple and not args.allow_downgrade:
        raise SystemExit(
            f"拒绝降级：当前版本 {old_cfg} > 目标版本 {version}（如确需回退请显式加 --allow-downgrade）"
        )
    # 先完整读取并校验所有文件，全部通过后再写入，避免半写导致版本失配
    try:
        client_text = client_path.read_text("utf-8")
    except FileNotFoundError as exc:
        raise SystemExit(f"找不到客户端配置文件: {client_path}") from exc
    new_cfg_text = _render_config_version(cfg_path, data, version)
    new_client_text = _render_client_version(client_path, client_text, version)

    writes: list[tuple[Path, str, str]] = [
        (cfg_path, cfg_text, new_cfg_text),
        (client_path, client_text, new_client_text),
    ]
    pyproject_path = cfg_path.parent / "pyproject.toml"
    if pyproject_path.is_file():
        py_text = pyproject_path.read_text("utf-8")
        new_py_text = _render_pyproject_version(py_text, version)
        if new_py_text is not None and new_py_text != py_text:
            writes.append((pyproject_path, py_text, new_py_text))

    tag = f"v{version}"
    if args.tag:
        _validate_tag_prereqs(tag, version, args.allow_downgrade)

    if args.dry_run:
        print(f"[bump][dry-run] {cfg_path.name}: app.version {old_cfg!r} -> {version!r}")
        print(f"[bump][dry-run] {client_path.name}: APP_VERSION -> {version!r}")
        for path, _old, _new in writes[2:]:
            print(f"[bump][dry-run] {path.name}: version -> {version!r}")
        if args.tag:
            print(f"[bump][dry-run] 将创建本地 tag {tag}（未执行）")
        return 0

    done: list[tuple[Path, str]] = []
    try:
        for path, old_text, new_text in writes:
            _atomic_write(path, new_text)
            done.append((path, old_text))
        if args.tag:
            res = subprocess.run(["git", "tag", "-a", tag, "-m", f"Release {tag}"], capture_output=True, text=True)
            if res.returncode != 0:
                raise SystemExit(f"创建 tag 失败: {res.stderr.strip()}")
    except BaseException:
        # 任何文件写入或打 tag 失败：回滚全部已写文件；若 tag 已意外创建则删除它
        if args.tag:
            exists = subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
                                    capture_output=True, text=True)
            if exists.returncode == 0:
                subprocess.run(["git", "tag", "-d", tag], capture_output=True, text=True)
        for path, old_text in reversed(done):
            try:
                _atomic_write(path, old_text)
            except Exception:
                pass
        raise
    print(f"[bump] {cfg_path.name}: app.version {old_cfg!r} -> {version!r}")
    print(f"[bump] {client_path.name}: APP_VERSION -> {version!r}")
    for path, _old, _new in writes[2:]:
        print(f"[bump] {path.name}: version -> {version!r}")
    if args.tag:
        print(f"[bump] 已创建本地 tag {tag}（需要时手动 git push {tag}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
