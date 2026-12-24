"""Windows exe 自动在线更新模块（纯标准库，无服务器方案）· v1.5.1。

流程：检查 -> 验签 -> 下载 -> SHA256 校验 -> 解压 -> 退出 -> 批处理脚本
（备份 -> 覆盖 -> 失败回滚 -> 写结果）-> 重新启动。无需后端服务。

安全默认值：
- 远程更新源只允许 https；
- manifest 默认必须带 Ed25519 签名并在客户端用内置公钥验签（allow_unsigned=True 仅供本地测试）；
- sha256 必填且必须是 64 位十六进制；
- version / app_name / exe_name 白名单校验，解压限制条目数、总大小，拒绝路径穿越与符号链接；
- 本地目录 / file:// / UNC / http 需要显式开启 allow_local_sources / allow_insecure_http。

更新拒绝策略（policy）：
- 默认 "balanced"：管理员/elevated 进程、受保护安装目录、抗回滚水位等易误伤项仅告警不阻断；
- "strict"：恢复 v1.4.7 的全部硬拒绝行为（安全敏感或企业管控场景推荐显式使用）；
- 也可传 UpdatePolicy 或规则字典按项配置（"block" / "warn" / "allow"）。

用法（主程序里）：
    from app_updater import AutoUpdater, UpdateError, UpdateCancelled

    updater = AutoUpdater(
        app_name="YourApp",
        current_version="1.2.0",
        manifest_urls=[
            "https://gitee.com/<owner>/<repo>/raw/main/update/latest.json",
            "https://github.com/<owner>/<repo>/releases/latest/download/latest.json",
        ],
        trusted_keys={"<key_id>": "<64位十六进制Ed25519公钥>"},
        log=print,
    )
    result = updater.consume_update_result()   # 上次替换结果（首次/升级后提示用）
    updater.cleanup()
    manifest = updater.check()                 # 有新版返回 dict，否则 None（不抛异常）
    if manifest:
        updater.download(progress=...)         # 返回 False 可取消
        updater.extract()
        updater.install()                      # 启动替换脚本后，主程序必须马上退出

依赖：仅 Python 标准库（3.10+），适用于 PyInstaller onefile 和 onedir。
"""
from __future__ import annotations

import atexit
import hashlib
import json
import locale
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

__version__ = "1.5.1"

__all__ = [
    "VERSION_RE",
    "AutoUpdater",
    "UpdateCancelled",
    "UpdateError",
    "UpdatePolicy",
    "resolve_policy",
    "UpdateSession",
    "APP_NAME_RE",
    "PLATFORM_RE",
    "__version__",
    "canonical_manifest_bytes",
    "ed25519_publickey",
    "ed25519_sign",
    "ed25519_verify",
    "parse_version",
    "public_key_id",
    "validate_exe_name",
    "validate_manifest_name",
    "manifest_channel",
    "is_stable_channel_manifest",
    "render_apply_bat",
]

VERSION_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *[f"COM{i}" for i in range(1, 10)],
    *[f"LPT{i}" for i in range(1, 10)],
}
# 应用名：拒绝 Windows 保留设备名、首尾空格/点、尾随横线；同时用于 work_dir 路径片段。
APP_NAME_RE = re.compile(
    r"^(?!(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$))"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9._-]{0,62}[A-Za-z0-9_])?)$",
    re.IGNORECASE,
)
_APP_RE = APP_NAME_RE
PLATFORM_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,31})$")
_MANIFEST_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.json$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IS_WINDOWS = os.name == "nt"
try:  # 可选加速：已安装 cryptography 时优先用 OpenSSL/Rust 实现，保持相同密钥/签名字节格式
    from cryptography.hazmat.primitives.asymmetric import ed25519 as _crypto_ed25519
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
except Exception:  # pragma: no cover - 未安装时走纯 Python
    _crypto_ed25519 = None
    Encoding = PublicFormat = None
_MAX_MANIFEST_BYTES = 1024 * 1024  # 1 MiB
_DEFAULT_MAX_EXTRACT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
_DEFAULT_MAX_EXTRACT_ENTRIES = 20000


_POLICY_MODES = ("block", "warn", "allow")
_POLICY_FIELDS = ("elevated_install", "protected_install_dir", "rollback_guard")
_POLICY_PRESETS = {
    "balanced": {"elevated_install": "warn", "protected_install_dir": "warn", "rollback_guard": "warn"},
    "strict": {"elevated_install": "block", "protected_install_dir": "block", "rollback_guard": "block"},
}


@dataclass(frozen=True)
class UpdatePolicy:
    """更新拒绝策略：每条规则取 block（拒绝）/ warn（放行并告警）/ allow（放行不告警）。"""

    elevated_install: str = "warn"
    protected_install_dir: str = "warn"
    rollback_guard: str = "warn"

    def __post_init__(self) -> None:
        for name in _POLICY_FIELDS:
            value = getattr(self, name)
            if not isinstance(value, str) or value.strip().lower() not in _POLICY_MODES:
                raise ValueError(
                    f"非法的策略模式 {name}={value!r}（允许值: {', '.join(_POLICY_MODES)}）"
                )
            object.__setattr__(self, name, value.strip().lower())


def resolve_policy(policy: UpdatePolicy | Mapping[str, str] | str | None = None) -> UpdatePolicy:
    """把 None / 预设名 / 部分字典 / UpdatePolicy 归一为 UpdatePolicy（默认 balanced）。"""
    if policy is None:
        policy = "balanced"
    if isinstance(policy, UpdatePolicy):
        return policy
    if isinstance(policy, str):
        key = policy.strip().lower()
        if key not in _POLICY_PRESETS:
            raise ValueError(
                f"非法的 policy 预设: {policy!r}（允许值: {', '.join(sorted(_POLICY_PRESETS))}）"
            )
        return UpdatePolicy(**_POLICY_PRESETS[key])
    if isinstance(policy, Mapping):
        bad = [str(k) for k in policy if k not in _POLICY_FIELDS]
        if bad:
            raise ValueError(
                f"非法的 policy 字段: {bad!r}（允许字段: {', '.join(_POLICY_FIELDS)}）"
            )
        merged: dict[str, str] = dict(_POLICY_PRESETS["balanced"])
        merged.update(policy)
        return UpdatePolicy(**merged)
    raise ValueError(
        f"非法的 policy 类型: {type(policy).__name__}（需要 'balanced' / 'strict' / 字典 / UpdatePolicy）"
    )


def _is_process_elevated() -> bool:
    """当前进程是否以管理员/elevated 令牌运行（仅 Windows 有实际判断）。"""
    if not _IS_WINDOWS:
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        # 无法确认提权状态时按 elevated 处理（fail-closed）：strict 下拒绝，balanced 下告警后继续
        return True


def _windows_system_root() -> Path:
    return Path(os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows")


def _system_cmd_exe() -> str:
    """始终使用绝对路径的系统 cmd.exe，避免 cwd 中的同名程序被优先执行。"""
    return str(_windows_system_root() / "System32" / "cmd.exe")


def _system32_dir() -> Path:
    return _windows_system_root() / "System32"


def _apply_cmdline(bat: Path | str) -> str:
    """构造传给 cmd.exe 的命令行（字符串，不走 list2cmdline）。

    用 /s + 双层引号：cmd 剥掉最外层引号后仍保留批处理路径两侧的引号，
    路径里的空格、&、() 等元字符不会被拆成额外命令；若传 list，list2cmdline 的
    \\" 转义不被 cmd.exe 识别，路径含 & 时会被截断。
    """
    return f'"{_system_cmd_exe()}" /d /s /c ""{bat}""'


class UpdateError(RuntimeError):
    """更新流程失败。"""


class UpdateCancelled(UpdateError):
    """下载被 progress 回调取消。"""


def parse_version(version: str) -> tuple:
    """按 SemVer 2.0 解析版本并返回可比较的元组（忽略 +build）。

    - 1.2.0-beta.1 < 1.2.0-beta.2 < 1.2.0（稳定版高于同版本预发布）
    - 预发布标识按段比较：数字段按数值，字母段按字典序，数字 < 字母
    - 非法版本抛 ValueError
    """
    text = str(version).strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    m = VERSION_RE.match(text)
    if not m:
        raise ValueError(f"非法的版本号: {version!r}")
    major, minor, patch = (int(m.group(i)) for i in (1, 2, 3))
    pre = m.group(4)
    if pre is None:
        # 无预发布标识的正式版大于同主版本的任意预发布版
        return (major, minor, patch, 1, ())
    tokens = []
    for token in pre.split("."):
        if token.isdigit():
            tokens.append((0, int(token)))
        else:
            tokens.append((1, token))
    return (major, minor, patch, 0, tuple(tokens))


def validate_exe_name(value: str, label: str = "exe_name") -> str:
    """校验 Windows exe 文件名，规则与 zip 条目校验保持一致（拒绝首尾空格/点、保留设备名）。"""
    if not isinstance(value, str):
        raise ValueError(f"非法的 {label}: {value!r}")
    text = value
    if not text or text != text.strip(" .") or not text.lower().endswith(".exe"):
        raise ValueError(f"非法的 {label}: {value!r}（必须是 .exe 且首尾无空格/点）")
    stem = text[:-4]
    if (not stem or stem != stem.rstrip(" .") or any(ch in stem for ch in '/\\:*?"<>|')
            or any(ord(ch) < 32 for ch in text)):
        raise ValueError(f"非法的 {label}: {value!r}")
    if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"非法的 {label}: {value!r}（Windows 保留设备名）")
    return text


def validate_manifest_name(value: str, label: str = "manifest_name") -> str:
    """校验 manifest 文件名：单一 .json 文件名，拒绝路径分隔符、保留设备名、尾随空格/点。"""
    if not isinstance(value, str):
        raise ValueError(f"非法的 {label}: {value!r}")
    text = value
    if (not text or text != text.strip() or not _MANIFEST_NAME_RE.match(text)
            or any(ord(ch) < 32 for ch in text)):
        raise ValueError(f"非法的 {label}: {value!r}（必须是单个 .json 文件名）")
    stem = text[:-5]
    if not stem or stem != stem.rstrip(" .") or stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        raise ValueError(f"非法的 {label}: {value!r}（Windows 保留名或尾随点/空格）")
    return text


def manifest_channel(manifest_name: str) -> str:
    """由 manifest 文件名（latest.json / latest-beta.json）推导所属通道（stable / beta）。"""
    text = str(manifest_name or "").strip()
    try:
        text = validate_manifest_name(text, "manifest_name")
    except ValueError:
        return "stable"
    lower = text.lower()
    if lower == "latest.json":
        return "stable"
    if lower.startswith("latest-") and lower.endswith(".json") and len(lower) > len("latest-.json"):
        return lower[len("latest-"):-len(".json")]
    return "stable"


def is_stable_channel_manifest(manifest_name: str) -> bool:
    """稳定通道清单：只有名为 latest.json（忽略大小写）的清单才按稳定通道过滤预发布 Release。"""
    return manifest_channel(manifest_name) == "stable"


