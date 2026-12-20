#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 PyInstaller 的产物打成更新 zip，并生成 latest.json（配合 app_updater.py 使用）。

用法（在 Windows 上执行，输出在 release/ 目录）：
  # onefile：--src 是单个 exe
  python make_release.py --app MyApp --version 1.2.0 --src dist/MyApp.exe --notes "修复若干问题"

  # onedir：--src 是产物目录（目录里要有 exe）
  python make_release.py --app MyApp --version 1.2.0 --src dist/MyApp --exe MyApp.exe --notes "修复若干问题"

  # 强制更新：低于 min_version 的旧客户端会被标记为 mandatory
  python make_release.py --app MyApp --version 2.0.0 --src dist/MyApp --min-version 1.5.0

  # 多数据源（Gitee 主源 + GitHub 备源）：
  #   GitHub 版 manifest 用相对 url（zip 和 latest.json 放同一个 Release）
  python make_release.py --app MyApp --version 1.2.0 --src dist/MyApp --out release
  #   Gitee 版 manifest 用绝对 url（指向 Gitee 发行版附件），提交到 Gitee 仓库的 update/latest.json
  python make_release.py --app MyApp --version 1.2.0 --src dist/MyApp --out release_gitee ^
      --url-base https://gitee.com/<gitee-user>/<repo>/releases/download/v1.2.0

产物：
  release/MyApp-1.2.0-win64.zip   上传到托管平台（GitHub/Gitee Release、OSS、共享盘……）
  release/latest.json             manifest（默认名 latest.json，可用 --manifest-name 改）；
                                  url 默认是相对地址（zip 和 json 放一起即可），
                                  指定 --url-base 后变成 <url-base>/<zip 文件名> 的绝对地址
"""
import argparse
import hashlib
import json
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def make_zip(src: Path, dst: Path) -> None:
    """zip 内保持 exe 在根层级（客户端解压后直接在 staging 根目录找 exe）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        if src.is_file():
            zf.write(src, src.name)
        else:
            for p in sorted(src.rglob("*")):
                if p.is_file():
                    zf.write(p, p.relative_to(src).as_posix())


def guess_exe(src: Path) -> str:
    if src.is_file():
        return src.name
    exes = sorted(p.name for p in src.iterdir() if p.is_file() and p.suffix.lower() == ".exe")
    if len(exes) == 1:
        return exes[0]
    raise SystemExit(f"无法自动确定 exe：目录 {src} 下找到 {exes or '0 个 exe'}，请用 --exe 指定")


def main() -> int:
    ap = argparse.ArgumentParser(description="打包更新 zip 并生成 latest.json")
    ap.add_argument("--app", required=True, help="应用名（用于 zip 文件名）")
    ap.add_argument("--version", required=True, help="新版本号，如 1.2.0（不要带 v）")
    ap.add_argument("--src", required=True, type=Path, help="PyInstaller 产物：单个 exe 或 onedir 目录")
    ap.add_argument("--exe", default=None, help="安装目录内的 exe 文件名；自动推断失败时指定")
    ap.add_argument("--out", default="release", type=Path, help="输出目录（默认 release）")
    ap.add_argument("--platform", default="win64", help="写进 zip 文件名的平台标识（默认 win64）")
    ap.add_argument("--notes", default="", help="更新说明（展示给用户，可含换行）")
    ap.add_argument("--mandatory", action="store_true", help="标记为强制更新")
    ap.add_argument("--min-version", default=None, help="低于该版本的客户端一律强制更新，如 1.5.0")
    ap.add_argument("--url-base", default=None,
                    help="zip 的下载目录前缀；给出后 manifest 的 url 写成绝对地址 前缀/zip文件名。"
                         "Gitee 用 https://gitee.com/<owner>/<repo>/releases/download/<tag>；不给出则用相对地址")
    ap.add_argument("--manifest-name", default="latest.json", help="manifest 文件名（默认 latest.json）")
    args = ap.parse_args()

    src: Path = args.src
    if not src.exists():
        raise SystemExit(f"找不到 --src: {src}")

    version = args.version.strip().lstrip("vV")
    exe_name = args.exe or guess_exe(src)
    if src.is_dir() and not (src / exe_name).is_file():
        raise SystemExit(f"目录 {src} 下没有 {exe_name}，请检查 --exe")
    if src.is_file() and exe_name != src.name:
        raise SystemExit(f"--src 是单文件 {src.name}，与 --exe {exe_name} 不一致")

    out: Path = args.out
    zip_name = f"{args.app}-{version}-{args.platform}.zip"
    zip_path = out / zip_name
    make_zip(src, zip_path)

    zip_url = f"{args.url_base.rstrip('/')}/{zip_name}" if args.url_base else zip_name

    manifest = {
        "version": version,
        "url": zip_url,  # 默认相对地址：客户端相对「提供该 manifest 的源」解析；--url-base 时为绝对地址
        "sha256": sha256_of(zip_path),
        "size": zip_path.stat().st_size,
        "exe": exe_name,
        "notes": args.notes,
        "mandatory": bool(args.mandatory),
        "published_at": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
    }
    if args.min_version:
        manifest["min_version"] = args.min_version.strip().lstrip("vV")

    manifest_path = out / args.manifest_name
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"[ok] {zip_path}  ({manifest['size'] / 1024 / 1024:.2f} MB)")
    print(f"[ok] {manifest_path}")
    print("sha256:", manifest["sha256"])
    print("manifest url:", manifest["url"])
    print("下一步：把 zip 和 manifest 上传（GitHub/Gitee Release 附件放一起；Gitee 也可把 manifest 提交进仓库，用 raw 地址）。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
