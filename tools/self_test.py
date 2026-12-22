#!/usr/bin/env python3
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

import app_updater
import keygen
import make_release
import publish_release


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
        (dist / "readme.txt").write_text("fixture", encoding="utf-8")

        out = tmp / "release"
        rc = make_release.main([
            "--app", "MyApp",
            "--version", "1.2.0",
            "--exe", "MyApp.exe",   # 显式指定：避免在已初始化工程根目录运行时误读 autoupdate.json 的 app.exe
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
            # UpdateSession：同一持锁上下文内 check -> download -> extract，并验证实例锁可重入
            session_updater = app_updater.AutoUpdater(
                app_name="MyApp",
                current_version="1.0.0",
                exe_name="MyApp.exe",
                manifest_urls=[f"http://127.0.0.1:{port}/latest.json"],
                trusted_keys={kid: pub.hex()},
                allow_insecure_http=True,
                channel="stable",
            )
            with session_updater.session() as sess:
                assert sess.check(force=True), "UpdateSession.check() 未发现新版本"
                session_zip = sess.download()
                session_staging = sess.extract()
                assert session_zip.is_file() and (session_staging / "MyApp.exe").is_file()
            print(f"[ok] UpdateSession passed: {session_zip.name} -> {session_staging}")
            print(f"[ok] self-test passed: {zip_path.name} -> {staging}")
        finally:
            server.shutdown()
            server.server_close()

        # publish_release --dry-run：临时配置 + 临时产物目录，全程不联网验证预检与构建链路
        pub_root = tmp / "publish-selftest"
        pub_root.mkdir()
        pub_cfg = {
            "schema_version": 1,
            "app": {"name": "MyApp", "exe": "MyApp.exe", "version": "1.2.0", "platform": "win64"},
            "paths": {
                "dist": str(dist),
                "out": str(pub_root / "release"),
                "sign_key": str(keys_dir / "update_private.key"),
                "manifest_name": "latest.json",
                "client_config": "autoupdate_config.py",
            },
            "release": {"notes": ""},
            "sources": [
                {"name": "github", "type": "github-release", "repo": "example/MyApp", "branch": "main",
                 "tag_prefix": "v",
                 "manifest_url": "https://github.com/example/MyApp/releases/latest/download/latest.json",
                 "out": str(pub_root / "release" / "github")},
                {"name": "gitee", "type": "gitee-release", "repo": "example/MyApp", "branch": "main",
                 "tag_prefix": "v",
                 "manifest_url": "https://gitee.com/example/MyApp/raw/main/update/latest.json",
                 "zip_url_base": "https://gitee.com/example/MyApp/releases/download/{tag}",
                 "manifest_path": "update/latest.json",
                 "out": str(pub_root / "release" / "gitee")},
            ],
        }
        cfg_path = pub_root / "autoupdate.json"
        cfg_path.write_text(json.dumps(pub_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        rc = publish_release.main(["--config", str(cfg_path), "--version", "1.2.0", "--dry-run", "--offline-check"])
        assert rc == 0, "publish_release --dry-run 失败"
        for src_name in ("github", "gitee"):
            src_out = pub_root / "release" / src_name
            assert (src_out / "latest.json").is_file(), f"dry-run 缺少 {src_name} manifest"
            assert (src_out / "MyApp-1.2.0-win64.zip").is_file(), f"dry-run 缺少 {src_name} zip"
        print("[ok] publish_release --dry-run passed")
    print("[ok] self-test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())