# ---------------------------------------------------------------------------
# 纯 Python Ed25519（RFC 8032）签名 / 验签，零第三方依赖。
# 客户端只做验签；发布端 tools/make_release.py 复用同一实现做签名。
# ---------------------------------------------------------------------------
_Q = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _Q - 2, _Q)) % _Q
_I = pow(2, (_Q - 1) // 4, _Q)


def _ed_xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _Q - 2, _Q) % _Q
    x = pow(xx, (_Q + 3) // 8, _Q)
    if (x * x - xx) % _Q != 0:
        x = (x * _I) % _Q
    if (x * x - xx) % _Q != 0:
        raise ValueError("invalid Ed25519 point")
    if x % 2 != 0:
        x = _Q - x
    return x


_BY = (4 * pow(5, _Q - 2, _Q)) % _Q
_BX = _ed_xrecover(_BY)
_B = (_BX, _BY)  # 基点


def _ed_add(P: tuple, Q: tuple) -> tuple:
    x1, y1 = P
    x2, y2 = Q
    x1x2 = x1 * x2 % _Q
    y1y2 = y1 * y2 % _Q
    den1 = pow((1 + _D * x1x2 * y1y2) % _Q, _Q - 2, _Q)
    den2 = pow((1 - _D * x1x2 * y1y2) % _Q, _Q - 2, _Q)
    x3 = (x1 * y2 + x2 * y1) * den1 % _Q
    y3 = (y1y2 + x1x2) * den2 % _Q
    return (x3, y3)


def _ed_scalar_mult(P: tuple, e: int) -> tuple:
    R = (0, 1)
    Q = P
    while e > 0:
        if e & 1:
            R = _ed_add(R, Q)
        Q = _ed_add(Q, Q)
        e >>= 1
    return R


def _ed_encode(P: tuple) -> bytes:
    x, y = P
    val = (y % _Q) | ((x & 1) << 255)
    return val.to_bytes(32, "little")


def _ed_decode(s: bytes) -> tuple:
    if len(s) != 32:
        raise ValueError("invalid Ed25519 point length")
    val = int.from_bytes(s, "little")
    sign = val >> 255
    y = val & ((1 << 255) - 1)
    if y >= _Q:
        raise ValueError("invalid Ed25519 y coordinate")
    x = _ed_xrecover(y)
    if x == 0 and sign == 1:
        raise ValueError("invalid Ed25519 point encoding")
    if (x & 1) != sign:
        x = _Q - x
    return (x, y)


def _ed_clamp(h: bytes) -> int:
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a


def ed25519_publickey(seed: bytes) -> bytes:
    """由 32 字节私钥种子派生 32 字节公钥。"""
    if len(seed) != 32:
        raise ValueError("Ed25519 私钥种子必须是 32 字节")
    if _crypto_ed25519 is not None:
        try:
            return _crypto_ed25519.Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(
                Encoding.Raw, PublicFormat.Raw)
        except Exception:
            pass
    a = _ed_clamp(hashlib.sha512(seed).digest())
    return _ed_encode(_ed_scalar_mult(_B, a))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """用 32 字节私钥种子生成 64 字节签名（发布端使用）。"""
    if len(seed) != 32:
        raise ValueError("Ed25519 私钥种子必须是 32 字节")
    if _crypto_ed25519 is not None:
        try:
            return _crypto_ed25519.Ed25519PrivateKey.from_private_bytes(seed).sign(message)
        except Exception:
            pass
    h = hashlib.sha512(seed).digest()
    a = _ed_clamp(h)
    prefix = h[32:]
    pub = _ed_encode(_ed_scalar_mult(_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    R = _ed_encode(_ed_scalar_mult(_B, r))
    k = int.from_bytes(hashlib.sha512(R + pub + message).digest(), "little") % _L
    S = (r + k * a) % _L
    return R + S.to_bytes(32, "little")


def _ed_public_key_is_small_order(public_key: bytes) -> bool:
    """拒绝恒等点/阶 2/4/8 等低阶公钥，避免异常公钥导致非预期验签。"""
    try:
        point = _ed_decode(public_key)
        return _ed_encode(_ed_scalar_mult(point, 8)) == _ed_encode((0, 1))
    except Exception:
        return True


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """校验 Ed25519 签名；任何格式错误/校验失败都返回 False。"""
    try:
        if len(public_key) != 32 or len(signature) != 64:
            return False
        if _ed_public_key_is_small_order(public_key):
            return False
        if _crypto_ed25519 is not None:
            try:
                _crypto_ed25519.Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
                return True
            except Exception:
                return False
        S = int.from_bytes(signature[32:], "little")
        if S >= _L:
            return False
        A = _ed_decode(public_key)
        R = _ed_decode(signature[:32])
        k = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _L
        lhs = _ed_scalar_mult(_B, S)
        rhs = _ed_add(R, _ed_scalar_mult(A, k))
        return _ed_encode(lhs) == _ed_encode(rhs)
    except Exception:
        return False


def public_key_id(pubkey: bytes) -> str:
    """公钥短指纹（16 位十六进制），用于 manifest.key_id。"""
    return hashlib.sha256(pubkey).hexdigest()[:16]


def canonical_manifest_bytes(manifest: Mapping) -> bytes:
    """签名覆盖的规范化字节：除 signature / key_id / source 外的所有字段。"""
    payload = {k: v for k, v in dict(manifest).items() if k not in ("signature", "key_id", "source")}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------------------
# 替换脚本（批处理）
# 主程序退出后由 cmd 执行：等进程消失 -> 备份 -> robocopy 覆盖 -> 成功启动新版 /
# 失败回滚旧版 -> 写 update_result.txt -> 自删。模板只含 ASCII 与占位符。
# ---------------------------------------------------------------------------
_APPLY_BAT = r"""@echo off
setlocal
set "APPDIR={app_dir}"
set "STAGING={staging}"
set "BACKUP={backup}"
set "PID={pid}"
set "EXENAME={exe_name}"
set "AUTOSTART={autostart}"
set "LOG={log}"
set "RESULT={result}"
set "APPLOCK={apply_lock}"
set "FROMVER={from_version}"
set "TOVER={to_version}"

rem ---- mark this apply script active so cleanup() will not delete staging/download ----
> "%APPLOCK%" echo %PID%

rem ---- 1) wait until the old process has exited (max ~60s) ----
set "TRIES=0"
:wait
set "RUNNING="
for /f "tokens=2 delims=," %%a in ('tasklist /FI "PID eq %PID%" /NH /FO CSV 2^>nul') do (
  if "%%~a"=="%PID%" set "RUNNING=1"
)
if not defined RUNNING goto backup
set /a TRIES+=1
if %TRIES% GEQ {wait_rounds} goto wait_timeout
ping -n 2 127.0.0.1 >nul
goto wait

:backup
rem ---- 2) backup current install dir (unique backup dir; must succeed) ----
if exist "%BACKUP%" goto backup_failed
robocopy "%APPDIR%" "%BACKUP%" /E /COPY:DAT /R:1 /W:1 /NFL /NDL /NJH /NJS /NP /LOG+:"%LOG%"
if errorlevel 8 goto backup_failed

rem ---- 3) merge staging into app dir without /PURGE (preserve files not in package) ----
set "N=0"
:copy
robocopy "%STAGING%" "%APPDIR%" /E /IS /R:2 /W:1 /NFL /NDL /NJH /NJS /NP /LOG+:"%LOG%"
set "RC=%ERRORLEVEL%"
if %RC% LSS 8 if exist "%APPDIR%\%EXENAME%" goto ok
set /a N+=1
if %N% GEQ 10 goto rollback
ping -n 2 127.0.0.1 >nul
goto copy

:ok
set "STATUS=ok"
set "RRC="
set "SHOWBACKUP=1"
set "SHOWLOG=1"
goto write_result

:backup_failed
set "STATUS=backup_failed"
set "SHOWBACKUP=1"
set "SHOWLOG=1"
goto write_result

:wait_timeout
rem ---- the old process did not exit in time: abort safely, never touch the install dir ----
set "STATUS=wait_timeout"
set "RC=1"
set "SHOWBACKUP="
set "SHOWLOG="
goto write_result

:rollback
rem ---- 4) copy failed: restore exact pre-update state from backup (purge partial new files) ----
robocopy "%BACKUP%" "%APPDIR%" /E /PURGE /R:2 /W:1 /NFL /NDL /NJH /NJS /NP /LOG+:"%LOG%"
set "RRC=%ERRORLEVEL%"
set "SHOWBACKUP=1"
set "SHOWLOG=1"
if %RRC% LSS 8 (set "STATUS=rolled_back") else (set "STATUS=rollback_failed")
goto write_result

:write_result
rem 结果行不使用括号块；backup/log 用双引号包住，路径含 & ( ) 等 cmd 元字符也不会被解释
> "%RESULT%" echo status=%STATUS%
>> "%RESULT%" echo from=%FROMVER%
>> "%RESULT%" echo to=%TOVER%
>> "%RESULT%" echo rc=%RC%
if defined RRC >> "%RESULT%" echo rollback_rc=%RRC%
if defined SHOWBACKUP >> "%RESULT%" echo backup="%BACKUP%"
if defined SHOWLOG >> "%RESULT%" echo log="%LOG%"
>> "%RESULT%" echo time=%DATE% %TIME%
rem rollback_failed 时安装目录状态未知，禁止自动启动 exe；ok/backup_failed/rolled_back 才按 AUTOSTART 启动旧版或新版
rem /D "%APPDIR%"：cmd 本身在 System32 启动，重启的 exe 需要恢复以安装目录为工作目录
if /i "%STATUS%"=="ok" if /i "%AUTOSTART%"=="1" start "" /D "%APPDIR%" "%APPDIR%\%EXENAME%"
if /i "%STATUS%"=="backup_failed" if /i "%AUTOSTART%"=="1" start "" /D "%APPDIR%" "%APPDIR%\%EXENAME%"
if /i "%STATUS%"=="rolled_back" if /i "%AUTOSTART%"=="1" start "" /D "%APPDIR%" "%APPDIR%\%EXENAME%"
goto end

:end
del "%APPLOCK%" >nul 2>&1
(goto) 2>nul & del "%~f0"
"""


def _bat_escape(value: str) -> str:
    """批处理里 % 会被当成变量展开，路径中的 % 需要写成 %%。"""
    return str(value).replace("%", "%%")


def render_apply_bat(
    app_dir: str,
    staging: str,
    pid: int,
    exe_name: str,
    autostart: bool = True,
    *,
    backup: str = "",
    work_dir: str = "",
    log_path: str = "",
    lock_path: str = "",
    from_version: str = "",
    to_version: str = "",
    wait_seconds: int = 60,
) -> str:
    """生成替换脚本内容（CRLF 换行）。路径可含中文、空格；版本号严格校验。"""
    for label, value in (("from_version", from_version), ("to_version", to_version)):
        if value and not VERSION_RE.match(str(value)):
            raise ValueError(f"非法的 {label}: {value!r}")
    wait_rounds = int(wait_seconds)
    if wait_rounds < 1 or wait_rounds > 600:
        raise ValueError("wait_seconds 必须在 1..600 之间")
    work = work_dir or staging
    text = _APPLY_BAT.format(
        app_dir=_bat_escape(app_dir),
        staging=_bat_escape(staging),
        backup=_bat_escape(backup or str(Path(work) / "backup")),
        pid=int(pid),
        exe_name=_bat_escape(exe_name),
        autostart="1" if autostart else "0",
        log=_bat_escape(log_path or str(Path(work) / "apply.log")),
        result=_bat_escape(str(Path(work) / "update_result.txt")),
        apply_lock=_bat_escape(lock_path or str(Path(work) / "apply_update.lock")),
        from_version=_bat_escape(from_version),
        to_version=_bat_escape(to_version),
        wait_rounds=wait_rounds,
    )
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def _write_bat(path: Path, text: str) -> None:
    """按系统 ANSI 代码页写 .bat（中文系统=GBK）；UTF-8 编码时在首行后补 chcp 65001。"""
    enc = locale.getpreferredencoding(False) or "utf-8"
    try:
        data = text.encode(enc)
    except (UnicodeEncodeError, LookupError):
        enc = "utf-8"
    # Python UTF-8 模式或 UTF-8 系统区域下首选编码就是 UTF-8；cmd 默认仍按 OEM 代码页解析，
    # 不切到 65001 会把中文等非 ASCII 路径读成乱码，必须在 @echo off 后显式 chcp。
    if enc.lower().replace("_", "-") in ("utf-8", "utf8") and "chcp 65001" not in text:
        text = text.replace("@echo off\r\n", "@echo off\r\nchcp 65001 >nul\r\n", 1)
        data = text.encode("utf-8")
    path.write_bytes(data)


def _redact(url: str) -> str:
    """日志 / 状态里脱敏 URL：去掉 userinfo、query、fragment，只留 scheme+host+path。"""
    try:
        sp = urllib.parse.urlsplit(str(url))
    except Exception:
        return "<invalid-url>"
    if sp.scheme.lower() in ("http", "https"):
        host = sp.hostname or ""
        if ":" in host:
            host = f"[{host}]"  # IPv6 字面量必须保留方括号
        if sp.port:
            host += f":{sp.port}"
        return urllib.parse.urlunsplit((sp.scheme, host, sp.path, "", ""))
    if sp.scheme.lower() == "file":
        return "file://" + sp.path
    return str(url)


def _safe_token(value: str, kind: str = "value") -> str:
    """校验文件路径片段（app_name / exe_name 等）不含目录分隔符与 ..。"""
    value = str(value)
    if not value or value in (".", "..") or any(ch in value for ch in '/\\:*?"<>|\0'):
        raise ValueError(f"非法的 {kind}: {value!r}")
    return value


def _normalize_error(exc: BaseException, context: str) -> UpdateError:
    if isinstance(exc, UpdateError):
        return exc
    return UpdateError(f"{context}: {exc}")


def _validate_zip_member_name(raw: str) -> str:
    """按 Windows 落盘语义校验 zip 条目名；返回规范化的 POSIX 相对路径。"""
    name = str(raw).replace("\\", "/")
    if not name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise UpdateError(f"压缩包包含非法路径: {raw}")
    body = name.rstrip("/")
    if not body:
        raise UpdateError(f"压缩包包含非法路径: {raw}")
    if len(body) > 240:
        raise UpdateError(f"压缩包条目路径过长（>{240} 字符）: {raw[:80]}...")
    for seg in body.split("/"):
        if not seg or seg in (".", ".."):
            raise UpdateError(f"压缩包包含非法路径: {raw}")
        if seg != seg.strip() or seg.endswith("."):
            raise UpdateError(f"压缩包条目名含前导/尾随空格或尾随点: {raw}")
        if any(ch in seg for ch in '*?"<>|') or ":" in seg or any(ord(ch) < 32 for ch in seg):
            raise UpdateError(f"压缩包条目名含非法字符: {raw}")
        if seg.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
            raise UpdateError(f"压缩包条目使用了 Windows 保留设备名: {raw}")
    return body


class _PolicyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """跟随 3xx 时逐跳重新执行协议策略，拒绝 https→http 与非 http(s) 目标。"""

    def __init__(self, validator) -> None:
        super().__init__()
        self._validator = validator

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        scheme = urllib.parse.urlsplit(str(newurl)).scheme.lower()
        if scheme not in ("http", "https"):
            raise UpdateError(f"拒绝重定向到不允许的协议: {scheme or '未知'}")
        self._validator(str(newurl), base_url=req.full_url)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# ---------------------------------------------------------------------------
# 单实例锁（防止两个客户端同时下载/替换）
# ---------------------------------------------------------------------------
_held_locks: list = []


class _InstanceLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    def acquire(self) -> _InstanceLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")
        try:
            fh.seek(0)
            if fh.tell() == 0 and fh.seek(0, os.SEEK_END) == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise UpdateError("已有另一个更新进程在运行，请稍后再试") from exc
        self._fh = fh
        _held_locks.append(self)
        return self

    def release(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        try:
            _held_locks.remove(self)
        except ValueError:
            pass

    def __enter__(self) -> _InstanceLock:
        return self.acquire()

    def __exit__(self, *exc) -> None:
        self.release()


@atexit.register
def _release_all_locks() -> None:
    for lock in list(_held_locks):
        lock.release()


def _parse_utc_timestamp(value, label: str) -> float:
    """解析带时区的 ISO8601 时间戳为 Unix 秒；要求 UTC/带偏移，避免本地时区歧义。"""
    from datetime import datetime
    if not isinstance(value, str) or not value.strip():
        raise UpdateError(f"manifest 的 {label} 不合法")
    text = value.strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise UpdateError(f"manifest 的 {label} 不是合法 ISO8601: {value!r}") from exc
    if dt.tzinfo is None:
        raise UpdateError(f"manifest 的 {label} 必须带 UTC 时区（如 2026-12-21T00:00:00Z）")
    return dt.timestamp()


class UpdateSession:
    """一次更新流程的持锁上下文：check → download → extract → install 期间不让 cleanup 删除中间产物。

    用法：
        with updater.session() as s:
            if s.check():
                s.download()
                s.extract()
                s.install()   # 启动批处理后主程序应立刻退出（持锁保留到进程退出）

    持锁期间调用 updater.download()/extract() 会复用同一把实例锁，不会自锁失败。
    """

    def __init__(self, updater: "AutoUpdater") -> None:
        self._updater = updater
        self._locked = False
        self._keep_lock = False

    def __enter__(self) -> "UpdateSession":
        self._updater._acquire_instance_lock()
        self._locked = True
        return self

    def keep_lock_after_install(self) -> "UpdateSession":
        """显式要求在离开 with 后继续持有实例锁（install 成功启动 bat 后自动调用）。"""
        self._updater._acquire_instance_lock()
        self._keep_lock = True
        return self

    def __exit__(self, *exc) -> None:
        if self._locked:
            self._locked = False
            if not self._keep_lock:
                self._updater._release_instance_lock()

    def check(self, *, force: bool = False) -> dict | None:
        return self._updater.check(force=force)

    def download(self, progress=None) -> Path:
        return self._updater.download(progress)

    def extract(self) -> Path:
        return self._updater.extract()

    def install(self, staging: Path | None = None, *, restart: bool = True) -> Path:
        target = Path(staging) if staging is not None else (self._updater.work_dir / "staging")
        result = self._updater.install(target, restart=restart)
        self.keep_lock_after_install()
        return result


class AutoUpdater:
    def __init__(
        self,
        app_name: str,
        current_version: str,
        manifest_url: str | None = None,
        *,
        manifest_urls: Sequence[str] | None = None,
        exe_name: str | None = None,
        check_interval: int = 24 * 3600,
        timeout: int = 15,
        log: Callable[[str], None] | None = None,
        trusted_keys: Mapping[str, str] | None = None,
        allow_unsigned: bool = False,
        allow_insecure_http: bool = False,
        allow_local_sources: bool = False,
        source_timeout: float = 5.0,
        check_budget: float = 8.0,
        failure_backoff: int = 600,
        allow_rollback: bool | None = None,
        channel: str = "stable",
        max_manifest_size: int = _MAX_MANIFEST_BYTES,
        max_download_size: int = _DEFAULT_MAX_EXTRACT_BYTES,
        max_extract_size: int = _DEFAULT_MAX_EXTRACT_BYTES,
        max_extract_entries: int = _DEFAULT_MAX_EXTRACT_ENTRIES,
        exe_verifier: Callable[[Path], None] | None = None,
        backup_keep_count: int = 3,
        allow_elevated_install: bool | None = None,
        policy: UpdatePolicy | Mapping[str, str] | str | None = "balanced",
    ) -> None:
        resolved_policy = resolve_policy(policy)
        if allow_elevated_install is not None:
            resolved_policy = replace(
                resolved_policy,
                elevated_install="allow" if bool(allow_elevated_install) else "block",
            )
        if allow_rollback is not None:
            resolved_policy = replace(
                resolved_policy,
                rollback_guard="allow" if bool(allow_rollback) else "block",
            )
        self._policy = resolved_policy
        self._policy_warnings: list[str] = []
        self.app_name = str(app_name)
        if not _APP_RE.match(self.app_name):
            raise ValueError(
                f"非法的 app_name: {app_name!r}（仅允许字母数字与 ._-，1-64 位，且不能是 Windows 保留名或尾随 ./-）"
            )
        channel_text = str(channel if channel is not None else "stable").strip()
        if (not channel_text or not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$", channel_text)
                or channel_text != channel_text.rstrip(" .-")
                or channel_text.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES):
            raise ValueError(f"非法的 channel: {channel!r}（仅允许字母数字与 ._-，1-32 位）")
        self.channel = channel_text
        self.current_version = str(current_version).strip()
        if not VERSION_RE.match(self.current_version):
            raise ValueError(f"非法的 current_version: {current_version!r}")
        self._version_tuple = parse_version(self.current_version)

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
        self.source_timeout = source_timeout
        self.check_budget = check_budget
        self.failure_backoff = max(0, int(failure_backoff))
        if isinstance(backup_keep_count, bool):
            raise ValueError("backup_keep_count 必须为 1..50 的整数")
        try:
            keep = int(backup_keep_count)
        except (TypeError, ValueError) as exc:
            raise ValueError("backup_keep_count 必须为 1..50 的整数") from exc
        if keep < 1 or keep > 50:
            raise ValueError("backup_keep_count 必须为 1..50 的整数")
        self.backup_keep_count = keep
        self.max_manifest_size = max_manifest_size
        self.max_download_size = max(0, int(max_download_size or 0)) or _DEFAULT_MAX_EXTRACT_BYTES
        self.max_extract_size = max_extract_size
        self.max_extract_entries = max_extract_entries
        self._log = log or (lambda _msg: None)

        # 信任链配置：默认必须提供公钥；未签名仅允许显式 allow_unsigned=True（本地测试）
        self.trusted_keys = {}
        for raw_k, raw_v in (trusted_keys or {}).items():
            k = str(raw_k).strip()
            v = str(raw_v).strip().lower()
            if not re.fullmatch(r"[0-9a-f]{16}", k):
                raise ValueError(f"非法的 trusted_keys key_id: {raw_k!r}（需要 16 位小写十六进制）")
            if not re.fullmatch(r"[0-9a-f]{64}", v):
                raise ValueError(f"非法的 trusted_keys 公钥: {k}（需要 64 位十六进制 Ed25519 公钥）")
            pub = bytes.fromhex(v)
            if public_key_id(pub) != k:
                raise ValueError(f"trusted_keys key_id 与公钥不匹配: key_id={k}, 实际={public_key_id(pub)}")
            if _ed_public_key_is_small_order(pub):
                raise ValueError(f"trusted_keys 公钥无效或属于低阶小群: {k}")
            self.trusted_keys[k] = v
        self.allow_unsigned = bool(allow_unsigned)
        if not self.trusted_keys and not self.allow_unsigned:
            raise ValueError(
                "必须配置 trusted_keys（Ed25519 公钥映射）或在本地测试时显式传入 allow_unsigned=True"
            )
        self.allow_insecure_http = bool(allow_insecure_http)
        self.allow_local_sources = bool(allow_local_sources)
        for item in self.manifest_urls:
            try:
                self._validate_url_policy(item)
            except UpdateError as exc:
                raise ValueError(f"非法的 manifest_url {item!r}: {exc}") from exc
        self.exe_verifier = exe_verifier

        # 打包后 sys.executable 就是 exe 自身的绝对路径（onefile / onedir 都一样）
        self.exe_path = Path(sys.executable).resolve()
        self.app_dir = self.exe_path.parent
        raw_exe_name = exe_name or self.exe_path.name
        try:
            self.exe_name = validate_exe_name(raw_exe_name, "exe_name")
        except ValueError as exc:
            if exe_name is None and not getattr(sys, "frozen", False):
                raise ValueError(
                    f"{exc}；非 frozen 环境请显式传入 exe_name='YourApp.exe'"
                ) from exc
            raise

        local = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or tempfile.gettempdir()
        # 不做 strip("_")：MyApp 与 MyApp_ 必须映射到不同工作目录，避免共享 state/水位/锁
        self._safe_name = "".join(c if (c.isalnum() or c in "-_.") else "_" for c in self.app_name) or "app"
        # 通道隔离：入口统一 lower() 归一；stable 保持旧目录兼容，其他通道独立 work_dir 与 state
        self.channel = str(self.channel).strip().lower()
        if self.channel == "stable":
            work_leaf = self._safe_name
        else:
            work_leaf = f"{self._safe_name}-{self.channel}"
        self.work_dir = Path(local) / "AppUpdater" / work_leaf
        self.state_file = self.work_dir / "state.json"
        self.backup_dir = self.work_dir / "backup"
        self.result_file = self.work_dir / "update_result.txt"
        self.log_file = self.work_dir / "apply.log"
        self.lock_file = self.work_dir / "instance.lock"

        self._manifest: dict | None = None
        self._zip_path: Path | None = None
        self._lock = threading.RLock()
        self._instance_lock: _InstanceLock | None = None
        self._last_check_status: dict = {"status": "not_checked"}

    # ------------------------------------------------------------------ 策略与基础
    @property
    def policy(self) -> UpdatePolicy:
        return self._policy

    @property
    def last_check_status(self) -> dict:
        """最近一次 check() 状态副本；始终附带当前策略告警（含 download/install 阶段）。"""
        with self._lock:
            status = dict(self._last_check_status)
            if self._policy_warnings:
                status["policy_warnings"] = list(self._policy_warnings)
            return status

    @last_check_status.setter
    def last_check_status(self, value: dict) -> None:
        with self._lock:
            self._last_check_status = dict(value)

    @property
    def allow_elevated_install(self) -> bool:
        """兼容 v1.4.7 属性：block 视为 False，warn/allow 视为 True；赋值映射为 allow/block。"""
        return self._policy.elevated_install != "block"

    @allow_elevated_install.setter
    def allow_elevated_install(self, value: bool) -> None:
        self._policy = replace(self._policy, elevated_install="allow" if bool(value) else "block")

    @property
    def allow_rollback(self) -> bool:
        """兼容 v1.4.7 属性：block 视为 False，warn/allow 视为 True；赋值映射为 allow/block。"""
        return self._policy.rollback_guard != "block"

    @allow_rollback.setter
    def allow_rollback(self, value: bool) -> None:
        self._policy = replace(self._policy, rollback_guard="allow" if bool(value) else "block")

    def _warn_policy(self, rule: str, message: str) -> None:
        line = f"[policy][warn] {rule}: {message}"
        self._policy_warnings.append(line)
        self._emit(line)

    def _set_check_status(self, status: dict) -> None:
        self.last_check_status = status

    def get_policy_warnings(self) -> list[str]:
        with self._lock:
            return list(self._policy_warnings)

    def _emit(self, msg: str) -> None:
        """日志回调隔离：回调自身抛异常不影响更新流程。"""
        try:
            self._log(msg)
        except Exception:
            pass

    def _validate_url_policy(self, url: str, base_url: str | None = None) -> None:
        text = str(url).strip()
        # Windows 盘符路径 C:\... / D:/...：urlsplit 会把盘符当成 scheme（c / d），必须按本地路径处理
        is_windows_drive = len(text) > 1 and text[1] == ":" and text[0].isalpha()
        scheme = urllib.parse.urlsplit(text).scheme.lower()
        if not is_windows_drive:
            if scheme == "https":
                return
            if scheme == "http":
                if not self.allow_insecure_http:
                    raise UpdateError("只允许 https 更新源（本地自测请显式 allow_insecure_http=True）")
                if base_url and urllib.parse.urlsplit(base_url).scheme.lower() == "https":
                    raise UpdateError("拒绝从 https manifest 降级到 http 地址")
                return
            if scheme and scheme != "file":
                raise UpdateError(f"不支持的更新源协议: {scheme}（只允许 https）")
        # 本地路径 / file:// / UNC / Windows 盘符
        if not self.allow_local_sources:
            raise UpdateError("不允许本地/文件更新源（内网或自测请显式 allow_local_sources=True）")

    def _resolve(self, url: str, *, for_manifest: bool = False) -> str:
        """把 latest.json 里的 url 解析为完整地址并做协议策略校验。"""
        url = str(url).strip()
        if not url:
            raise UpdateError("manifest 缺少 url")
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        is_abs = scheme in ("http", "https", "file") or url.startswith("\\\\") or (
            len(url) > 1 and url[1] == ":"
        )
        base = self._manifest_base or self.manifest_url
        base_scheme = urllib.parse.urlsplit(base).scheme.lower()
        if is_abs:
            resolved = url
        elif base_scheme in ("http", "https", "file"):
            resolved = urllib.parse.urljoin(base, url)
        else:
            base_dir = Path(base).expanduser().resolve().parent
            candidate = (base_dir / url).resolve()
            if candidate != base_dir and base_dir not in candidate.parents:
                raise UpdateError(f"相对 url 越出了本地更新源目录: {url}")
            resolved = str(candidate)
        self._validate_url_policy(resolved, base_url=None if for_manifest else base)
        return resolved

    def _open_url(self, url: str, timeout: float | None = None):
        """打开更新源，返回 (二进制流, 总字节数或 0)。支持 https / http / file / UNC / 本地路径。"""
        scheme = urllib.parse.urlsplit(url).scheme.lower()
        if scheme in ("http", "https"):
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": f"{self.app_name}/{self.current_version} app_updater/{__version__}",
                    "Cache-Control": "no-cache",
                    "Pragma": "no-cache",
                    "Accept-Encoding": "identity",
                },
            )
            opener = urllib.request.build_opener(_PolicyRedirectHandler(self._validate_url_policy))
            try:
                resp = opener.open(req, timeout=timeout or self.timeout)
            except urllib.error.HTTPError as exc:
                if 300 <= exc.code < 400:
                    raise UpdateError(f"拒绝重定向: {exc}") from exc
                raise
            try:
                total = int(resp.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                total = 0
            return resp, total
        if scheme == "file":
            sp = urllib.parse.urlsplit(url)
            local = urllib.request.unquote(sp.path)
            if sp.netloc and sp.netloc.lower() != "localhost":
                local = "//" + sp.netloc + local
            local = urllib.request.url2pathname(local)
        else:  # Windows 盘符 C:\... / UNC \\server\share\... / 普通本地路径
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
            state = dict(state)
            state["schema_version"] = 1
            state["channel"] = self.channel
            self.work_dir.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_name(f".state.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
            os.replace(tmp, self.state_file)
        except OSError:
            try:
                tmp.unlink()
            except Exception:
                pass

    # ------------------------------------------------------------------ 校验 / 验签
    def _verify_signature(self, manifest: dict) -> None:
        sig = manifest.get("signature")
        kid = manifest.get("key_id")
        if not sig and not kid:
            if self.allow_unsigned:
                self._emit("[update] 警告: 使用未签名 manifest（allow_unsigned=True，仅限测试）")
                return
            raise UpdateError("manifest 未签名（缺少 signature / key_id）")
        if not isinstance(sig, str) or not isinstance(kid, str) or not sig or not kid:
            raise UpdateError("manifest 的 signature / key_id 不合法")
        if not self.trusted_keys:
            raise UpdateError("未配置 trusted_keys，无法验证 manifest 签名")
        pub_hex = self.trusted_keys.get(kid)
        if not pub_hex:
            raise UpdateError(f"未知的签名 key_id: {kid}")
        try:
            pub = bytes.fromhex(pub_hex)
            signature = bytes.fromhex(sig)
        except ValueError as exc:
            raise UpdateError("签名或公钥不是合法的十六进制") from exc
        if not ed25519_verify(pub, canonical_manifest_bytes(manifest), signature):
            raise UpdateError("manifest 签名校验失败（内容被篡改或签名不匹配）")

    @staticmethod
    def _validate_manifest(manifest: dict) -> None:
        if not isinstance(manifest, dict):
            raise UpdateError("latest.json 格式不正确")
        version = manifest.get("version")
        if not isinstance(version, str) or not VERSION_RE.match(version.strip()):
            raise UpdateError(f"manifest version 不合法: {version!r}")
        manifest["version"] = version.strip()
        url = manifest.get("url")
        if not isinstance(url, str) or not url.strip():
            raise UpdateError("manifest 缺少 url")
        sha = manifest.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.match(sha.strip().lower()):
            raise UpdateError("manifest 缺少合法的 sha256（必须是 64 位十六进制）")
        manifest["sha256"] = sha.strip().lower()
        if "size" in manifest and manifest["size"] is not None:
            if not isinstance(manifest["size"], int) or isinstance(manifest["size"], bool) or manifest["size"] < 0:
                raise UpdateError("manifest 的 size 不合法")
        if "exe" in manifest and manifest["exe"] is not None:
            exe = manifest["exe"]
            if not isinstance(exe, str):
                raise UpdateError("manifest 的 exe 不合法")
            try:
                validate_exe_name(exe, "manifest.exe")
            except ValueError as exc:
                raise UpdateError(str(exc)) from exc
        if "min_version" in manifest and manifest["min_version"] is not None:
            mv = manifest["min_version"]
            if not isinstance(mv, str) or not VERSION_RE.match(mv.strip()):
                raise UpdateError(f"manifest 的 min_version 不合法: {mv!r}")
        if "notes" in manifest and manifest["notes"] is not None and not isinstance(manifest["notes"], str):
            raise UpdateError("manifest 的 notes 不合法")
        if "mandatory" in manifest and manifest["mandatory"] is not None and not isinstance(manifest["mandatory"], bool):
            raise UpdateError("manifest 的 mandatory 不合法")
        for field in ("published_at", "expires"):
            if field in manifest and manifest[field] is not None:
                ts = _parse_utc_timestamp(manifest[field], field)
                if field == "expires" and ts <= time.time():
                    raise UpdateError(f"manifest 已过期（expires={manifest[field]}），拒绝使用")

    # ------------------------------------------------------------------ 检查
    def _fetch_manifest(self, source: str) -> dict:
        self._validate_url_policy(source)
        try:
            stream, _ = self._open_url(source, timeout=self.source_timeout)
        except Exception as exc:
            raise _normalize_error(exc, "无法连接更新源") from exc
        try:
            raw = stream.read(self.max_manifest_size + 1)
        except Exception as exc:
            raise _normalize_error(exc, "读取 manifest 失败") from exc
        finally:
            try:
                stream.close()
            except Exception:
                pass
        if len(raw) > self.max_manifest_size:
            raise UpdateError(f"manifest 超过大小上限（{self.max_manifest_size} 字节）")
        try:
            manifest = json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:
            raise UpdateError(f"manifest 不是合法 JSON: {exc}") from exc
        if not isinstance(manifest, dict):
            raise UpdateError("latest.json 格式不正确")
        # 先对原始字段验签，再做归一化/校验；避免大写 sha256 或带空白的 version 破坏签名
        self._verify_signature(manifest)
        self._validate_manifest(manifest)
        m_exe = manifest.get("exe")
        if isinstance(m_exe, str) and m_exe and m_exe.lower() != self.exe_name.lower():
            raise UpdateError(
                f"发布包 exe 名已变更（manifest.exe={m_exe!r}，当前={self.exe_name!r}），无法自更新，请重新安装"
            )
        return manifest

    def _probe_source(self, source: str):
        try:
            manifest = self._fetch_manifest(source)
            return manifest, None
        except Exception as exc:
            return None, str(exc)

    def check(self, *, force: bool = False) -> dict | None:
        """并发检查全部更新源，取已返回结果中版本最高者。不抛异常。

        - 按配置顺序并发探测（上次成功的源优先调度），单源超时 source_timeout，总预算 check_budget；
        - 任一源失败（断网/超时/404/签名校验失败/格式错误）只记脱敏日志并跳过；
        - 全部源都失败：返回 None 且不更新节流时间；
        - 成功则原子写入 last_check 与 preferred_index（不落任何 URL / query 凭据）。
        """
        with self._lock:
            # 任何一次 check 都不应让“上一次成功但尚未重新确认”的旧 manifest 残留：
            # 非更新结果（节流/退避/全部失败/无新版本）统一清空，download() 必须基于本次确认的 manifest
            self._manifest = None
            self._policy_warnings = []
            state = self._load_state()
            now = time.time()
            if not force:
                try:
                    last = float(state.get("last_check", 0) or 0)
                except (TypeError, ValueError):
                    last = 0.0
                delta = now - last
                # 只有 0 <= delta < interval 才节流；时间回拨（delta < 0）时重新检查而不是长期跳过
                if 0 <= delta < self.check_interval:
                    self._set_check_status({"status": "throttled", "at": now, "current": self.current_version,
                                            "reason": f"距上次检查不足 {self.check_interval}s"})
                    return None
                try:
                    failed_at = float(state.get("last_failure", 0) or 0)
                except (TypeError, ValueError):
                    failed_at = 0.0
                fail_delta = now - failed_at
                if self.failure_backoff and 0 <= fail_delta < self.failure_backoff:
                    # 同一次退避窗口只提示一次，避免 UI 高频轮询刷日志
                    if state.get("backoff_logged") != failed_at:
                        remain = max(0, int(self.failure_backoff - fail_delta))
                        self._emit(
                            f"[update] 距上次检查失败不足 {max(1, (remain + 59) // 60)} 分钟，已跳过"
                            f"（failure_backoff={self.failure_backoff}s，force=True 可立即重试）"
                        )
                        state["backoff_logged"] = failed_at
                        self._save_state(state)
                    self._set_check_status({"status": "backoff", "at": now, "current": self.current_version,
                                            "reason": "上次检查失败，处于退避窗口"})
                    return None

            pref = state.get("preferred_index")
            order = list(range(len(self.manifest_urls)))
            if isinstance(pref, int) and not isinstance(pref, bool) and 0 <= pref < len(order):
                order.remove(pref)
                order.insert(0, pref)

            # 用守护线程探测，避免 DNS 阻塞时解释器退出被 concurrent.futures 的 atexit join 卡住
            results_q: queue.Queue = queue.Queue()
            workers = []

            def _worker(i: int, src: str) -> None:
                results_q.put(self._probe_source(src) + (i,))

            for idx in order:
                t = threading.Thread(target=_worker, args=(idx, self.manifest_urls[idx]), daemon=True,
                                     name=f"update-probe-{idx}")
                t.start()
                workers.append(t)
            deadline = time.monotonic() + max(0.0, float(self.check_budget))
            probed: dict[int, tuple] = {}
            while len(probed) < len(order):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    manifest, err, idx = results_q.get(timeout=remaining)
                except queue.Empty:
                    break
                probed[idx] = (manifest, err)

            best_idx = None
            best = None          # (version_tuple, manifest)
            first_ok_idx = None
            # 抗回滚硬基线 = 上次成功安装并消费结果的版本 / published_at；highest_seen_* 仅做告警，绝不用于硬拒绝
            # （否则用户只是看到过更高版本但未安装时，之后永远收不到较低的正常更新）
            installed_base = None
            try:
                if state.get("installed_version"):
                    installed_base = parse_version(str(state["installed_version"]))
            except Exception:
                installed_base = None
            try:
                installed_pub = float(state.get("installed_published_at") or 0) or None
            except (TypeError, ValueError):
                installed_pub = None
            try:
                highest_seen = parse_version(str(state.get("highest_seen_version") or ""))
            except Exception:
                highest_seen = None
            try:
                seen_pub = float(state.get("highest_seen_published_at") or state.get("highest_published_at") or 0) or None
            except (TypeError, ValueError):
                seen_pub = None
            rejected_rollback = 0
            guard_mode = self.policy.rollback_guard
            for idx in order:  # 按探测顺序（而非完成顺序）处理，结果确定
                source = self.manifest_urls[idx]
                if idx in probed:
                    manifest, err = probed[idx]
                else:
                    manifest, err = None, "探测超时"
                if err is not None:
                    self._emit(f"[update] 更新源不可用: {_redact(source)} ({err})")
                    continue
                ver = parse_version(manifest["version"])
                if installed_base is not None and ver < installed_base:
                    if guard_mode == "block":
                        rejected_rollback += 1
                        self._emit(
                            f"[update] 拒绝疑似回滚 manifest: {_redact(source)} version={manifest['version']} "
                            f"< 已安装版本 installed_version={state.get('installed_version')}"
                            "（人工应急可设 allow_rollback=True，或 reset_rollback_state()）"
                        )
                        continue
                    if guard_mode == "warn":
                        self._warn_policy(
                            "rollback_guard",
                            f"接受疑似回滚候选 manifest：version={manifest['version']}，"
                            f"已安装水位={state.get('installed_version') or '-'}（按当前策略继续）",
                        )
                pub_raw = manifest.get("published_at")
                if pub_raw and installed_pub and guard_mode != "allow":
                    try:
                        pub_ts = _parse_utc_timestamp(pub_raw, "published_at")
                    except UpdateError:
                        pub_ts = None
                    if pub_ts is not None and pub_ts < installed_pub:
                        if guard_mode == "block":
                            rejected_rollback += 1
                            self._emit(
                                f"[update] 拒绝 published_at 回退的 manifest: {_redact(source)} {pub_raw} "
                                f"< 已安装 published_at={state.get('installed_published_at')}（allow_rollback=True 可放行）"
                            )
                            continue
                        if guard_mode == "warn":
                            self._warn_policy(
                                "rollback_guard",
                                f"接受 published_at 回退候选 manifest：{pub_raw} "
                                f"< 已安装 published_at={state.get('installed_published_at')}（按当前策略继续）",
                            )
                if pub_raw and seen_pub and guard_mode != "allow":
                    try:
                        pub_ts = _parse_utc_timestamp(pub_raw, "published_at")
                        if pub_ts is not None and pub_ts < seen_pub:
                            self._emit(
                                f"[update] 提示: {_redact(source)} published_at={pub_raw} 早于曾见过的最高发布时间，"
                                "仅提示不阻断（未安装更高版本，不影响本次更新）"
                            )
                    except UpdateError:
                        pass
                if first_ok_idx is None:
                    first_ok_idx = idx
                if best is None or ver > best[0]:
                    best = (ver, manifest)
                    best_idx = idx

            if best is None or best_idx is None:
                if rejected_rollback:
                    self._set_check_status({"status": "rollback_blocked", "at": now,
                                            "current": self.current_version,
                                            "reason": "所有可用 manifest 均被抗回滚拒绝"})
                    self._emit("[update] 所有可用 manifest 均被抗回滚拒绝，未更新（如需放行请显式 allow_rollback=True 或 reset_rollback_state）")
                    self._save_state(state)
                    return None
                self._emit("[update] 所有更新源都不可用")
                state["last_failure"] = now
                state.pop("backoff_logged", None)
                self._save_state(state)
                self._set_check_status({"status": "failed", "at": now, "current": self.current_version,
                                        "reason": "所有更新源都不可用"})
                return None

            ver, manifest = best
            is_newer = ver > self._version_tuple
            source = self.manifest_urls[best_idx]

            state["last_check"] = now
            state["preferred_index"] = best_idx if is_newer else first_ok_idx
            state.pop("last_failure", None)
            state.pop("backoff_logged", None)
            # 清理旧版遗留的完整 URL 状态字段，避免泄露签名 query
            state.pop("preferred_source", None)
            # 仅记录“曾见过”的最高版本/最高发布时间，用于告警；真正的抗回滚硬水位只在 consume_update_result(ok) 推进
            if highest_seen is None or ver > highest_seen:
                state["highest_seen_version"] = manifest["version"]
            pub_raw = manifest.get("published_at")
            if pub_raw:
                try:
                    pub_ts = _parse_utc_timestamp(pub_raw, "published_at")
                    if seen_pub is None or pub_ts > seen_pub:
                        state["highest_seen_published_at"] = pub_ts
                except UpdateError:
                    pass
            # 当前版本已达到上次安装目标，清理防循环标记，避免日后手动回退被误判
            last_install = state.get("last_install")
            last_to = last_install.get("to") if isinstance(last_install, dict) else None
            if isinstance(last_to, str):
                try:
                    if self._version_tuple >= parse_version(last_to):
                        state.pop("last_install", None)
                        last_to = None
                except Exception:
                    pass
            self._save_state(state)

            if not is_newer:
                self._set_check_status({"status": "up_to_date", "at": now, "current": self.current_version,
                                        "latest": manifest["version"]})
                return None

            # 防循环兜底：上次已成功替换到目标版本，但当前进程仍自报旧版本 -> 拒绝再次安装
            if isinstance(last_to, str) and last_to == manifest["version"] and self.current_version != last_to:
                self._emit(
                    f"[update] 版本 {last_to} 上次安装成功但未生效（当前仍为 {self.current_version}），"
                    "已停止自动更新。请重新安装应用，或编辑状态文件 "
                    f"{self.state_file} 中的 last_install / installed_version 字段后重试（注意确认实际安装目录与版本）"
                )
                self._set_check_status({"status": "install_not_effective", "at": now,
                                        "current": self.current_version, "latest": manifest["version"],
                                        "reason": "上次安装成功但当前进程版本未变化"})
                return None

            min_version = manifest.get("min_version")
            if min_version and self._version_tuple < parse_version(str(min_version)):
                manifest["mandatory"] = True  # 当前版本太旧，必须更新
            manifest["source"] = _redact(source)
            self._manifest = manifest
            self._manifest_base = source  # 相对 url 按提供该 manifest 的源解析
            self._set_check_status({"status": "update", "at": now, "current": self.current_version,
                                    "latest": manifest["version"], "source": _redact(source)})
            return manifest

    # ------------------------------------------------------------------ 下载
    def _download(self, progress: Callable[[int, int], bool | None] | None = None) -> Path:
        m = self._manifest
        if not m:
            raise UpdateError("请先调用 check() 并确认有新版本")
        version = str(m.get("version") or "")
        if not VERSION_RE.match(version):
            raise UpdateError(f"版本号不合法: {version!r}")
        # 下载前再次校验：check() 与 download() 之间可能已过了一段时间，manifest 可能过期/低于当前版本
        ver_tuple = parse_version(version)
        state = self._load_state()
        installed_version = state.get("installed_version")
        baseline = self._version_tuple
        try:
            if installed_version and parse_version(str(installed_version)) > baseline:
                baseline = parse_version(str(installed_version))
        except Exception:
            pass
        if ver_tuple <= self._version_tuple:
            raise UpdateError(f"目标版本 {version} 不高于当前版本 {self.current_version}，拒绝下载")
        guard_mode = self.policy.rollback_guard
        if ver_tuple < baseline:
            if guard_mode == "block":
                raise UpdateError(
                    f"目标版本 {version} 低于已安装/当前水位 {baseline}，拒绝疑似回滚下载（人工应急可设 allow_rollback=True）"
                )
            if guard_mode == "warn":
                self._warn_policy(
                    "rollback_guard",
                    f"目标版本 {version} 低于已安装水位 {installed_version or baseline}，"
                    "按当前策略继续下载（复核阶段）",
                )
        if m.get("expires") is not None:
            exp_ts = _parse_utc_timestamp(m["expires"], "expires")
            if exp_ts <= time.time():
                raise UpdateError(f"manifest 已过期（expires={m['expires']}），拒绝下载")
        pub_raw = m.get("published_at")
        if pub_raw and guard_mode != "allow":
            try:
                installed_pub = float(state.get("installed_published_at") or 0) or None
            except (TypeError, ValueError):
                installed_pub = None
            pub_ts = _parse_utc_timestamp(pub_raw, "published_at")
            if installed_pub and pub_ts < installed_pub:
                if guard_mode == "block":
                    raise UpdateError("manifest 的 published_at 早于已安装版本发布时间，拒绝疑似回滚下载")
                self._warn_policy(
                    "rollback_guard",
                    f"manifest 的 published_at 早于已安装版本发布时间（{pub_raw} < "
                    f"{state.get('installed_published_at')}），按当前策略继续下载（复核阶段）",
                )
        sha = m.get("sha256")
        if not isinstance(sha, str) or not _SHA256_RE.match(sha.strip().lower()):
            raise UpdateError("manifest 缺少合法的 sha256，拒绝下载")
        expected = sha.strip().lower()
        size_val = m.get("size")
        expected_size = (size_val if isinstance(size_val, int) and not isinstance(size_val, bool) and size_val >= 0 else None)
        if expected_size is not None:
            if expected_size > self.max_download_size:
                raise UpdateError(f"manifest.size={expected_size} 超过下载大小上限 {self.max_download_size}")
            if expected_size > self.max_extract_size:
                raise UpdateError(f"manifest.size={expected_size} 超过解压大小上限 {self.max_extract_size}")
        download_cap = expected_size if expected_size is not None else self.max_download_size

        url = self._resolve(m["url"])
        dl_dir = self.work_dir / "download"
        dl_dir.mkdir(parents=True, exist_ok=True)
        dl_root = dl_dir.resolve()
        dest = (dl_dir / f"{self._safe_name}-{version}.zip").resolve()
        if dest.parent != dl_root:
            raise UpdateError("下载目标路径越出了下载目录")
        part = (dl_dir / f"{self._safe_name}-{version}-{os.getpid()}-{uuid.uuid4().hex[:8]}.zip.part")

        if expected_size is not None:
            try:
                free = shutil.disk_usage(dl_dir).free
            except OSError:
                free = 0
            if free and free < expected_size * 3 + 100 * 1024 * 1024:
                raise UpdateError("磁盘空间不足，无法下载更新包")

        try:
            stream, total = self._open_url(url, timeout=max(self.timeout, 60))
        except Exception as exc:
            raise _normalize_error(exc, "打开更新包下载地址失败") from exc

        h = hashlib.sha256()
        done = 0
        try:
            if expected_size is not None and total and total != expected_size:
                raise UpdateError("更新包大小与 manifest.size 不一致")
            if total and total > download_cap:
                raise UpdateError(f"更新包 Content-Length={total} 超过下载大小上限 {download_cap}")
            with open(part, "wb") as f:
                while True:
                    try:
                        chunk = stream.read(256 * 1024)
                    except Exception as exc:
                        raise _normalize_error(exc, "下载更新包失败") from exc
                    if not chunk:
                        break
                    f.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if done > download_cap:
                        if expected_size is not None:
                            raise UpdateError("下载内容超过 manifest.size")
                        raise UpdateError(f"下载内容超过大小上限 {self.max_download_size} 字节（manifest 缺少 size 字段）")
                    if progress is not None:
                        try:
                            if progress(done, total) is False:
                                raise UpdateCancelled("用户取消下载")
                        except UpdateCancelled:
                            raise
                        except Exception:
                            pass  # 进度回调异常不影响下载
            if expected_size is not None and done != expected_size:
                raise UpdateError("更新包实际大小与 manifest.size 不一致")
            if h.hexdigest().lower() != expected:
                raise UpdateError("更新包 SHA256 校验失败：文件不完整或已被篡改")
            part.replace(dest)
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

        self._zip_path = dest
        self._emit(f"[update] 下载完成: {dest.name} ({done} 字节)")
        return dest

    def download(self, progress: Callable[[int, int], bool | None] | None = None) -> Path:
        """下载更新 zip，强制校验 manifest.sha256（以及 size，若提供）。"""
        with self._lock:
            own = self._instance_lock is None
            if own:
                self._acquire_instance_lock()
            try:
                result = self._download(progress)
            except BaseException:
                if own:
                    self._release_instance_lock()
                raise
            if own:
                self._release_instance_lock()
            return result

    # ------------------------------------------------------------------ 解压
    def _extract(self) -> Path:
        if not self._zip_path:
            raise UpdateError("请先调用 download()")
        staging = self.work_dir / "staging"
        shutil.rmtree(staging, ignore_errors=True)
        staging.mkdir(parents=True, exist_ok=True)
        root = staging.resolve()
        total = 0
        entries = []
        seen = set()
        try:
            with zipfile.ZipFile(self._zip_path) as zf:
                infos = zf.infolist()
                if len(infos) > self.max_extract_entries:
                    raise UpdateError(f"更新包条目数超过上限（{self.max_extract_entries}）")
                for info in infos:
                    raw = info.filename
                    name = _validate_zip_member_name(raw)
                    is_dir = info.is_dir() or raw.replace("\\", "/").endswith("/")
                    if info.flag_bits & 0x1:
                        raise UpdateError(f"压缩包包含加密条目: {info.filename}")
                    mode = (info.external_attr >> 16) & 0xFFFF
                    if mode and stat.S_ISLNK(mode):
                        raise UpdateError(f"压缩包包含符号链接: {info.filename}")
                    ftype = stat.S_IFMT(mode)
                    if ftype and ftype not in (stat.S_IFREG, stat.S_IFDIR):
                        raise UpdateError(f"压缩包包含非常规文件: {info.filename}")
                    key = unicodedata.normalize("NFC", name).casefold()
                    if key in seen:
                        raise UpdateError(f"压缩包包含重复条目: {info.filename}")
                    seen.add(key)
                    target = (staging / name).resolve()
                    if target != root and root not in target.parents:
                        raise UpdateError(f"压缩包包含非法路径: {info.filename}")
                    total += max(int(info.file_size or 0), 0)
                    if total > self.max_extract_size:
                        raise UpdateError("更新包解压后总大小超过上限")
                    entries.append((info, name, is_dir))
                written = 0
                extracted_files = 0
                for info, name, is_dir in entries:
                    target = (staging / name).resolve()
                    if is_dir:
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(target, "wb") as dst:
                        while True:
                            chunk = src.read(256 * 1024)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > self.max_extract_size:
                                raise UpdateError("更新包解压后总大小超过上限")
                            dst.write(chunk)
                    if not target.is_file():
                        raise UpdateError(f"解压后缺少文件: {info.filename}")
                    extracted_files += 1
            expected_files = sum(1 for _info, _name, is_dir in entries if not is_dir)
            if extracted_files != expected_files:
                raise UpdateError("解压文件数量与压缩包条目不一致")
        except zipfile.BadZipFile as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise UpdateError(f"更新包不是有效的 zip 文件: {exc}") from exc
        except UpdateError:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except Exception as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise _normalize_error(exc, "解压更新包失败") from exc

        exe = staging / self.exe_name
        if not exe.is_file():
            shutil.rmtree(staging, ignore_errors=True)
            raise UpdateError(f"更新包中缺少 {self.exe_name}，已中止更新")
        if self.exe_verifier is not None:
            try:
                self.exe_verifier(exe)
            except Exception as exc:
                shutil.rmtree(staging, ignore_errors=True)
                raise _normalize_error(exc, "更新包 exe 校验失败") from exc
        return staging

    def extract(self) -> Path:
        """把更新 zip 解压到 staging 并做安全校验。"""
        with self._lock:
            own = self._instance_lock is None
            if own:
                self._acquire_instance_lock()
            try:
                result = self._extract()
            except BaseException:
                if own:
                    self._release_instance_lock()
                raise
            if own:
                self._release_instance_lock()
            return result

    # ------------------------------------------------------------------ 安装
    def _protected_backup_paths(self) -> list[Path]:
        """返回必须保留的备份路径：install_halt 记录与未消费 update_result.txt 引用的备份。"""
        protected: list[Path] = []
        state = self._load_state()
        halt = state.get("install_halt")
        if isinstance(halt, dict):
            res = halt.get("result")
            if isinstance(res, dict) and res.get("backup"):
                protected.append(Path(str(res["backup"])))
        try:
            for line in self.result_file.read_text("utf-8", errors="replace").splitlines():
                if line.startswith("backup="):
                    val = line.split("=", 1)[1].strip()
                    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                        val = val[1:-1]
                    if val:
                        protected.append(Path(val))
                    break
        except OSError:
            pass
        return protected

    def _iter_backup_dirs(self) -> list[Path]:
        """列出 backup 根下受管备份目录（不跟随符号链接），按新到旧排序。"""
        if not self.backup_dir.is_dir():
            return []
        found: list[tuple[int, str, Path]] = []
        try:
            for p in self.backup_dir.iterdir():
                try:
                    if p.is_symlink() or not p.is_dir():
                        continue
                    found.append((p.stat().st_mtime_ns, p.name, p))
                except OSError:
                    continue
        except OSError:
            return []
        found.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [p for _, _, p in found]

    def _prune_backups(self, keep: int | None = None, protect: Sequence[Path | str] | None = None) -> list[Path]:
        """只清理超出保留份数的旧备份目录；保护 install_halt/未消费结果/本轮备份。"""
        keep_n = self.backup_keep_count if keep is None else int(keep)
        if keep_n < 1:
            keep_n = 1
        protected: set[Path] = set()
        for raw in list(protect or []) + self._protected_backup_paths():
            if not raw:
                continue
            try:
                protected.add(Path(str(raw)).resolve())
            except Exception:
                continue
        dirs = self._iter_backup_dirs()
        keep_set: set[Path] = set(protected)
        for p in dirs[:keep_n]:
            try:
                keep_set.add(p.resolve())
            except Exception:
                continue
        removed: list[Path] = []
        for p in dirs:
            try:
                if p.resolve() in keep_set:
                    continue
                shutil.rmtree(p, ignore_errors=True)
                removed.append(p)
            except OSError:
                continue
        try:
            if self.backup_dir.is_dir() and not any(self.backup_dir.iterdir()):
                self.backup_dir.rmdir()  # 仅当目录为空时删除
        except OSError:
            pass
        return removed

    def _active_apply_locks(self, max_age: float = 24 * 3600) -> list[Path]:
        """返回 work_dir 中 24h 内仍活动的 apply_update_*.lock（bat 替换脚本运行标记）。"""
        active: list[Path] = []
        cutoff = time.time() - max_age
        try:
            if not self.work_dir.is_dir():
                return active
            for lp in sorted(self.work_dir.glob("apply_update_*.lock")):
                try:
                    if lp.is_file() and lp.stat().st_mtime >= cutoff:
                        active.append(lp)
                except OSError:
                    continue
        except Exception:
            return []
        return active

    def _check_install_preconditions(self, staging: Path) -> None:
        active_locks = self._active_apply_locks()
        if active_locks:
            raise UpdateError(
                "已有更新正在安装（检测到 apply_update 锁），请等待其结束或重启程序后再试"
                f"（{active_locks[0].name}）"
            )
        state = self._load_state()
        halt = state.get("install_halt")
        if isinstance(halt, dict) and halt.get("status") == "rollback_failed":
            raise UpdateError(
                "上次更新回滚失败，安装目录状态未知；已持久化暂停新更新（install_halt）。"
                f"请人工检查并恢复安装目录后调用 AutoUpdater(...).clear_install_halt() 解除"
                f"（状态文件 {self.state_file}，残留结果文件 {self.result_file}）"
            )
        if self.result_file.is_file():
            try:
                prev = self.result_file.read_text("utf-8", errors="replace")
            except OSError:
                prev = ""
            for line in prev.splitlines():
                if line.strip().replace(" ", "") == "status=rollback_failed":
                    raise UpdateError(
                        "上次更新回滚失败，安装目录状态未知；已暂停新更新。"
                        f"请人工检查并恢复后调用 clear_install_halt()（或处理 {self.result_file}）再重试"
                    )
        if not getattr(sys, "frozen", False):
            raise UpdateError("install() 仅支持 PyInstaller 打包后的 frozen exe；开发态 python 运行禁止覆盖环境")
        if _is_process_elevated():
            elevated_mode = self.policy.elevated_install
            if elevated_mode == "block":
                raise UpdateError(
                    "检测到当前进程以管理员权限运行，拒绝执行自更新（更新工作目录位于用户可写目录，"
                    "存在本地提权/脚本劫持风险）；请以普通用户运行，或仅在自行确保工作目录 ACL 仅当前用户可写时"
                    "显式传入 allow_elevated_install=True"
                )
            if elevated_mode == "warn":
                self._warn_policy(
                    "elevated_install",
                    "当前进程以管理员权限运行，按当前策略继续自更新（存在本地提权/脚本劫持风险；"
                    "policy=strict 可恢复拒绝）",
                )
        staging_resolved = staging.resolve()
        staging_root = (self.work_dir / "staging").resolve()
        if staging_resolved != staging_root and staging_root not in staging_resolved.parents:
            raise UpdateError(
                f"staging 目录必须是 {staging_root} 或其子目录（拒绝 work_dir/download/backup 等其他路径）"
            )
        if not staging.is_dir():
            raise UpdateError(f"staging 目录不存在: {staging}")
        if not (staging / self.exe_name).is_file():
            raise UpdateError(f"staging 中缺少 {self.exe_name}")
        app_dir = self.app_dir
        app_norm = os.path.normcase(str(app_dir.resolve()))
        for env_name in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "SystemRoot"):
            base = os.environ.get(env_name)
            if not base:
                continue
            base_norm = os.path.normcase(str(Path(base).resolve()))
            if app_norm == base_norm or app_norm.startswith(base_norm + os.sep):
                protected_mode = self.policy.protected_install_dir
                if protected_mode == "block":
                    raise UpdateError(
                        f"安装目录 {app_dir} 位于受保护目录 {base}，无法自更新；请安装到 %LOCALAPPDATA%\\Programs\\<App>"
                    )
                if protected_mode == "warn":
                    self._warn_policy(
                        "protected_install_dir",
                        f"安装目录 {app_dir} 位于受保护目录 {base}，按当前策略继续，"
                        "后续由可写性及磁盘检查决定",
                    )
                break
        # 可写性实测：提前失败，避免退出主程序后才发现
        try:
            fd, probe = tempfile.mkstemp(prefix=".update_write_test_", dir=str(app_dir))
            os.close(fd)
            os.unlink(probe)
        except OSError as exc:
            raise UpdateError(f"安装目录不可写: {app_dir}（{exc}）") from exc
        # 备份 + 覆盖需要约 2 倍 staging 空间
        need = 0
        try:
            for p in staging.rglob("*"):
                if p.is_file():
                    need += p.stat().st_size
        except OSError:
            need = 0
        try:
            free = shutil.disk_usage(app_dir).free
        except OSError:
            free = 0
        if free and need and free < need * 2 + 100 * 1024 * 1024:
            raise UpdateError("安装目录所在磁盘空间不足，无法备份并替换")

    def _acquire_instance_lock(self) -> _InstanceLock:
        if self._instance_lock is None:
            self._instance_lock = _InstanceLock(self.lock_file).acquire()
        return self._instance_lock

    def _release_instance_lock(self) -> None:
        lock = self._instance_lock
        self._instance_lock = None
        if lock is not None:
            lock.release()

    def _install(self, staging: Path, *, restart: bool = True) -> Path:
        if not _IS_WINDOWS:
            raise UpdateError("install() 仅支持 Windows")
        had_lock = self._instance_lock is not None
        self._acquire_instance_lock()
        try:
            self._check_install_preconditions(staging)
            manifest = self._manifest
            if not isinstance(manifest, dict) or not manifest.get("version"):
                raise UpdateError("缺少已确认的 manifest，请先调用 check() 并确认有新版本")
            version = str(manifest.get("version") or "")
            ver_tuple = parse_version(version)
            if ver_tuple <= self._version_tuple:
                raise UpdateError(f"目标版本 {version} 不高于当前版本 {self.current_version}，拒绝安装")
            state = self._load_state()
            if manifest.get("expires") is not None:
                exp_ts = _parse_utc_timestamp(manifest["expires"], "expires")
                if exp_ts <= time.time():
                    raise UpdateError(f"manifest 已过期（expires={manifest['expires']}），拒绝安装")
            guard_mode = self.policy.rollback_guard
            if guard_mode != "allow":
                installed_version = state.get("installed_version")
                if installed_version:
                    try:
                        below_watermark = ver_tuple < parse_version(str(installed_version))
                    except Exception:
                        below_watermark = False
                    if below_watermark:
                        if guard_mode == "block":
                            raise UpdateError(
                                f"目标版本 {version} 低于已安装水位 {installed_version}，拒绝疑似回滚安装"
                            )
                        if guard_mode == "warn":
                            self._warn_policy(
                                "rollback_guard",
                                f"目标版本 {version} 低于已安装水位 {installed_version}，"
                                "按当前策略继续安装（复核阶段）",
                            )
                try:
                    installed_pub = float(state.get("installed_published_at") or 0) or None
                except (TypeError, ValueError):
                    installed_pub = None
                if manifest.get("published_at") and installed_pub:
                    pub_ts = _parse_utc_timestamp(manifest["published_at"], "published_at")
                    if pub_ts < installed_pub:
                        if guard_mode == "block":
                            raise UpdateError("manifest 的 published_at 早于已安装版本发布时间，拒绝疑似回滚安装")
                        if guard_mode == "warn":
                            self._warn_policy(
                                "rollback_guard",
                                f"manifest 的 published_at 早于已安装版本发布时间（{manifest.get('published_at')} < "
                                f"{state.get('installed_published_at')}），按当前策略继续安装（复核阶段）",
                            )
            self.work_dir.mkdir(parents=True, exist_ok=True)
            stamp = f"{int(time.time())}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
            bat = self.work_dir / f"apply_update_{stamp}.bat"
            log_path = self.work_dir / f"apply_update_{stamp}.log"
            lock_path = self.work_dir / f"apply_update_{stamp}.lock"
            # 原子创建活动锁（O_CREAT|O_EXCL）：与并发 install() 竞争时只有一个能成功，
            # 避免“检查旧锁”与“写入自己的锁”之间被另一个实例插入导致并发 robocopy/回滚。
            try:
                fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError as exc:
                raise UpdateError("已有更新正在安装（apply_update 锁已存在），请等待其结束或重启程序后再试") from exc
            except OSError as exc:
                raise UpdateError(f"无法创建安装活动锁 {lock_path}: {exc}") from exc
            try:
                os.write(fd, f"pid={os.getpid()}\nstarted_at={time.time():.0f}\n".encode("ascii"))
            finally:
                os.close(fd)
            from_safe = self.current_version.replace("/", "_")
            backup_path = self.backup_dir / f"{from_safe}-{stamp}"
            try:
                _write_bat(
                    bat,
                    render_apply_bat(
                        str(self.app_dir),
                        str(staging),
                        os.getpid(),
                        self.exe_name,
                        restart,
                        backup=str(backup_path),
                        work_dir=str(self.work_dir),
                        log_path=str(log_path),
                        lock_path=str(lock_path),
                        from_version=self.current_version,
                        to_version=version,
                    ),
                )

                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
                # 不提前消费/删除上一轮 update_result.txt 与 backup：
                # 新脚本成功写入结果时会覆盖结果文件；若脚本启动失败，仍保留上次结果给主程序展示。
                # 使用绝对路径系统 cmd.exe，并在 System32 下运行，避免用户可写工作目录中的同名 exe/脚本劫持；
                # 批处理路径用 /s + 双层引号传参，兼容用户名目录含空格 / & / () 的情况
                subprocess.Popen(
                    _apply_cmdline(bat),
                    cwd=str(_system32_dir()),
                    creationflags=flags,
                    close_fds=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except BaseException:
                try:
                    lock_path.unlink()
                except OSError:
                    pass
                raise
            self._emit(f"[update] 已启动替换脚本: {bat.name}")
            # 记录待消费安装；只有 consume_update_result() 返回 status=ok 时才推进抗回滚硬水位
            try:
                state = self._load_state()
                state["pending_install"] = {
                    "from": self.current_version,
                    "to": version,
                    "published_at": manifest.get("published_at") or "",
                    "bat": bat.name,
                    "at": time.time(),
                }
                self._save_state(state)
            except Exception:
                pass
            return bat
        except BaseException:
            # 仅当本次调用自己拿到的锁才在失败时释放；UpdateSession/外层已持锁时保持会话锁，由 __exit__ 释放
            if not had_lock:
                self._release_instance_lock()
            raise

    def install(self, staging: Path | None = None, *, restart: bool = True) -> Path:
        """生成并启动事务式替换脚本（备份 -> 覆盖 -> 失败回滚 -> 写结果）。

        staging 可用参数传入（例如分开调用 download / extract 的返回值）；
        调用后主程序必须立刻退出（sys.exit(0) / os._exit(0)），脚本才会开始替换。
        """
        with self._lock:
            target = Path(staging) if staging is not None else (self.work_dir / "staging")
            return self._install(target, restart=restart)

    def session(self) -> UpdateSession:
        """返回一次更新流程的持锁上下文（check/download/extract/install）。"""
        return UpdateSession(self)

    def download_and_install(self, progress=None, *, restart: bool = True) -> Path:
        """下载 -> 校验 -> 解压 -> 启动替换脚本。返回后主程序必须立刻退出。

        全程只获取一次实例锁；任何失败路径都会释放锁，成功启动替换脚本后持有到进程退出。
        """
        with self._lock:
            self._acquire_instance_lock()
            try:
                self._download(progress)
                staging = self._extract()
                return self._install(staging, restart=restart)
            except BaseException:
                self._release_instance_lock()
                raise

    # ------------------------------------------------------------------ 结果 / 清理
    def consume_update_result(self) -> dict | None:
        """读取并消费上一轮替换结果（status=ok / backup_failed / rolled_back / rollback_failed / wait_timeout）。

        - 成功：保留最近 backup_keep_count 份备份并清理更旧备份，删除结果文件，返回 dict；
        - 失败：保留 backup 供人工恢复，返回 dict（含 status/rc/rollback_rc）供 UI 提示。
        """
        tmp = self.result_file.with_name(f".result.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            os.replace(self.result_file, tmp)
        except OSError:
            return None
        try:
            try:
                raw = tmp.read_text("utf-8", errors="replace")
            except OSError:
                return None
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass
        result = {}
        for line in raw.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                key = k.strip()
                val = v.strip()
                if key in ("backup", "log") and len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                    val = val[1:-1]
                result[key] = val
        if not result:
            return None
        for key in ("from", "to"):
            if key in result and not VERSION_RE.match(result[key]):
                result.pop(key, None)
        status = result.get("status", "")
        if status == "ok":
            backup_raw = result.get("backup")
            # 不删除本轮成功备份：保留最近 backup_keep_count 份，供人工回滚/恢复；只清理更旧备份
            self._prune_backups(self.backup_keep_count, protect=[backup_raw] if backup_raw else None)
            if "to" in result:
                with self._lock:
                    state = self._load_state()
                    now = time.time()
                    state["last_install"] = {"from": result.get("from", ""), "to": result["to"], "at": now}
                    # 抗回滚硬水位只在成功安装并消费结果时推进；允许应急回滚到较低版本时不降低已有水位
                    try:
                        new_ver = parse_version(result["to"])
                    except Exception:
                        new_ver = None
                    prev_ver = None
                    try:
                        if state.get("installed_version"):
                            prev_ver = parse_version(str(state["installed_version"]))
                    except Exception:
                        prev_ver = None
                    if new_ver is not None and (prev_ver is None or new_ver > prev_ver):
                        state["installed_version"] = result["to"]
                    pending = state.get("pending_install") if isinstance(state.get("pending_install"), dict) else {}
                    pub_raw = pending.get("published_at") if pending else ""
                    if pub_raw:
                        try:
                            pub_ts = _parse_utc_timestamp(pub_raw, "published_at")
                            old_pub = float(state.get("installed_published_at") or 0) or 0
                            if pub_ts > old_pub:
                                state["installed_published_at"] = pub_ts
                        except Exception:
                            pass
                    state.pop("pending_install", None)
                    self._save_state(state)
        elif status == "rollback_failed":
            # 持久化暂停标志：即使结果文件被误删/程序重启，也绝不允许后续更新自动启动 exe
            with self._lock:
                state = self._load_state()
                state["install_halt"] = {
                    "status": "rollback_failed",
                    "at": time.time(),
                    "result": {k: v for k, v in result.items() if k in ("from", "to", "rc", "rollback_rc", "backup", "log")},
                }
                self._save_state(state)
        result["ok"] = status == "ok"
        return result

    def clear_install_halt(self) -> bool:
        """人工确认安装目录已恢复后，解除 rollback_failed 持久化暂停并清理残留结果文件。"""
        cleared = False
        with self._lock:
            state = self._load_state()
            if "install_halt" in state:
                state.pop("install_halt", None)
                self._save_state(state)
                cleared = True
        try:
            if self.result_file.exists():
                txt = self.result_file.read_text("utf-8", errors="replace")
                if any(line.strip().replace(" ", "") == "status=rollback_failed" for line in txt.splitlines()):
                    self.result_file.unlink()
                    cleared = True
        except OSError:
            pass
        return cleared

    def reset_rollback_state(self) -> dict:
        """人工应急重置抗回滚水位（仅清除状态字段，不删除 last_install 防循环标记）。"""
        removed = {}
        with self._lock:
            state = self._load_state()
            for key in ("installed_version", "installed_published_at", "highest_seen_version",
                        "highest_seen_published_at", "highest_published_at"):
                if key in state:
                    removed[key] = state.pop(key)
            if removed:
                self._save_state(state)
        return removed

    def get_last_check_status(self) -> dict:
        """返回最近一次 check() 的结构化状态副本（策略告警非空时附 policy_warnings）。"""
        return self.last_check_status

    def cleanup(self) -> None:
        """清理上一轮更新残留（建议每次启动时调用一次，整体容错不抛异常）。

        先非阻塞获取实例锁：若另一个更新实例正在运行则跳过，避免删除它正在使用的
        download/*.part 或 staging。
        """
        if self._instance_lock is not None:
            self._emit("[update] 更新流程进行中，跳过 cleanup")
            return
        try:
            lock = _InstanceLock(self.lock_file).acquire()
        except UpdateError:
            self._emit("[update] 另一个更新实例正在运行，跳过 cleanup")
            return
        try:
            # 批处理启动后会写 apply_update_<stamp>.lock；24h 内存在活动锁时说明安装脚本正在运行，不能删 staging/download/备份
            apply_active = bool(self._active_apply_locks())
            if apply_active:
                self._emit("[update] 检测到正在运行的替换脚本锁，跳过清理 staging/download")
            else:
                try:
                    shutil.rmtree(self.work_dir / "staging", ignore_errors=True)
                except Exception:
                    pass
                dl = self.work_dir / "download"
                try:
                    if dl.is_dir():
                        for p in dl.iterdir():
                            try:
                                if p.is_file():
                                    p.unlink()
                            except OSError:
                                pass
                except Exception:
                    pass
            # 清理超过 24h 的遗留替换脚本 / 日志；日志最多保留最近 10 份
            try:
                cutoff = time.time() - 24 * 3600
                if self.work_dir.is_dir():
                    for pattern in ("apply_update_*.bat", "apply_update_*.log", "apply_update_*.lock",
                                    "apply.log", "apply.log.*"):
                        for p in self.work_dir.glob(pattern):
                            try:
                                if p.is_file() and p.stat().st_mtime < cutoff:
                                    p.unlink()
                            except OSError:
                                pass
                    logs = [p for p in self.work_dir.glob("apply*.log") if p.is_file()]
                    logs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                    for old_log in logs[10:]:
                        try:
                            old_log.unlink()
                        except OSError:
                            pass
                if not apply_active:
                    removed = self._prune_backups(self.backup_keep_count)
                    if removed:
                        self._emit(f"[update] 已清理 {len(removed)} 份过期备份，保留最近 {self.backup_keep_count} 份")
            except Exception:
                pass
        finally:
            lock.release()
        # 单个实例锁文件保留在 work_dir（运行时锁由操作系统维护）
