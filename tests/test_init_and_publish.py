"""可复用模板链路测试：init_project -> make_release 配置默认值 -> publish_release dry-run。"""
import importlib.util
import json
import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "updater"), str(_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import app_updater as au
import init_project
import make_release
import publish_release


class InitProjectReuseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wau-init-")
        self.tmp = Path(self._tmp.name)
        self.target = self.tmp / "NotesApp"
        (self.target / "keys").mkdir(parents=True)
        self.key = self.target / "keys" / "update_private.key"
        self.key.write_text(secrets.token_hex(32), "utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _init(self, *extra):
        args = [
            "--app", "NotesApp",
            "--exe", "NotesApp.exe",
            "--version", "1.0.0",
            "--github-repo", "alice/NotesApp",
            "--gitee-repo", "alice/NotesApp",
            "--branch", "main",
            "--sign-key", str(self.key),
            "--target", str(self.target),
            *extra,
        ]
        return init_project.main(args)

    def _make_dist(self, version="1.0.0"):
        dist = self.target / "dist" / "NotesApp"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "NotesApp.exe").write_bytes(b"MZ notes app " + version.encode())

    def test_init_writes_config_client_and_tools(self):
        self.assertEqual(self._init(), 0)
        for rel in (
            "updater/app_updater.py", "tools/init_project.py", "tools/keygen.py",
            "tools/make_release.py", "tools/publish_release.py",
            "autoupdate.json", "autoupdate_config.py", "AUTOUPDATE.md",
        ):
            self.assertTrue((self.target / rel).is_file(), rel)

        cfg = json.loads((self.target / "autoupdate.json").read_text("utf-8"))
        self.assertEqual(cfg["app"]["name"], "NotesApp")
        self.assertEqual(cfg["app"]["exe"], "NotesApp.exe")
        self.assertEqual(cfg["paths"]["dist"], "dist/NotesApp")
        self.assertEqual(cfg["paths"]["sign_key"], "keys/update_private.key")
        self.assertEqual([s["type"] for s in cfg["sources"]], ["github-release", "gitee-release"])
        self.assertEqual(cfg["sources"][0]["manifest_url"],
                         "https://github.com/alice/NotesApp/releases/latest/download/latest.json")
        self.assertEqual(cfg["sources"][1]["zip_url_base"],
                         "https://gitee.com/alice/NotesApp/releases/download/{tag}")

        seed = bytes.fromhex(self.key.read_text("utf-8").strip())
        pub = au.ed25519_publickey(seed)
        spec = importlib.util.spec_from_file_location("generated_cfg", self.target / "autoupdate_config.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertEqual(mod.APP_NAME, "NotesApp")
        self.assertEqual(mod.EXE_NAME, "NotesApp.exe")
        self.assertEqual(mod.APP_VERSION, "1.0.0")
        self.assertEqual(mod.MANIFEST_URLS, [s["manifest_url"] for s in cfg["sources"]])
        self.assertEqual(mod.TRUSTED_KEYS, {au.public_key_id(pub): pub.hex()})

    def test_init_refuses_overwrite_without_force(self):
        self.assertEqual(self._init(), 0)
        guide = self.target / "AUTOUPDATE.md"
        guide.write_text("custom", "utf-8")
        with self.assertRaises(SystemExit):
            self._init()
        self.assertEqual(guide.read_text("utf-8"), "custom")
        self.assertEqual(self._init("--force"), 0)
        self.assertNotEqual(guide.read_text("utf-8"), "custom")

    def test_print_only_writes_nothing(self):
        self.assertEqual(self._init("--print-only"), 0)
        self.assertFalse((self.target / "autoupdate.json").exists())
        self.assertFalse((self.target / "updater" / "app_updater.py").exists())

    def test_make_release_uses_config_defaults_and_signs(self):
        self.assertEqual(self._init(), 0)
        self._make_dist()
        self.assertEqual(make_release.main(["--config", str(self.target / "autoupdate.json"), "--version", "1.0.0"]), 0)
        zip_path = self.target / "release" / "NotesApp-1.0.0-win64.zip"
        manifest = json.loads((self.target / "release" / "latest.json").read_text("utf-8"))
        self.assertTrue(zip_path.is_file())
        self.assertEqual(manifest["version"], "1.0.0")
        self.assertEqual(manifest["url"], zip_path.name)
        self.assertEqual(manifest["exe"], "NotesApp.exe")
        self.assertIn("signature", manifest)
        spec = importlib.util.spec_from_file_location("generated_cfg2", self.target / "autoupdate_config.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertIn(manifest["key_id"], mod.TRUSTED_KEYS)

    def test_publish_dry_run_builds_multi_source_manifests(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.1.0")
        self.assertEqual(publish_release.main([
            "--config", str(self.target / "autoupdate.json"),
            "--version", "1.1.0",
            "--notes", "修复若干问题",
            "--dry-run",
        ]), 0)
        gh_manifest = json.loads((self.target / "release" / "github" / "latest.json").read_text("utf-8"))
        gitee_manifest = json.loads((self.target / "release" / "gitee" / "latest.json").read_text("utf-8"))
        self.assertEqual(gh_manifest["url"], "NotesApp-1.1.0-win64.zip")
        self.assertEqual(
            gitee_manifest["url"],
            "https://gitee.com/alice/NotesApp/releases/download/v1.1.0/NotesApp-1.1.0-win64.zip",
        )
        self.assertEqual(gh_manifest["notes"], "修复若干问题")
        self.assertIn("signature", gh_manifest)
        self.assertIn("signature", gitee_manifest)

    def test_publish_source_filter_only_builds_selected(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.2.0")
        self.assertEqual(publish_release.main([
            "--config", str(self.target / "autoupdate.json"),
            "--version", "1.2.0",
            "--source", "gitee",
            "--dry-run",
        ]), 0)
        self.assertFalse((self.target / "release" / "github").exists())
        self.assertTrue((self.target / "release" / "gitee" / "latest.json").is_file())

    def test_publish_requires_token_for_real_run(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.3.0")
        saved = {k: os.environ.pop(k, None) for k in ("GITHUB_TOKEN", "GH_TOKEN")}
        try:
            with self.assertRaises(SystemExit):
                publish_release.main([
                    "--config", str(self.target / "autoupdate.json"),
                    "--version", "1.3.0", "--source", "github",
                ])
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_github_and_gitee_http_flow_with_fake_transport(self):
        from urllib.parse import parse_qs, urlparse

        calls = []

        def fake_http(method, url, *, headers=None, data=None, timeout=120):
            calls.append((method, url, headers or {}, data))
            clean = url.split("?", 1)[0]
            if clean.endswith("/tags/v1.1.0") and "api.github.com" in clean:
                return 404, b'{"message":"Not Found"}'
            if clean == "https://api.github.com/repos/alice/NotesApp/releases" and method == "POST":
                return 201, b'{"id":99}'
            if clean == "https://api.github.com/repos/alice/NotesApp/releases/99" and method == "PATCH":
                return 200, b'{"id":99}'
            if clean == "https://api.github.com/repos/alice/NotesApp/releases/99/assets":
                return 200, b"[]"
            if clean == "https://uploads.github.com/repos/alice/NotesApp/releases/99/assets":
                return 201, b'{"id":123}'
            if clean == "https://gitee.com/api/v5/repos/alice/NotesApp/releases/tags/v1.1.0":
                return 404, b'{"message":"Not Found"}'
            if clean == "https://gitee.com/api/v5/repos/alice/NotesApp/releases" and method == "POST":
                return 201, b'{"id":77}'
            if clean == "https://gitee.com/api/v5/repos/alice/NotesApp/releases/77/attach_files":
                return 201, b'{"id":1}'
            if clean.startswith("https://gitee.com/api/v5/repos/alice/NotesApp/contents/update%2Flatest.json"):
                if method == "GET":
                    return 404, b'{"message":"Not Found"}'
                if method == "POST":
                    return 201, b'{"content":{"sha":"newsha"}}'
            return 500, f"unexpected {method} {url}".encode()

        zip_path = self.tmp / "NotesApp-1.1.0-win64.zip"
        zip_path.write_bytes(b"PK fake zip")
        manifest_path = self.tmp / "latest.json"
        manifest_path.write_text('{"version":"1.1.0"}', "utf-8")
        old = publish_release._http_request
        publish_release._http_request = fake_http
        try:
            publish_release.publish_github(
                "alice/NotesApp", "v1.1.0", "1.1.0", "notes", [zip_path, manifest_path], "gh-token"
            )
            publish_release.publish_gitee(
                "alice/NotesApp", "main", "v1.1.0", "1.1.0", "notes", zip_path, manifest_path,
                "update/latest.json", "NotesApp", "gitee-token",
            )
        finally:
            publish_release._http_request = old

        gh_upload_urls = [u for m, u, _, _ in calls if "uploads.github.com" in u]
        self.assertEqual(len(gh_upload_urls), 2)
        self.assertTrue(gh_upload_urls[0].endswith("name=NotesApp-1.1.0-win64.zip"))
        self.assertTrue(gh_upload_urls[1].endswith("name=latest.json"))
        gitee_create = [c for c in calls if c[1].startswith("https://gitee.com/api/v5/repos/alice/NotesApp/releases?")
                        and c[0] == "POST"][0]
        self.assertIn("tag_name=v1.1.0", gitee_create[3].decode())
        self.assertIn("target_commitish=main", gitee_create[3].decode())
        attach = [c for c in calls if c[1].split("?")[0].endswith("/releases/77/attach_files")][0]
        self.assertIn(b"PK fake zip", attach[3])
        manifest_post = [c for c in calls if c[1].split("?")[0].endswith("/contents/update%2Flatest.json")
                         and c[0] == "POST"][0]
        form = parse_qs(manifest_post[3].decode())
        self.assertEqual(form["branch"], ["main"])
        self.assertIn("content", form)
        # 所有 Gitee 请求都携带 access_token
        for m, u, _, _ in calls:
            if "gitee.com/api/v5" in u:
                self.assertEqual(parse_qs(urlparse(u).query).get("access_token"), ["gitee-token"])

    def test_parse_helpers(self):
        self.assertEqual(init_project._validate("alice/Notes-App", init_project._REPO_RE, "repo"), "alice/Notes-App")
        with self.assertRaises(SystemExit):
            publish_release._split_repo("bad repo", "GitHub")
        self.assertEqual(
            publish_release._format_url_base("https://x/{tag}/v{version}", "1.2.3", "v1.2.3"),
            "https://x/v1.2.3/v1.2.3",
        )


if __name__ == "__main__":
    unittest.main()
