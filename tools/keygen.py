#!/usr/bin/env python3
"""生成 Ed25519 更新签名密钥（零依赖，纯标准库）。

用法：
  python tools/keygen.py --out keys/update_private.key

产物：
  - keys/update_private.key：64 位十六进制私钥种子（务必保密，不进仓库、不进客户端；
    仅放离线发布机或 CI Secret；文件权限尽量设为仅本人可读写）
  - 终端打印 key_id 与公钥，把公钥配置到客户端的 trusted_keys = {"<key_id>": "<公钥>"}
"""
from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "updater") not in sys.path:
    sys.path.insert(0, str(_ROOT / "updater"))
from app_updater import ed25519_publickey, public_key_id


def _ensure_utf8_stdio() -> None:
    """避免 Windows 非 UTF-8 控制台/CI 打印中文时 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def restrict_key_permissions(path: Path) -> bool:
    """尽力限制私钥文件仅当前用户可读写：POSIX 用 chmod 0600，Windows 用 icacls 收紧 ACL。"""
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
            return True
        except OSError:
            return False
    user = os.environ.get("USERNAME") or getpass.getuser()
    if not user:
        return False
    try:
        proc = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10, check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _secure_or_warn(path: Path, label: str) -> bool:
    ok = restrict_key_permissions(path)
    if not ok:
        print(f"[warn] 无法自动收紧{label}权限: {path}；请手动设置为仅当前用户可读写")
    return ok


def main(argv: list | None = None) -> int:
    _ensure_utf8_stdio()
    ap = argparse.ArgumentParser(description="生成 Ed25519 更新签名密钥")
    ap.add_argument("--out", default="keys/update_private.key", help="私钥种子输出文件")
    ap.add_argument("--force", action="store_true", help="覆盖已存在的私钥文件")
    args = ap.parse_args(argv)

    out = Path(args.out)
    if out.exists() and not args.force:
        raise SystemExit(f"私钥文件已存在: {out}（如确需覆盖请加 --force；覆盖后旧公钥签名的 manifest 将无法被新客户端验证）")
    seed = os.urandom(32)
    pub = ed25519_publickey(seed)
    kid = public_key_id(pub)
    out.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if out.exists():
        import time as _time
        backup = out.with_name(out.name + ".bak." + _time.strftime("%Y%m%d%H%M%S"))
        try:
            import shutil
            shutil.copy2(out, backup)
            _secure_or_warn(backup, "旧私钥备份")
        except OSError as exc:
            raise SystemExit(f"覆盖前备份旧私钥失败: {exc}") from exc
    tmp = out.with_name(f".{out.name}.{os.getpid()}.tmp")
    secured = True
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(seed.hex() + "\n")
        _secure_or_warn(tmp, "私钥临时文件")
        os.replace(tmp, out)
        secured = _secure_or_warn(out, "私钥")
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    perm_hint = "已限制为当前用户访问" if secured else "权限未能自动收紧，请手动设置仅当前用户可读写"
    print(f"[ok] 私钥已写入: {out}（{perm_hint}；请妥善保管，不要提交到仓库）")
    if backup is not None:
        print(f"[warn] 覆盖前旧私钥已备份到: {backup}（请离线妥善保管，旧公钥签名的客户端仍需对应私钥做兼容发布）")
    print(f"key_id: {kid}")
    print(f"public_key: {pub.hex()}")
    print("客户端配置：")
    print(f'    trusted_keys = {{"{kid}": "{pub.hex()}"}}')
    print("发布命令：")
    print(f"    python tools/make_release.py ... --sign-key {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())