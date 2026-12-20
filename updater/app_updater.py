# -*- coding: utf-8 -*-
"""Windows exe 自动在线更新模块（纯标准库，无服务器方案）。

思路：把更新包 zip 和一个 latest.json 放在任意「静态可读」的位置
（GitHub / Gitee 的 Release、对象存储 OSS/COS、公司共享盘、甚至本地目录），
exe 自己完成：检查 -> 下载 -> SHA256 校验 -> 解压 -> 退出 -> 由批处理脚本
替换文件 -> 重新启动。无需任何后端服务。

用法（主程序里）：
    from app_updater import AutoUpdater

支持多数据源（如 Gitee 主源 + GitHub 备源），按顺序询问、取最高版本、失败自动跳过：

    updater = AutoUpdater(
        app_name="MyApp",
        current_version="1.2.0",
        manifest_urls=[
            "https://gitee.com/<gitee-user>/<repo>/raw/main/update/latest.json",
            "https://github.com/<user>/<repo>/releases/latest/download/latest.json",
        ],
        log=print,
    )
    updater.cleanup()                      # 每次启动调用：清理上一轮残留
    manifest = updater.check()             # 有新版返回 dict，否则 None（不抛异常）
    if manifest:
        updater.download(progress=...)     # 可选进度回调，返回 False 可取消
        updater.extract()
        updater.install()                  # 启动替换脚本后，主程序必须马上 sys.exit(0)

或者一步到位：
    updater.download_and_install()         # 内部 = download + extract + install

依赖：仅 Python 标准库（3.8+），适用于 PyInstaller onefile 和 onedir。
"""
from __future__ import annotations

import hashlib
import json
import locale
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable, Optional, Sequence

__all__ = ["AutoUpdater", "UpdateError", "UpdateCancelled", "parse_version", "render_apply_bat"]


class UpdateError(RuntimeError):
    """更新流程失败。"""


class UpdateCancelled(UpdateError):
    """下载被 progress 回调取消。"""


def parse_version(version: str) -> tuple:
    """把 'v1.2.3' / '1.2.3-beta' 这类版本号转成 (1, 2, 3)，用于比较大小。"""
    parts = []
    for token in str(version).strip().lstrip("vV").replace("-", ".").split("."):
        digits = ""
        for ch in token:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
        if len(parts) == 3:
            break
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# 替换脚本（批处理）
# 主程序退出后由 cmd 执行：等进程消失 -> robocopy 覆盖 -> 启动新版 -> 自删。
# 模板只含 ASCII 与占位符，路径在运行时由 render_apply_bat 填入。
# ---------------------------------------------------------------------------
_APPLY_BAT = r"""@echo off
setlocal
set "APPDIR={app_dir}"
set "STAGING={staging}"
set "PID={pid}"
set "EXENAME={exe_name}"
set "AUTOSTART={autostart}"

rem ---- 1) wait until the old process has exited (max ~60s) ----
set "TRIES=0"
:wait
set "RUNNING="
for /f "tokens=2 delims=," %%a in ('tasklist /FI "PID eq %PID%" /NH /FO CSV 2^>nul') do (
  if "%%~a"=="%PID%" set "RUNNING=1"
)
if not defined RUNNING goto apply
set /a TRIES+=1
if %TRIES% GEQ 60 goto apply
ping -n 1 -w 200 127.0.0.1 >nul
goto wait

:apply
rem ---- 2) copy new files over the app dir (retry up to 10 rounds) ----
set "N=0"
:copy
robocopy "%STAGING%" "%APPDIR%" /E /PURGE /R:2 /W:1 /NFL /NDL /NJH /NJS /NP >nul
if not errorlevel 8 goto done
set /a N+=1
if %N% GEQ 10 goto done
ping -n 2 -w 200 127.0.0.1 >nul
goto copy

:done
rem ---- 3) start the new version ----
if /i "%AUTOSTART%"=="1" start "" "%APPDIR%\%EXENAME%"
rem ---- 4) delete this script itself ----
(goto) 2>nul & del "%~f0"
"""


