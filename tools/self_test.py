#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地端到端自测（不需要真实 exe / 不需要外网 / 不需要安装）。

流程：生成临时签名密钥 -> 造一个假 exe -> tools/make_release 打包并签名 ->
本地 http.server 起更新源 -> AutoUpdater 走 check（验签）-> download（SHA256）-> extract。

用法：
  python tools/self_test.py
"""
from __future__ import annotations

import functools
import http.server
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for p in (str(_ROOT / "updater"), str(_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_updater  # noqa: E402
import keygen  # noqa: E402
import make_release  # noqa: E402


def _ensure_utf8_stdio() -> None:
    """避免 Windows 非 UTF-8 控制台/CI 打印中文时 UnicodeEncodeError。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main() -> int:
    _ensure_utf8_stdio()
    with tempfile.TemporaryDirectory(prefix="autoupdate-selftest-") as td:
        tmp = Path(td)
        os.environ["LOCALAPPDATA"] = str(tmp / "localappdata")
        keys_dir = tmp / "keys"
        keygen.main(["--out", str(keys_dir / "update_private.key")])
        seed = bytes.fromhex((keys_dir / "update_private.key").read_text("utf-8").strip())
        pub = app_updater.ed25519_publickey(seed)
        kid = app_updater.public_key_id(pub)

        dist = tmp / "dist"
        dist.mkdir()
        (dist / "MyApp.exe").write_bytes(b"MZ" + b"dummy-exe-" + os.urandom(32))
        (dist / "config.json").write_text("{}", encoding="utf-8")

        out = tmp / "release"
        rc = make_release.main([
            "--app", "MyApp",
            "--version", "1.2.0",
            "--src", str(dist),
            "--out", str(out),
            "--sign-key", str(keys_dir / "update_private.key"),
        ])
        assert rc == 0
        manifest = json.loads((out / "latest.json").read_text("utf-8"))
        assert manifest["key_id"] == kid and manifest.get("signature")

        handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(out))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            updater = app_updater.AutoUpdater(
                app_name="MyApp",
                current_version="1.0.0",
                exe_name="MyApp.exe",
                manifest_urls=[f"http://127.0.0.1:{port}/latest.json"],
                trusted_keys={kid: pub.hex()},
                allow_insecure_http=True,   # 本地 http 自测显式开启
                log=print,
            )
            m = updater.check(force=True)
            assert m and m["version"] == "1.2.0", "check() 未返回新版本"
            zip_path = updater.download(progress=lambda done, total: True)
            staging = updater.extract()
            assert (staging / "MyApp.exe").is_file(), "解压后缺少 exe"
            print(f"[ok] self-test passed: {zip_path.name} -> {staging}")
        finally:
            server.shutdown()
            server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())