def _bat_escape(value: str) -> str:
    """批处理里 % 会被当成变量展开，路径中的 % 需要写成 %%。"""
    return str(value).replace("%", "%%")


def render_apply_bat(app_dir: str, staging: str, pid: int, exe_name: str, autostart: bool = True) -> str:
    """生成替换脚本内容（\n 换行）。路径可含中文、空格。"""
    text = _APPLY_BAT.format(
        app_dir=_bat_escape(app_dir),
        staging=_bat_escape(staging),
        pid=int(pid),
        exe_name=_bat_escape(exe_name),
        autostart="1" if autostart else "0",
    )
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def _write_bat(path: Path, text: str) -> None:
    """按系统 ANSI 代码页写 .bat（中文系统=GBK）；写不了时退回 UTF-8 + chcp 65001。"""
    enc = locale.getpreferredencoding(False) or "utf-8"
    try:
        data = text.encode(enc)
    except (UnicodeEncodeError, LookupError):
        text = text.replace("@echo off\r\n", "@echo off\r\nchcp 65001 >nul\r\n", 1)
        data = text.encode("utf-8")
    path.write_bytes(data)


class AutoUpdater:
    def __init__(
        self,
        app_name: str,
        current_version: str,
        manifest_url: Optional[str] = None,
        *,
        manifest_urls: Optional[Sequence[str]] = None,
        exe_name: Optional[str] = None,
        check_interval: int = 24 * 3600,
        timeout: int = 15,
        log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.app_name = app_name
        self.current_version = current_version

        # 数据源可以是单个 manifest_url，也可以是多源 manifest_urls；去重并保持顺序
        sources = []
        for item in ([manifest_url] if manifest_url else []) + list(manifest_urls or []):
            item = str(item).strip()
            if item and item not in sources:
                sources.append(item)
        if not sources:
            raise ValueError("至少需要一个更新源：manifest_url 或 manifest_urls")
        self.manifest_urls = sources
        self.manifest_url = sources[0]  # 兼容旧代码 / 旧的单源属性
        self._manifest_base = sources[0]  # 当前 manifest 实际来自哪个源（用于解析相对 url）
        self.check_interval = check_interval
        self.timeout = timeout
        self._log = log or (lambda _msg: None)

        # 打包后 sys.executable 就是 exe 自身的绝对路径（onefile / onedir 都一样）
        self.exe_path = Path(sys.executable).resolve()
        self.app_dir = self.exe_path.parent
        self.exe_name = exe_name or self.exe_path.name

        local = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or tempfile.gettempdir()
        safe_name = "".join(c if (c.isalnum() or c in "-_..") else "_" for c in app_name).strip("_") or "app"
        self.work_dir = Path(local) / "AppUpdater" / safe_name
        self.state_file = self.work_dir / "state.json"

        self._manifest: Optional[dict] = None
        self._zip_path: Optional[Path] = None

    # ------------------------------------------------------------------ 基础
    def _resolve(self, url: str) -> str:
        """把 latest.json 里的 url 解析为完整地址（支持相对路径）。"""
        url = str(url).strip()
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        if scheme in ("http", "https", "file") or url.startswith("\\\\") or (len(url) > 1 and url[1] == ":"):
            return url
        base = self._manifest_base or self.manifest_url
        if urllib.parse.urlsplit(base).scheme.lower() in ("http", "https", "file"):
            return urllib.parse.urljoin(base, url)
        return str(Path(base).parent / url)

    def _open_url(self, url: str, timeout: Optional[int] = None):
        """打开更新源，返回 (二进制流, 总字节数或 0)。支持 http(s) / file:// / UNC 共享盘 / 本地路径。"""
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        if scheme in ("http", "https"):
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": f"{self.app_name}/{self.current_version}",
                    "Cache-Control": "no-cache",
                    "Pragma": "no-cache",
                },
            )
            resp = urllib.request.urlopen(req, timeout=timeout or self.timeout)
            total = int(resp.headers.get("Content-Length") or 0)
            return resp, total
        if scheme == "file":
            sp = urllib.parse.urlsplit(url)
            local = urllib.request.unquote(sp.path)
            if sp.netloc and sp.netloc.lower() != "localhost":
                local = "//" + sp.netloc + local
            local = urllib.request.url2pathname(local)
        elif len(scheme) == 1:  # Windows 盘符 C:\...
            local = url
        else:  # UNC \\server\share\... 或普通本地路径
            local = url
        p = Path(local)
        return open(p, "rb"), p.stat().st_size

    def _load_state(self) -> dict:
        try:
            data = json.loads(self.state_file.read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_state(self, state: dict) -> None:
        try:
            self.work_dir.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------------ 检查
    def _fetch_manifest(self, source: str) -> dict:
        stream, _ = self._open_url(source)
        try:
            raw = stream.read()
        finally:
            stream.close()
        manifest = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(manifest, dict) or not manifest.get("version") or not manifest.get("url"):
            raise ValueError("latest.json 格式不正确")
        return manifest

    def check(self, *, force: bool = False) -> Optional[dict]:
        """检查更新。有新版本返回 manifest 字典；否则返回 None。不抛异常。

        多数据源行为：
        - 逐个询问 manifest_urls 中的所有源（上次可用的源优先），取版本号最高的结果；
          这样某个镜像同步滞后时，不会盖住另一个源上更新的版本；
        - 某个源失败（断网/超时/404/格式错误）只记日志并跳过，不影响其它源；
        - 全部源都失败：返回 None，且不更新节流时间（下次启动会再试）；
        - 只要有一个源成功：记住它（state.preferred_source），下次优先请求它；
        - 返回的 manifest 里的相对 url 会相对于「提供该 manifest 的源」解析。

        默认按 check_interval（24h）节流；force=True 立即重新检查（例如用户点了「检查更新」）。
        """
        state = self._load_state()
        now = time.time()
        if not force:
            try:
                if now - float(state.get("last_check", 0) or 0) < self.check_interval:
                    return None
            except (TypeError, ValueError):
                pass

        preferred = state.get("preferred_source")
        ordered = ([preferred] if preferred in self.manifest_urls else []) + [
            u for u in self.manifest_urls if u != preferred
        ]

        best = None   # (version_tuple, manifest, source)
        first_ok = None
        for source in ordered:
            try:
                manifest = self._fetch_manifest(source)
            except Exception as exc:
                self._log(f"[update] 更新源不可用: {source} ({exc})")
                continue
            if first_ok is None:
                first_ok = source
            ver = parse_version(str(manifest["version"]))
            if best is None or ver > best[0]:
                best = (ver, manifest, source)

        if best is None:
            self._log("[update] 所有更新源都不可用")
            return None

        ver, manifest, source = best
        is_newer = ver > parse_version(self.current_version)

        # 只有至少一个源成功才记时间；全部失败时下次启动会再试
        state["last_check"] = now
        state["preferred_source"] = source if is_newer else first_ok
        self._save_state(state)

        if not is_newer:
            return None

        min_version = manifest.get("min_version")
        if min_version and parse_version(self.current_version) < parse_version(str(min_version)):
            manifest["mandatory"] = True  # 当前版本太旧，必须更新
        manifest["source"] = source      # 记录来源，便于日志/排查
        self._manifest = manifest
        self._manifest_base = source     # 相对 url 按提供该 manifest 的源解析
        return manifest

    # ------------------------------------------------------------------ 下载
    def download(self, progress: Optional[Callable[[int, int], Optional[bool]]] = None) -> Path:
        """下载更新 zip 并校验 SHA256。

        progress(已下载字节, 总字节)：总字节未知时为 0；回调返回 False 表示取消下载。
        """
        m = self._manifest
        if not m:
            raise UpdateError("请先调用 check() 并确认有新版本")
        url = self._resolve(m["url"])
        version = str(m["version"])
        dl_dir = self.work_dir / "download"
        dl_dir.mkdir(parents=True, exist_ok=True)
        dest = dl_dir / f"{self.app_name}-{version}.zip"
        part = dest.with_suffix(".zip.part")
        expected = str(m.get("sha256") or "").strip().lower()

        stream, total = self._open_url(url, timeout=60)
        h = hashlib.sha256()
        done = 0
        try:
            with open(part, "wb") as f:
                while True:
                    chunk = stream.read(256 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if progress is not None and progress(done, total) is False:
                        raise UpdateCancelled("用户取消下载")
        except BaseException:
            try:
                part.unlink()
            except OSError:
                pass
            raise
        finally:
            try:
                stream.close()
            except Exception:
                pass

        if expected and h.hexdigest().lower() != expected:
            try:
                part.unlink()
            except OSError:
                pass
            raise UpdateError("更新包 SHA256 校验失败：文件不完整或已被篡改")

        part.replace(dest)
        self._zip_path = dest
        self._log(f"[update] 下载完成: {dest} ({done} 字节)")
        return dest

    # ------------------------------------------------------------------ 解压
    def extract(self) -> Path:
        """把更新 zip 解压到工作区 staging 目录，返回该目录。防 zip 路径穿越。"""
        if not self._zip_path:
            raise UpdateError("请先调用 download()")
        staging = self.work_dir / "staging"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        root = staging.resolve()
        try:
            with zipfile.ZipFile(self._zip_path) as zf:
                for info in zf.infolist():
                    target = (staging / info.filename).resolve()
                    if target != root and root not in target.parents:
                        raise UpdateError(f"压缩包包含非法路径: {info.filename}")
                zf.extractall(staging)
        except zipfile.BadZipFile as exc:
            raise UpdateError(f"更新包不是有效的 zip 文件: {exc}") from exc

        if not (staging / self.exe_name).is_file():
            raise UpdateError(f"更新包中缺少 {self.exe_name}，已中止更新")
        return staging

    # ------------------------------------------------------------------ 安装
    def install(self, staging: Path, *, restart: bool = True) -> Path:
        """生成并启动替换脚本。

        调用后主程序必须立刻退出（sys.exit(0) / os._exit(0)）：
        脚本会等本进程结束，把 staging 覆盖到安装目录（含删除旧版多余文件），
        然后重新启动 exe。restart=False 时只替换、不自动拉起。
        """
        if os.name != "nt":
            raise UpdateError("install() 仅支持 Windows")
        bat = self.work_dir / f"apply_update_{int(time.time())}.bat"
        _write_bat(bat, render_apply_bat(str(self.app_dir), str(staging), os.getpid(), self.exe_name, restart))

        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        # 用 bat.name + cwd 启动，避开 cmd /c 对带空格路径的引号解析问题
        subprocess.Popen(
            ["cmd.exe", "/c", bat.name],
            cwd=str(self.work_dir),
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._log(f"[update] 已启动替换脚本: {bat}")
        return bat

    def download_and_install(self, progress=None, *, restart: bool = True) -> Path:
        """下载 -> 校验 -> 解压 -> 启动替换脚本。返回后主程序必须立刻退出。"""
        self.download(progress)
        staging = self.extract()
        return self.install(staging, restart=restart)

    # ------------------------------------------------------------------ 清理
    def cleanup(self) -> None:
        """清理上一轮更新残留（建议每次启动时调用一次，开销很小）。"""
        shutil.rmtree(self.work_dir / "staging", ignore_errors=True)
        dl = self.work_dir / "download"
        if dl.is_dir():
            for p in dl.iterdir():
                try:
                    if p.is_file():
                        p.unlink()
                except OSError:
                    pass
