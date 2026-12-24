"""可复用模板链路测试：init_project -> make_release 配置默认值 -> publish_release dry-run。"""
import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "updater"), str(_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import app_updater as au
import bump_version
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
            "tools/make_release.py", "tools/publish_release.py", "tools/bump_version.py",
            "tools/self_test.py", "examples/main_with_autoupdate.py",
            "examples/workflows/publish-release.yml", "tests/test_updater.py",
            "tests/test_ed25519.py", "tests/test_release.py", "tests/test_windows_bat_smoke.py",
            "tests/test_init_and_publish.py",
            "autoupdate.json", "autoupdate_config.py", "AUTOUPDATE.md",
            ".gitignore", ".autoupdate-template.json",
        ):
            self.assertTrue((self.target / rel).is_file(), rel)
        gi = (self.target / ".gitignore").read_text("utf-8")
        for line in ("keys/", "*.key", "*.key.bak.*", ".env", ".env.*", "*.pem", "*.p12", "*.pfx",
                     "release/", "__pycache__/"):
            self.assertIn(line, gi)
        meta = json.loads((self.target / ".autoupdate-template.json").read_text("utf-8"))
        self.assertEqual(meta["template_version"], au.__version__)
        self.assertIn("updater/app_updater.py", meta["files"])

        cfg = json.loads((self.target / "autoupdate.json").read_text("utf-8"))
        self.assertEqual(cfg["template_version"], au.__version__)
        self.assertEqual(cfg["paths"]["client_config"], "autoupdate_config.py")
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
        self.assertEqual(mod.UPDATE_POLICY, "balanced")
        client_text = (self.target / "autoupdate_config.py").read_text("utf-8")
        self.assertIn('policy=getattr(cfg, "UPDATE_POLICY", "balanced")', client_text)
        self.assertIn('UPDATE_POLICY = "balanced"', client_text)
        guide_text = (self.target / "AUTOUPDATE.md").read_text("utf-8")
        self.assertIn('policy=getattr(cfg, "UPDATE_POLICY", "balanced")', guide_text)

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
        self.assertEqual(bump_version.main(["1.1.0", "--config", str(self.target / "autoupdate.json")]), 0)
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
        self.assertEqual(bump_version.main(["1.2.0", "--config", str(self.target / "autoupdate.json")]), 0)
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
        self.assertEqual(bump_version.main(["1.3.0", "--config", str(self.target / "autoupdate.json")]), 0)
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

    def test_publish_rejects_version_mismatch_and_bump_syncs_both(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.1.0")
        with self.assertRaises(SystemExit) as cm:
            publish_release.main([
                "--config", str(self.target / "autoupdate.json"),
                "--version", "1.1.0", "--source", "github", "--dry-run",
            ])
        self.assertIn("版本不一致", str(cm.exception))
        self.assertEqual(bump_version.main(["1.1.0", "--config", str(self.target / "autoupdate.json")]), 0)
        cfg = json.loads((self.target / "autoupdate.json").read_text("utf-8"))
        self.assertEqual(cfg["app"]["version"], "1.1.0")
        text = (self.target / "autoupdate_config.py").read_text("utf-8")
        self.assertIn('APP_VERSION = "1.1.0"', text)
        self.assertEqual(publish_release.main([
            "--config", str(self.target / "autoupdate.json"),
            "--version", "1.1.0", "--source", "github", "--dry-run",
        ]), 0)

    def test_outside_sign_key_writes_relative_convention_and_env_fallback(self):
        outside = self.tmp / "outside.key"
        outside.write_text(secrets.token_hex(32), "utf-8")
        # 清除 target 内原 key，避免 target 内默认路径存在
        self.key.unlink()
        self.assertEqual(init_project.main([
            "--app", "NotesApp", "--exe", "NotesApp.exe", "--version", "1.0.0",
            "--github-repo", "alice/NotesApp", "--sign-key", str(outside),
            "--target", str(self.target),
        ]), 0)
        cfg = json.loads((self.target / "autoupdate.json").read_text("utf-8"))
        self.assertEqual(cfg["paths"]["sign_key"], "keys/update_private.key")
        self.assertNotIn(str(self.tmp), (self.target / "autoupdate.json").read_text("utf-8"))
        self._make_dist("1.0.0")
        saved = os.environ.get("AUTOUPDATE_SIGN_KEY")
        os.environ["AUTOUPDATE_SIGN_KEY"] = str(outside)
        try:
            self.assertEqual(make_release.main([
                "--config", str(self.target / "autoupdate.json"), "--version", "1.0.0",
            ]), 0)
        finally:
            if saved is None:
                os.environ.pop("AUTOUPDATE_SIGN_KEY", None)
            else:
                os.environ["AUTOUPDATE_SIGN_KEY"] = saved
        manifest = json.loads((self.target / "release" / "latest.json").read_text("utf-8"))
        self.assertIn("signature", manifest)

    def test_gitignore_append_preserves_existing_and_is_idempotent(self):
        (self.target / ".gitignore").write_text("dist/\nnode_modules/\n", "utf-8")
        self.assertEqual(self._init(), 0)
        gi1 = (self.target / ".gitignore").read_text("utf-8")
        self.assertTrue(gi1.startswith("dist/\nnode_modules/\n"))
        for line in ("keys/", "*.key", "release/", "__pycache__/"):
            self.assertIn(line, gi1)
        self.assertEqual(self._init("--force"), 0)
        self.assertEqual((self.target / ".gitignore").read_text("utf-8"), gi1)

    def test_config_prefix_creates_separate_beta_channel(self):
        self.assertEqual(self._init(), 0)
        base_before = (self.target / "autoupdate.json").read_bytes()
        client_before = (self.target / "autoupdate_config.py").read_bytes()
        self.assertEqual(self._init("--config-prefix", "beta"), 0)
        beta_cfg = json.loads((self.target / "autoupdate-beta.json").read_text("utf-8"))
        self.assertEqual(beta_cfg["paths"]["client_config"], "autoupdate_config_beta.py")
        self.assertTrue((self.target / "autoupdate_config_beta.py").is_file())
        self.assertTrue((self.target / "AUTOUPDATE_BETA.md").is_file())
        self.assertEqual((self.target / "autoupdate.json").read_bytes(), base_before)
        self.assertEqual((self.target / "autoupdate_config.py").read_bytes(), client_before)

    def test_upgrade_overwrites_unmodified_and_skips_modified(self):
        self.assertEqual(self._init(), 0)
        updater = self.target / "updater" / "app_updater.py"
        updater.write_text("# local modification\n", "utf-8")
        tools_updater = self.target / "tools" / "publish_release.py"
        tools_updater.write_text("# stale old template\n", "utf-8")
        meta = json.loads((self.target / ".autoupdate-template.json").read_text("utf-8"))
        meta["files"]["tools/publish_release.py"] = hashlib.sha256(b"# stale old template\n").hexdigest()
        (self.target / ".autoupdate-template.json").write_text(json.dumps(meta), "utf-8")
        with self.assertRaises(SystemExit):
            init_project.main(["--target", str(self.target), "--upgrade"])
        self.assertEqual(init_project.main(["--target", str(self.target), "--upgrade", "--force"]), 0)
        self.assertEqual(updater.read_text("utf-8"), "# local modification\n")
        self.assertEqual(
            tools_updater.read_bytes(),
            (init_project._ROOT / "tools" / "publish_release.py").read_bytes(),
        )

    def test_upgrade_force_preserves_local_and_keeps_template_baseline(self):
        self.assertEqual(self._init(), 0)
        updater = self.target / "updater" / "app_updater.py"
        original_template = (init_project._ROOT / "updater" / "app_updater.py").read_bytes()
        updater.write_text("# local modification\n", "utf-8")
        self.assertEqual(init_project.main(["--target", str(self.target), "--upgrade", "--force"]), 0)
        self.assertEqual(updater.read_text("utf-8"), "# local modification\n")
        meta = json.loads((self.target / ".autoupdate-template.json").read_text("utf-8"))
        self.assertEqual(meta["files"]["updater/app_updater.py"], hashlib.sha256(original_template).hexdigest())
        self.assertNotEqual(meta["files"]["updater/app_updater.py"], hashlib.sha256(updater.read_bytes()).hexdigest())

        # 模拟上游再次修改 app_updater.py：本地保留的文件仍应被判为冲突且不被 --force 覆盖
        fake_root = self.tmp / "fake_template"
        for rel in init_project._copy_plan(True):
            src = init_project._ROOT / rel
            dst = fake_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        upstream = b"# upstream next version\n"
        (fake_root / "updater" / "app_updater.py").write_bytes(upstream)
        with mock.patch.object(init_project, "_ROOT", fake_root):
            with self.assertRaises(SystemExit):
                init_project.main(["--target", str(self.target), "--upgrade"])
            self.assertEqual(init_project.main(["--target", str(self.target), "--upgrade", "--force"]), 0)
            self.assertEqual(updater.read_text("utf-8"), "# local modification\n")
            meta = json.loads((self.target / ".autoupdate-template.json").read_text("utf-8"))
            self.assertEqual(meta["files"]["updater/app_updater.py"], hashlib.sha256(upstream).hexdigest())
            # 明确选择 --overwrite-local 时才覆盖本地修改
            self.assertEqual(
                init_project.main(["--target", str(self.target), "--upgrade", "--overwrite-local"]), 0
            )
            self.assertEqual(updater.read_bytes(), upstream)

    def test_upgrade_no_tests_project_does_not_add_tests(self):
        self.assertEqual(self._init("--no-tests"), 0)
        self.assertFalse((self.target / "tests").exists())
        self.assertFalse((self.target / "examples").exists())
        self.assertFalse((self.target / "tools" / "self_test.py").exists())
        self.assertEqual(init_project.main(["--target", str(self.target), "--upgrade"]), 0)
        self.assertFalse((self.target / "tests").exists())
        self.assertFalse((self.target / "examples").exists())
        self.assertFalse((self.target / "tools" / "self_test.py").exists())
        meta = json.loads((self.target / ".autoupdate-template.json").read_text("utf-8"))
        self.assertFalse(any(k.startswith("tests/") for k in meta["files"]))

    def test_config_prefix_final_hint_includes_config(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(self._init("--config-prefix", "beta"), 0)
        out = buf.getvalue()
        self.assertIn("publish_release.py --config autoupdate-beta.json", out)
        self.assertIn("--config autoupdate-beta.json", out.split("3)")[1])

    def test_dry_run_then_publish_same_out_dir_succeeds(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.0.0")
        cfg = str(self.target / "autoupdate.json")
        self.assertEqual(publish_release.main([
            "--config", cfg, "--version", "1.0.0", "--dry-run",
        ]), 0)
        calls = []
        saved = {k: os.environ.get(k) for k in ("GITHUB_TOKEN", "GH_TOKEN", "GITEE_TOKEN")}
        os.environ["GITHUB_TOKEN"] = "gh-token"
        os.environ["GITEE_TOKEN"] = "gitee-token"
        old = (publish_release.publish_github, publish_release.publish_gitee,
               publish_release._verify_github_release, publish_release._verify_gitee_manifest)
        publish_release.publish_github = lambda *a, **k: calls.append("publish_github")
        publish_release.publish_gitee = lambda *a, **k: calls.append("publish_gitee")
        publish_release._verify_github_release = lambda *a, **k: calls.append("verify_github")
        publish_release._verify_gitee_manifest = lambda *a, **k: calls.append("verify_gitee")
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = publish_release.main(["--config", cfg, "--version", "1.0.0", "--offline-check"])
            self.assertEqual(rc, 0)
            self.assertIn("自动按同版本重发", buf.getvalue())
            self.assertEqual(calls, ["publish_github", "verify_github", "publish_gitee", "verify_gitee"])
            # 发布更低版本仍被默认拒绝（即使加 --force，也不能静默降级）
            with self.assertRaises(SystemExit):
                bump_version.main(["0.9.0", "--config", cfg])
            self.assertEqual(bump_version.main(["0.9.0", "--config", cfg, "--allow-downgrade"]), 0)
            self._make_dist("0.9.0")
            with self.assertRaises(SystemExit):
                publish_release.main(["--config", cfg, "--version", "0.9.0", "--source", "github", "--dry-run"])
            with self.assertRaises(SystemExit):
                publish_release.main(["--config", cfg, "--version", "0.9.0", "--source", "github",
                                      "--force", "--dry-run"])
        finally:
            (publish_release.publish_github, publish_release.publish_gitee,
             publish_release._verify_github_release, publish_release._verify_gitee_manifest) = old
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_verify_github_release_allows_prerelease_and_checks_assets(self):
        manifest = self.tmp / "latest-beta.json"
        manifest.write_text('{"version":"1.1.0-beta.1"}', "utf-8")
        zip_path = self.tmp / "App-1.1.0-beta.1-win64.zip"
        zip_path.write_bytes(b"PK zip")
        calls = []

        def fake_http(method, url, **kw):
            calls.append(url)
            if "api.github.com/repos/alice/App/releases/tags/v1.1.0-beta.1" in url:
                body = {"id": 1, "prerelease": True, "draft": False, "assets": [
                    {"name": manifest.name, "size": manifest.stat().st_size},
                    {"name": zip_path.name, "size": zip_path.stat().st_size},
                ]}
                return 200, json.dumps(body).encode()
            return 404, b"{}"

        old = publish_release._http_request
        publish_release._http_request = fake_http
        try:
            publish_release._verify_github_release("alice/App", "v1.1.0-beta.1", manifest, zip_path, "tok")
            body = {"id": 1, "prerelease": True, "assets": [{"name": manifest.name, "size": 1}]}
            publish_release._http_request = lambda *a, **k: (200, json.dumps(body).encode())
            with self.assertRaises(SystemExit):
                publish_release._verify_github_release("alice/App", "v1.1.0-beta.1", manifest, zip_path, "tok")
        finally:
            publish_release._http_request = old
        self.assertTrue(any("releases/tags/v1.1.0-beta.1" in u for u in calls))
        self.assertFalse(any("releases/latest" in u for u in calls))

    def test_verify_gitee_manifest_uses_api_contents_not_raw(self):
        manifest = self.tmp / "latest.json"
        manifest.write_text('{"version":"1.1.0"}', "utf-8")
        calls = []

        def fake_http(method, url, **kw):
            calls.append((method, url))
            if "/contents/update%2Flatest.json" in url:
                return 200, json.dumps({"content": base64.b64encode(manifest.read_bytes()).decode()}).encode()
            return 404, b"{}"

        old = publish_release._http_request
        publish_release._http_request = fake_http
        try:
            publish_release._verify_gitee_manifest("alice/App", "main", "update/latest.json", manifest, "tok")
            bad = self.tmp / "other.json"
            bad.write_text('{"version":"0.0.1"}', "utf-8")
            with self.assertRaises(SystemExit):
                publish_release._verify_gitee_manifest("alice/App", "main", "update/latest.json", bad, "tok")
        finally:
            publish_release._http_request = old
        self.assertTrue(calls)
        self.assertTrue(all("gitee.com/api/v5" in u and "/raw/" not in u for _, u in calls))
        self.assertTrue(all("ref=main" in u for _, u in calls))

    def test_github_release_republish_handles_204_asset_delete(self):
        calls = []

        def fake_http(method, url, *, headers=None, data=None, timeout=120):
            calls.append((method, url))
            clean = url.split("?", 1)[0]
            if method == "GET" and clean.endswith("/releases/tags/v1.1.0"):
                return 200, b'{"id":99,"prerelease":true}'
            if method == "PATCH" and clean.endswith("/releases/99"):
                return 200, b'{"id":99}'
            if method == "GET" and clean.endswith("/releases/99/assets"):
                return 200, b'[{"id":5,"name":"NotesApp-1.1.0-win64.zip"},{"id":6,"name":"latest.json"}]'
            if method == "DELETE" and "/releases/assets/" in clean:
                return 204, b""
            if method == "POST" and "uploads.github.com" in clean:
                return 201, b'{"id":7}'
            return 500, b"unexpected"

        zip_path = self.tmp / "NotesApp-1.1.0-win64.zip"
        zip_path.write_bytes(b"PK")
        manifest_path = self.tmp / "latest.json"
        manifest_path.write_text('{"version":"1.1.0"}', "utf-8")
        old = publish_release._http_request
        publish_release._http_request = fake_http
        try:
            publish_release.publish_github(
                "alice/NotesApp", "v1.1.0", "1.1.0", "notes", [zip_path, manifest_path], "token"
            )
        finally:
            publish_release._http_request = old
        self.assertGreaterEqual(sum(1 for m, u in calls if m == "DELETE" and u.endswith("/assets/5")), 1)
        self.assertEqual(sum(1 for m, u in calls if m == "POST" and "uploads.github.com" in u), 2)
        patch_body = [c for c in calls if c[0] == "PATCH"]
        self.assertTrue(patch_body)

    def test_source_field_validation(self):
        for bad in ("v/../", "v/", "a" * 20):
            with self.assertRaises(SystemExit):
                publish_release._validate_tag_prefix(bad)
        for bad in ("../main", "/main", "a..b", "main branch"):
            with self.assertRaises(SystemExit):
                publish_release._validate_branch(bad)
        for bad in ("../latest.json", "/update/latest.json", "update/../latest.json", "update/a.txt"):
            with self.assertRaises(SystemExit):
                publish_release._validate_manifest_path(bad)
        self.assertEqual(publish_release._validate_manifest_path("update/latest-beta.json"),
                         "update/latest-beta.json")

    def test_skip_missing_token_all_skipped_returns_nonzero(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.0.0")
        saved = {k: os.environ.pop(k, None) for k in ("GITHUB_TOKEN", "GH_TOKEN")}
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                with self.assertRaises(SystemExit):
                    publish_release.main([
                        "--config", str(self.target / "autoupdate.json"),
                        "--version", "1.0.0", "--source", "github", "--skip-missing-tokens",
                    ])
            self.assertIn("没有任何源完成发布", buf.getvalue())
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v

    def test_publish_default_rejects_sensitive_config_in_dist(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.0.0")
        (self.target / "dist" / "NotesApp" / "config.json").write_text("{}", "utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
            publish_release.main(["--config", str(self.target / "autoupdate.json"),
                                  "--version", "1.0.0", "--source", "github", "--dry-run"])
        self.assertEqual(cm.exception.code, 1)
        self.assertIn("--fail-on-sensitive", buf.getvalue())

    def test_manifest_url_logs_redact_query_secrets(self):
        manifest = self.tmp / "latest.json"
        manifest.write_text('{"version":"1.0.0","sha256":"' + "a" * 64 + '","size":3}', "utf-8")
        ok_body = b'{"version":"1.0.0","sha256":"' + b"a" * 64 + b'","size":3}'
        url = "https://example.com/latest.json?token=TOPSECRET"
        buf = io.StringIO()
        with mock.patch.object(publish_release, "_http_request", return_value=(200, ok_body)), \
                contextlib.redirect_stdout(buf):
            publish_release._verify_manifest_url(url, manifest, attempts=1, delay=0)
        self.assertNotIn("TOPSECRET", buf.getvalue())
        self.assertIn("https://example.com/latest.json", buf.getvalue())
        with mock.patch.object(publish_release, "_http_request", return_value=(500, b"err")):
            with self.assertRaises(SystemExit) as cm:
                publish_release._verify_manifest_url(url, manifest, attempts=1, delay=0)
        self.assertNotIn("TOPSECRET", str(cm.exception))

    def test_verify_manifest_url_checks_version_and_sha(self):
        manifest = self.tmp / "latest.json"
        manifest.write_text('{"version":"1.0.0","sha256":"' + "a" * 64 + '","size":3}', "utf-8")
        responses = [(200, b'{"version":"1.0.0","sha256":"' + b"b" * 64 + b'","size":3}'),
                     (200, b'{"version":"1.0.0","sha256":"' + b"a" * 64 + b'","size":3}')]
        calls = []

        def fake_http(method, url, **kw):
            calls.append(url)
            return responses.pop(0)

        old = publish_release._http_request
        publish_release._http_request = fake_http
        try:
            publish_release._verify_manifest_url("https://example.com/latest.json", manifest, attempts=2, delay=0)
        finally:
            publish_release._http_request = old
        self.assertEqual(len(calls), 2)
        self.assertIn("_=", calls[0])

    def test_parse_helpers(self):
        self.assertEqual(init_project._validate("alice/Notes-App", init_project._REPO_RE, "repo"), "alice/Notes-App")
        with self.assertRaises(SystemExit):
            publish_release._split_repo("bad repo", "GitHub")
        self.assertEqual(
            publish_release._format_url_base("https://x/{tag}/v{version}", "1.2.3", "v1.2.3"),
            "https://x/v1.2.3/v1.2.3",
        )


    def test_bump_downgrade_rejected_by_default(self):
        self.assertEqual(self._init(), 0)
        cfg = str(self.target / "autoupdate.json")
        self.assertEqual(bump_version.main(["1.2.0", "--config", cfg]), 0)
        with self.assertRaises(SystemExit) as cm:
            bump_version.main(["1.1.0", "--config", cfg])
        self.assertIn("拒绝降级", str(cm.exception))
        self.assertEqual(json.loads((self.target / "autoupdate.json").read_text("utf-8"))["app"]["version"], "1.2.0")
        self.assertEqual(bump_version.main(["1.1.0", "--config", cfg, "--allow-downgrade"]), 0)
        self.assertEqual(json.loads((self.target / "autoupdate.json").read_text("utf-8"))["app"]["version"], "1.1.0")

    def test_bump_is_transactional_when_client_write_fails(self):
        self.assertEqual(self._init(), 0)
        cfg = self.target / "autoupdate.json"
        client = self.target / "autoupdate_config.py"
        cfg_before = cfg.read_bytes()
        client_before = client.read_bytes()
        real_atomic = bump_version._atomic_write

        def flaky(path, text):
            if Path(path).suffix == ".py":
                raise OSError("simulated client write failure")
            return real_atomic(path, text)

        with mock.patch.object(bump_version, "_atomic_write", side_effect=flaky):
            with self.assertRaises(OSError):
                bump_version.main(["1.5.0", "--config", str(cfg)])
        self.assertEqual(cfg.read_bytes(), cfg_before)
        self.assertEqual(client.read_bytes(), client_before)

    def test_bump_tag_rejects_lower_than_existing_tag(self):
        self.assertEqual(self._init(), 0)
        with contextlib.redirect_stdout(io.StringIO()):
            subprocess.run(["git", "init", "-q"], cwd=self.target, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=self.target, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=self.target, check=True)
            subprocess.run(["git", "add", "."], cwd=self.target, check=True)
            subprocess.run(["git", "commit", "-qm", "init"], cwd=self.target, check=True)
            subprocess.run(["git", "tag", "-a", "v2.0.0", "-m", "v2"], cwd=self.target, check=True)
        cfg = str(self.target / "autoupdate.json")
        old_cwd = os.getcwd()
        os.chdir(self.target)
        try:
            with self.assertRaises(SystemExit) as cm:
                bump_version.main(["1.5.0", "--config", cfg, "--tag"])
            self.assertIn("拒绝创建低于现存 tag", str(cm.exception))
            self.assertEqual(bump_version.main(["1.5.0", "--config", cfg, "--tag", "--allow-downgrade"]), 0)
        finally:
            os.chdir(old_cwd)

    def test_publish_online_higher_version_rejects_and_allow_flags(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.2.0")
        cfg = str(self.target / "autoupdate.json")
        self.assertEqual(bump_version.main(["1.2.0", "--config", cfg]), 0)
        saved = {k: os.environ.get(k) for k in ("GITHUB_TOKEN", "GH_TOKEN", "GITEE_TOKEN")}
        os.environ["GITHUB_TOKEN"] = "gh-token"
        os.environ["GITEE_TOKEN"] = "gitee-token"
        calls = []
        old_pub, old_ver = publish_release.publish_github, publish_release._verify_github_release
        publish_release.publish_github = lambda *a, **k: calls.append(("pub", k.get("target_commitish")))
        publish_release._verify_github_release = lambda *a, **k: calls.append(("verify",))
        try:
            with mock.patch.object(publish_release, "_fetch_online_version", return_value="1.3.0"):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    with self.assertRaises(SystemExit):
                        publish_release.main(["--config", cfg, "--version", "1.2.0", "--source", "github"])
                self.assertIn("线上已有更高版本 1.3.0 > 待发布 1.2.0", buf.getvalue())
                self.assertEqual(calls, [])
                buf2 = io.StringIO()
                with contextlib.redirect_stdout(buf2):
                    rc = publish_release.main([
                        "--config", cfg, "--version", "1.2.0", "--source", "github", "--allow-downgrade",
                    ])
                self.assertEqual(rc, 0)
                self.assertIn("显式允许线上版本回退", buf2.getvalue())
                self.assertEqual(calls, [("pub", "main"), ("verify",)])
            calls.clear()
            with mock.patch.object(publish_release, "_fetch_online_version", return_value="1.2.0"):
                buf3 = io.StringIO()
                with contextlib.redirect_stdout(buf3):
                    rc2 = publish_release.main(["--config", cfg, "--version", "1.2.0", "--source", "github"])
                self.assertEqual(rc2, 0)
                self.assertIn("线上已是同版本 1.2.0", buf3.getvalue())
                self.assertEqual(calls, [("pub", "main"), ("verify",)])
        finally:
            publish_release.publish_github, publish_release._verify_github_release = old_pub, old_ver
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_fetch_online_version_url_and_gitee_contents(self):
        responses = {
            "https://example.com/latest.json": (200, b'{"version":"1.4.0"}'),
            "https://example.com/missing.json": (404, b"{}"),
            "https://example.com/bad.json": (200, b'{"version":"not-semver"}'),
            "https://example.com/err.json": (500, b"boom"),
        }

        def fake_http(method, url, **kw):
            return responses[url.split("?", 1)[0]]

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http):
            self.assertEqual(publish_release._fetch_online_version(
                {"manifest_url": "https://example.com/latest.json"}, "github-release", "main", None), "1.4.0")
            self.assertIsNone(publish_release._fetch_online_version(
                {"manifest_url": "https://example.com/missing.json"}, "github-release", "main", None))
            with self.assertRaises(SystemExit):
                publish_release._fetch_online_version(
                    {"manifest_url": "https://example.com/bad.json"}, "github-release", "main", None)
            with self.assertRaises(SystemExit):
                publish_release._fetch_online_version(
                    {"manifest_url": "https://example.com/err.json"}, "github-release", "main", None)

        content = base64.b64encode(b'{"version":"2.0.0"}').decode("ascii")

        def fake_gitee(method, url, **kw):
            return 200, json.dumps({"content": content}).encode()

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_gitee):
            self.assertEqual(publish_release._fetch_online_version(
                {"manifest_url": "", "manifest_path": "update/latest.json", "repo": "alice/App"},
                "gitee-release", "main", "tok"), "2.0.0")

    def test_upgrade_old_meta_adds_new_test_file_and_records_options(self):
        self.assertEqual(self._init(), 0)
        extra = self.target / "tests" / "test_init_and_publish.py"
        self.assertTrue(extra.is_file())
        extra.unlink()
        meta_path = self.target / ".autoupdate-template.json"
        meta = json.loads(meta_path.read_text("utf-8"))
        meta["files"].pop("tests/test_init_and_publish.py", None)
        meta.pop("options", None)
        meta.pop("schema_version", None)
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), "utf-8")
        self.assertEqual(init_project.main(["--target", str(self.target), "--upgrade"]), 0)
        self.assertTrue(extra.is_file())
        new_meta = json.loads(meta_path.read_text("utf-8"))
        self.assertEqual(new_meta["schema_version"], 1)
        self.assertTrue(new_meta["options"]["include_tests"])
        self.assertIn("tests/test_init_and_publish.py", new_meta["files"])

    def test_init_with_ci_scaffold_and_upgrade_restores(self):
        self.assertEqual(self._init("--with-ci"), 0)
        for rel in (".github/workflows/ci.yml", "pyproject.toml", "SECURITY.md", "README.md"):
            self.assertTrue((self.target / rel).is_file(), rel)
        meta_path = self.target / ".autoupdate-template.json"
        meta = json.loads(meta_path.read_text("utf-8"))
        self.assertEqual(meta["schema_version"], 1)
        self.assertTrue(meta["options"]["include_ci"])
        self.assertIn(".github/workflows/ci.yml", meta["files"])
        # 模拟旧版本 meta 尚未记录该脚手架文件：升级应补回
        (self.target / ".github" / "workflows" / "ci.yml").unlink()
        meta["files"].pop(".github/workflows/ci.yml")
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), "utf-8")
        self.assertEqual(init_project.main(["--target", str(self.target), "--upgrade"]), 0)
        self.assertTrue((self.target / ".github" / "workflows" / "ci.yml").is_file())

    def test_gitee_republish_updates_notes_and_restores_old_asset_on_failure(self):
        from urllib.parse import parse_qs
        zip_path = self.tmp / "NotesApp-1.1.0-win64.zip"
        zip_path.write_bytes(b"PK new zip")
        manifest_path = self.tmp / "latest.json"
        manifest_path.write_text('{"version":"1.1.0"}', "utf-8")
        calls = []
        attach_posts = []

        def fake_http(method, url, *, headers=None, data=None, timeout=120):
            calls.append((method, url, data))
            clean = url.split("?", 1)[0]
            if clean.endswith("/releases/tags/v1.1.0") and method == "GET":
                return 200, json.dumps({"id": 77, "assets": [{
                    "id": 5, "name": zip_path.name, "browser_download_url": "https://example.com/old.zip",
                }]}).encode()
            if clean.endswith("/releases/v1.1.0") and method == "PATCH":
                return 200, json.dumps({"id": 77, "assets": [{
                    "id": 5, "name": zip_path.name, "browser_download_url": "https://example.com/old.zip",
                }]}).encode()
            if clean == "https://example.com/old.zip" and method == "GET":
                return 200, b"PK old zip"
            if clean.endswith("/releases/v1.1.0/attach_files/5") and method == "DELETE":
                return 204, b""
            if clean.endswith("/releases/77/attach_files") and method == "POST":
                attach_posts.append(data or b"")
                if len(attach_posts) == 1:
                    return 500, b"upload failed"
                return 201, b'{"id": 6}'
            return 500, f"unexpected {method} {url}".encode()

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http):
            with self.assertRaises(SystemExit):
                publish_release.publish_gitee(
                    "alice/NotesApp", "main", "v1.1.0", "1.1.0", "",
                    zip_path, manifest_path, "update/latest.json", "NotesApp", "gitee-token",
                )
        patches = [d for m, u, d in calls if m == "PATCH" and "/releases/v1.1.0" in u]
        self.assertEqual(len(patches), 1)
        form = parse_qs(patches[0].decode(), keep_blank_values=True)
        self.assertEqual(form["body"], [""])
        self.assertEqual(form["prerelease"], ["false"])
        self.assertEqual(len(attach_posts), 2)
        self.assertIn(b"PK new zip", attach_posts[0])
        self.assertIn(b"PK old zip", attach_posts[1])

    def test_github_republish_empty_notes_and_restores_asset_on_upload_failure(self):
        zip_path = self.tmp / "NotesApp-1.1.0-win64.zip"
        zip_path.write_bytes(b"PK new zip")
        manifest_path = self.tmp / "latest.json"
        manifest_path.write_text('{"version":"1.1.0"}', "utf-8")
        calls = []
        uploads = []

        def fake_http(method, url, *, headers=None, data=None, timeout=120):
            calls.append((method, url, data))
            clean = url.split("?", 1)[0]
            if clean.endswith("/releases/tags/v1.1.0") and method == "GET":
                return 200, b'{"id":99}'
            if clean.endswith("/releases/99") and method == "PATCH":
                return 200, b'{"id":99}'
            if clean.endswith("/releases/99/assets") and method == "GET":
                return 200, json.dumps([{"id": 5, "name": zip_path.name}]).encode()
            if clean.endswith("/releases/assets/5") and method == "GET":
                return 200, b"PK old zip"
            if clean.endswith("/releases/assets/5") and method == "DELETE":
                return 204, b""
            if "uploads.github.com" in clean and method == "POST":
                uploads.append(data or b"")
                if len(uploads) == 1:
                    return 500, b"upload failed"
                return 201, b'{"id": 6}'
            return 500, f"unexpected {method} {url}".encode()

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http):
            with self.assertRaises(SystemExit):
                publish_release.publish_github(
                    "alice/NotesApp", "v1.1.0", "1.1.0", "", [zip_path, manifest_path], "gh-token"
                )
        patch_call = [(u, d) for m, u, d in calls if m == "PATCH" and u.endswith("/releases/99")][0]
        patch_body = json.loads(patch_call[1].decode())
        self.assertEqual(patch_body["body"], "")
        self.assertFalse(patch_body["prerelease"])
        self.assertEqual(len(uploads), 2)
        self.assertIn(b"PK new zip", uploads[0])
        self.assertIn(b"PK old zip", uploads[1])

    def test_exe_validation_shared_between_init_and_release(self):
        self.assertIs(init_project.validate_exe_name, au.validate_exe_name)
        self.assertIs(make_release.validate_exe_name, au.validate_exe_name)
        for bad in ("CON.exe", "NUL.exe", " MyApp.exe", "MyApp.exe ", "MyApp.exe.", "a/b.exe"):
            with self.subTest(bad=bad):
                with self.assertRaises(SystemExit):
                    self._init("--exe", bad)

    def test_config_prefix_isolates_manifest_out_channel_and_gitignore(self):
        self.assertEqual(self._init(), 0)
        self.assertEqual(self._init("--config-prefix", "beta"), 0)
        base_cfg = json.loads((self.target / "autoupdate.json").read_text("utf-8"))
        beta_cfg = json.loads((self.target / "autoupdate-beta.json").read_text("utf-8"))
        self.assertEqual(base_cfg["paths"]["manifest_name"], "latest.json")
        self.assertEqual(base_cfg["paths"]["out"], "release")
        self.assertEqual(beta_cfg["paths"]["manifest_name"], "latest-beta.json")
        self.assertEqual(beta_cfg["paths"]["out"], "release-beta")
        for src in beta_cfg["sources"]:
            self.assertIn("latest-beta.json", src["manifest_url"])
        gi_config = (self.target / "autoupdate_config.py").read_text("utf-8")
        beta_client = (self.target / "autoupdate_config_beta.py").read_text("utf-8")
        self.assertIn('STATE_CHANNEL = "stable"', gi_config)
        self.assertIn('STATE_CHANNEL = "beta"', beta_client)
        self.assertIn("channel=cfg.STATE_CHANNEL", beta_client)
        self.assertIn("BACKUP_KEEP_COUNT = 3", gi_config)
        self.assertIn("backup_keep_count=cfg.BACKUP_KEEP_COUNT", gi_config)
        self.assertIn('UPDATE_POLICY = "balanced"', beta_client)
        self.assertIn('policy=getattr(cfg, "UPDATE_POLICY", "balanced")', beta_client)
        gi = (self.target / ".gitignore").read_text("utf-8")
        for line in ("dist/", "*.spec", "release-beta/"):
            self.assertIn(line, gi)
        # 客户端用 beta 通道加载后与 stable 状态目录隔离
        spec = importlib.util.spec_from_file_location("generated_beta_cfg", self.target / "autoupdate_config_beta.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        os.environ["LOCALAPPDATA"] = str(self.tmp / "la")
        try:
            ub = au.AutoUpdater(mod.APP_NAME, mod.APP_VERSION, exe_name=mod.EXE_NAME,
                                manifest_urls=mod.MANIFEST_URLS, trusted_keys=mod.TRUSTED_KEYS,
                                channel=mod.STATE_CHANNEL)
            us = au.AutoUpdater(mod.APP_NAME, mod.APP_VERSION, exe_name=mod.EXE_NAME,
                                manifest_urls=mod.MANIFEST_URLS, trusted_keys=mod.TRUSTED_KEYS,
                                channel="stable")
            self.assertNotEqual(ub.work_dir, us.work_dir)
            self.assertTrue(ub.work_dir.name.endswith("-beta"))
        finally:
            os.environ.pop("LOCALAPPDATA", None)

    def test_bump_syncs_pyproject_dry_run_and_invalid_old_version(self):
        self.assertEqual(self._init("--with-ci"), 0)
        cfg = self.target / "autoupdate.json"
        pyproject = self.target / "pyproject.toml"
        self.assertEqual(bump_version.main(["1.1.0", "--config", str(cfg)]), 0)
        self.assertIn('version = "1.1.0"', pyproject.read_text("utf-8"))
        before = (cfg.read_bytes(), (self.target / "autoupdate_config.py").read_bytes(), pyproject.read_bytes())
        self.assertEqual(bump_version.main(["1.2.0", "--config", str(cfg), "--dry-run"]), 0)
        self.assertEqual((cfg.read_bytes(), (self.target / "autoupdate_config.py").read_bytes(), pyproject.read_bytes()), before)
        data = json.loads(cfg.read_text("utf-8"))
        data["app"]["version"] = "not-semver"
        cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        with self.assertRaises(SystemExit) as cm:
            bump_version.main(["1.3.0", "--config", str(cfg)])
        self.assertIn("非法", str(cm.exception))

    def test_bump_tag_failure_rolls_back_all_files(self):
        self.assertEqual(self._init("--with-ci"), 0)
        cfg = self.target / "autoupdate.json"
        client = self.target / "autoupdate_config.py"
        pyproject = self.target / "pyproject.toml"
        before = (cfg.read_bytes(), client.read_bytes(), pyproject.read_bytes())
        real_run = bump_version.subprocess.run

        def fake_run(cmd, *a, **kw):
            if isinstance(cmd, list) and cmd[:2] == ["git", "tag"] and "-a" in cmd:
                class R:
                    returncode = 128
                    stderr = "simulated tag failure"
                    stdout = ""
                return R()
            return real_run(cmd, *a, **kw)

        with mock.patch.object(bump_version, "_validate_tag_prereqs", return_value=None), \
                mock.patch.object(bump_version.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(SystemExit):
                bump_version.main(["1.5.0", "--config", str(cfg), "--tag"])
        self.assertEqual((cfg.read_bytes(), client.read_bytes(), pyproject.read_bytes()), before)

    def test_publish_preflight_rejects_bad_second_source_before_any_build(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.1.0")
        cfg = self.target / "autoupdate.json"
        self.assertEqual(bump_version.main(["1.1.0", "--config", str(cfg)]), 0)
        data = json.loads(cfg.read_text("utf-8"))
        data["sources"].append({"name": "bad", "type": "unknown-type", "repo": "alice/NotesApp"})
        cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        with self.assertRaises(SystemExit) as cm:
            publish_release.main(["--config", str(cfg), "--version", "1.1.0", "--dry-run"])
        self.assertIn("不支持", str(cm.exception))
        self.assertFalse((self.target / "release").exists())
        # out 冲突也必须在构建前发现
        data["sources"].pop()
        data["sources"][1]["out"] = data["sources"][0].get("out", "release/github")
        cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
        with self.assertRaises(SystemExit) as cm:
            publish_release.main(["--config", str(cfg), "--version", "1.1.0", "--dry-run"])
        self.assertIn("目录冲突", str(cm.exception))
        self.assertFalse((self.target / "release").exists())

    def test_publish_static_verify_flag_calls_verify_and_notes_none_keeps_body(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.1.0")
        cfg_path = self.target / "autoupdate.json"
        self.assertEqual(bump_version.main(["1.1.0", "--config", str(cfg_path)]), 0)
        cfg = json.loads(cfg_path.read_text("utf-8"))
        cfg["sources"] = [{
            "name": "static", "type": "static", "tag_prefix": "v",
            "manifest_url": "https://example.com/update/latest.json", "out": "release-static",
        }]
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
        with mock.patch.object(publish_release, "_verify_manifest_url") as verify:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = publish_release.main(["--config", str(cfg_path), "--version", "1.1.0",
                                           "--source", "static", "--verify-static"])
        self.assertEqual(rc, 0)
        verify.assert_called_once()
        self.assertIn("static 源已上传并回读校验通过", buf.getvalue())

        # publish_github(notes=None) 不发送 body 字段（保留已有说明）；notes="" 显式清空
        zip_path = self.tmp / "App-1.1.0.zip"
        zip_path.write_bytes(b"PK")
        manifest_path = self.tmp / "latest.json"
        manifest_path.write_text('{"version":"1.1.0"}', "utf-8")
        calls = []

        def fake_http(method, url, *, headers=None, data=None, timeout=120):
            calls.append((method, url, data))
            clean = url.split("?", 1)[0]
            if method == "GET" and clean.endswith("/releases/tags/v1.1.0"):
                return 200, b'{"id":99}'
            if method == "PATCH" and clean.endswith("/releases/99"):
                return 200, b'{"id":99}'
            if method == "GET" and clean.endswith("/releases/99/assets"):
                return 200, b"[]"
            if method == "POST" and "uploads.github.com" in clean:
                return 201, b'{"id":7}'
            return 500, b"unexpected"

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http):
            publish_release.publish_github("alice/App", "v1.1.0", "1.1.0", None,
                                           [zip_path, manifest_path], "tok")
        patch_body = json.loads([d for m, u, d in calls if m == "PATCH"][0].decode())
        self.assertNotIn("body", patch_body)
        calls.clear()
        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http):
            publish_release.publish_github("alice/App", "v1.1.0", "1.1.0", "",
                                           [zip_path, manifest_path], "tok")
        patch_body = json.loads([d for m, u, d in calls if m == "PATCH"][0].decode())
        self.assertEqual(patch_body["body"], "")

    def test_fetch_online_version_distinguishes_github_private_404_and_reads_token_prerelease(self):
        calls = []

        def fake_http(method, url, **kw):
            calls.append((method, url))
            if url.startswith("https://github.com/alice/App/releases/latest/download/latest.json"):
                return 404, b"{}"
            if "api.github.com/repos/alice/App/releases?per_page=1" in url and "Authorization" not in (kw.get("headers") or {}):
                return 403, b'{"message":"rate limit"}'
            if "api.github.com/repos/alice/App/releases?per_page=100" in url:
                return 200, json.dumps([
                    {"tag_name": "v1.9.0-beta.1", "draft": False, "prerelease": True,
                     "assets": [{"id": 5, "name": "latest.json"}, {"id": 6, "name": "latest-beta.json"}]},
                    {"tag_name": "v1.8.0", "draft": False, "prerelease": False,
                     "assets": [{"id": 7, "name": "latest.json"}]},
                ]).encode()
            if url.endswith("/releases/assets/5") or url.endswith("/releases/assets/6"):
                return 200, b'{"version":"1.9.0-beta.1"}'
            if url.endswith("/releases/assets/7"):
                return 200, b'{"version":"1.8.0"}'
            if "api.github.com/repos/alice/App/releases?per_page=1" in url:
                return 200, b"[]"
            return 500, b"unexpected"

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http), \
                mock.patch.object(publish_release.time, "sleep"):
            # 无 token：URL 404 + API 403 -> 显式失败而不是当未发布
            with self.assertRaises(SystemExit) as cm:
                publish_release._fetch_online_version(
                    {"manifest_url": "https://github.com/alice/App/releases/latest/download/latest.json",
                     "repo": "alice/App"}, "github-release", "main", None)
            self.assertIn("无法确认", str(cm.exception))
            # 无 token：URL 404 + 公开 API 确实为空 -> 未发布
            def fake_http2(m, u, **kw):
                return (200, b"[]") if "per_page=1" in u else (404, b"{}")

            with mock.patch.object(publish_release, "_http_request", side_effect=fake_http2), \
                    mock.patch.object(publish_release.time, "sleep"):
                self.assertIsNone(publish_release._fetch_online_version(
                    {"manifest_url": "https://github.com/alice/App/releases/latest/download/latest.json",
                     "repo": "alice/App"}, "github-release", "main", None))
            # 有 token：稳定清单 latest.json 只纳入同名附件且跳过 prerelease，不读 beta 发布
            self.assertEqual(publish_release._fetch_online_version(
                {"manifest_url": "https://github.com/alice/App/releases/latest/download/latest.json",
                 "repo": "alice/App"}, "github-release", "main", "tok"), "1.8.0")
            # beta 通道清单 latest-beta.json 只看同名附件，可读到 1.9.0-beta.1
            self.assertEqual(publish_release._fetch_online_version(
                {"manifest_url": "https://github.com/alice/App/releases/latest/download/latest-beta.json",
                 "repo": "alice/App"}, "github-release", "main", "tok"), "1.9.0-beta.1")

    def test_publish_manifest_commit_failure_gives_immediate_retry_message(self):
        zip_path = self.tmp / "App-1.1.0.zip"
        zip_path.write_bytes(b"PK")
        manifest_path = self.tmp / "latest.json"
        manifest_path.write_text('{"version":"1.1.0"}', "utf-8")
        uploads = []

        def fake_http(method, url, *, headers=None, data=None, timeout=120):
            clean = url.split("?", 1)[0]
            if method == "GET" and clean.endswith("/releases/tags/v1.1.0"):
                return 200, b'{"id":99}'
            if method == "PATCH" and clean.endswith("/releases/99"):
                return 200, b'{"id":99}'
            if method == "GET" and clean.endswith("/releases/99/assets"):
                return 200, b"[]"
            if method == "POST" and "uploads.github.com" in clean:
                uploads.append(clean + "?" + url.split("?", 1)[1])
                if len(uploads) == 1:
                    return 201, b'{"id":7}'
                return 500, b"manifest upload failed"
            return 500, b"unexpected"

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http):
            with self.assertRaises(SystemExit) as cm:
                publish_release.publish_github("alice/App", "v1.1.0", "1.1.0", "notes",
                                               [zip_path, manifest_path], "tok")
        self.assertIn("manifest 上传失败，需立即重试", str(cm.exception))

        gitee_attach = []

        def fake_gitee(method, url, *, headers=None, data=None, timeout=120):
            clean = url.split("?", 1)[0]
            if clean.endswith("/releases/tags/v1.1.0") and method == "GET":
                return 404, b"{}"
            if clean.endswith("/releases") and method == "POST":
                return 201, b'{"id":77,"assets":[]}'
            if clean.endswith("/releases/77/attach_files") and method == "POST":
                gitee_attach.append(data)
                return 201, b'{"id":6}'
            if "/contents/update" in clean:
                if method == "GET":
                    return 404, b"{}"
                return 500, b"commit failed"
            return 500, f"unexpected {method} {url}".encode()

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_gitee):
            with self.assertRaises(SystemExit) as cm:
                publish_release.publish_gitee("alice/App", "main", "v1.1.0", "1.1.0", "notes",
                                              zip_path, manifest_path, "update/latest.json", "App", "tok")
        self.assertIn("manifest 提交失败，需立即重试", str(cm.exception))
        self.assertEqual(len(gitee_attach), 1)

    def test_init_scaffold_includes_publish_workflow_ci_matrix_and_pyproject_version(self):
        self.assertEqual(self._init("--with-ci", "--version", "2.3.0"), 0)
        wf = self.target / ".github" / "workflows" / "publish-release.yml"
        self.assertTrue(wf.is_file())
        self.assertIn("UPDATE_SIGN_KEY", wf.read_text("utf-8"))
        self.assertIn("AUTOUPDATE_SIGN_KEY", wf.read_text("utf-8"))
        self.assertIn("Remove restored signing key", wf.read_text("utf-8"))
        self.assertIn("git add pyproject.toml", wf.read_text("utf-8"))
        ci = (self.target / ".github" / "workflows" / "ci.yml").read_text("utf-8")
        self.assertIn("concurrency:", ci)
        self.assertIn("timeout-minutes: 20", ci)
        self.assertIn("windows-latest", ci)
        self.assertIn('version = "2.3.0"', (self.target / "pyproject.toml").read_text("utf-8"))
        sec = (self.target / "SECURITY.md").read_text("utf-8")
        self.assertNotIn("`docs/`", sec)
        meta = json.loads((self.target / ".autoupdate-template.json").read_text("utf-8"))
        self.assertIn(".github/workflows/publish-release.yml", meta["files"])

    def test_publish_workflow_order_and_safety_guards(self):
        text = (init_project._ROOT / "examples" / "workflows" / "publish-release.yml").read_text("utf-8")
        self.assertIn("concurrency:", text)
        self.assertIn("group: publish-release", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("if: github.ref_type == 'branch'", text)
        self.assertIn("Validate release version is newer than current config", text)
        self.assertIn("parse_version(v) > parse_version(cur)", text)
        self.assertNotIn("git tag -f", text)
        self.assertNotIn("git push -f", text)
        self.assertIn("git ls-remote --tags origin", text)
        self.assertIn("refs/tags/${tag}:refs/tags/${tag}", text)
        self.assertIn("gh workflow run mirror-gitee.yml", text)
        order = [
            "Validate release version is newer than current config",
            "Sync version to config",
            "Commit version bump (no tag yet)",
            "Dry run release artifacts",
            "Publish to update sources",
            "Ensure release tag at version commit",
            "Trigger mirror workflow explicitly",
        ]
        positions = [text.index(name) for name in order]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(text.index("Dry run release artifacts"), text.index("Restore signing key from secret"))
        self.assertLess(text.index("Restore signing key from secret"), text.index("Publish to update sources"))
        for sha in ("11d5960a326750d5838078e36cf38b85af677262",
                    "a26af69be951a213d495a4c3e4e4022e16d87065",
                    "ea165f8d65b6e75b540449e92b4886f43607fa02"):
            self.assertIn(sha, text)
        self.assertIn('"pyinstaller==6.11.1"', text)
        try:
            import yaml  # type: ignore
        except Exception:
            yaml = None
        if yaml is not None:
            data = yaml.safe_load(text)
            self.assertIn("workflow_dispatch", data[True] if True in data else data.get("on", {}))

class SevenReviewInitPublishTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wau-seven-")
        self.tmp = Path(self._tmp.name)
        self.target = self.tmp / "NotesApp"
        (self.target / "keys").mkdir(parents=True)
        self.key = self.target / "keys" / "update_private.key"
        self.key.write_text(secrets.token_hex(32), "utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _init(self, *extra, version="1.0.0"):
        args = [
            "--app", "NotesApp", "--exe", "NotesApp.exe", "--version", version,
            "--github-repo", "alice/NotesApp", "--gitee-repo", "alice/NotesApp", "--branch", "main",
            "--sign-key", str(self.key), "--target", str(self.target), *extra,
        ]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = init_project.main(args)
        return rc, buf.getvalue()

    def _make_dist(self, version="1.0.0"):
        dist = self.target / "dist" / "NotesApp"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "NotesApp.exe").write_bytes(b"MZ notes app " + version.encode())
        return dist

    def _seed_github_releases(self, include_stable=True):
        releases = [
            {"tag_name": "v1.5.0-beta.1", "draft": False, "prerelease": True,
             "assets": [{"id": 1, "name": "latest-beta.json"}]},
            {"tag_name": "v1.6.0", "draft": False, "prerelease": False, "assets": []},
        ]
        if include_stable:
            releases.append({"tag_name": "v1.4.3", "draft": False, "prerelease": False,
                             "assets": [{"id": 2, "name": "latest.json"}]})
        return releases

    def test_github_online_versions_filters_manifest_and_paginates(self):
        pages = {1: self._seed_github_releases(include_stable=True), 2: []}
        urls = []

        def fake_http(method, url, **kw):
            urls.append(url)
            if "/releases/assets/1" in url:
                return 200, b'{"version":"1.5.0-beta.1"}'
            if "/releases/assets/2" in url:
                return 200, b'{"version":"1.4.3"}'
            if "/releases?per_page=100" in url:
                page = int(url.rsplit("page=", 1)[1])
                return 200, json.dumps(pages.get(page, [])).encode()
            return 500, b"unexpected"

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http):
            stable_versions = publish_release._github_online_versions("alice/NotesApp", "tok", "latest.json")
            beta_versions = publish_release._github_online_versions("alice/NotesApp", "tok", "latest-beta.json")
        self.assertEqual(stable_versions, ["1.4.3"])
        self.assertEqual(beta_versions, ["1.5.0-beta.1"])
        self.assertTrue(any("page=1" in u for u in urls))
        self.assertTrue(any("assets/1" not in u and "latest.json" not in u for u in urls))

        # 分页：第一页 100 条（无稳定 manifest），第二页才有 v1.6.0 的 latest.json
        page1 = [{"tag_name": f"v0.{i}.0", "draft": True, "prerelease": False, "assets": []} for i in range(100)]
        page2 = [{"tag_name": "v1.6.0", "draft": False, "prerelease": False,
                  "assets": [{"id": 9, "name": "latest.json"}]}]
        calls = []

        def fake_paged(method, url, **kw):
            calls.append(url)
            if "/releases/assets/9" in url:
                return 200, b'{"version":"1.6.0"}'
            if "/releases?" in url:
                page = int(url.rsplit("page=", 1)[1])
                return 200, json.dumps(page1 if page == 1 else page2).encode()
            return 500, b"unexpected"

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_paged):
            self.assertEqual(publish_release._github_online_versions("alice/NotesApp", "tok", "latest.json"),
                             ["1.6.0"])
        self.assertTrue(any("page=2" in u for u in calls))

    def test_stable_release_1_4_4_not_blocked_by_beta_1_5_0(self):
        self._init(version="1.4.3")
        self._make_dist("1.4.4")
        cfg_path = self.target / "autoupdate.json"
        self.assertEqual(bump_version.main(["1.4.4", "--config", str(cfg_path)]), 0)
        cfg = json.loads(cfg_path.read_text("utf-8"))
        cfg["sources"] = [cfg["sources"][0]]
        cfg["sources"][0]["manifest_url"] = "https://github.com/alice/NotesApp/releases/latest/download/latest.json"
        cfg["sources"][0]["out"] = str(self.target / "release" / "github")
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")

        def fake_http(method, url, **kw):
            if "/releases/assets/1" in url:
                return 200, b'{"version":"1.5.0-beta.1"}'
            if "/releases/assets/2" in url:
                return 200, b'{"version":"1.4.3"}'
            if "/releases?per_page=100" in url:
                return 200, json.dumps(self._seed_github_releases(include_stable=True)).encode()
            if "github.com/alice/NotesApp/releases/latest/download/latest.json" in url:
                return 404, b"{}"
            return 500, b"unexpected"

        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "tok"}), \
                mock.patch.object(publish_release, "_http_request", side_effect=fake_http), \
                mock.patch.object(publish_release, "publish_github") as pub, \
                mock.patch.object(publish_release, "_verify_github_release"), \
                contextlib.redirect_stdout(io.StringIO()) as buf:
            rc = publish_release.main(["--config", str(cfg_path), "--version", "1.4.4"])
        self.assertEqual(rc, 0, buf.getvalue())
        pub.assert_called_once()
        self.assertIn("v1.4.4", pub.call_args.args[1])

    def test_publish_preflight_validates_zip_url_and_time_before_any_build(self):
        self._init(version="1.0.0")
        self._make_dist("1.1.0")
        cfg_path = self.target / "autoupdate.json"
        self.assertEqual(bump_version.main(["1.1.0", "--config", str(cfg_path)]), 0)
        cfg = json.loads(cfg_path.read_text("utf-8"))
        cfg["sources"][1]["zip_url_base"] = "https://gitee.com/alice/NotesApp/releases/download/{bad}"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
        with self.assertRaises(SystemExit) as cm:
            publish_release.main(["--config", str(cfg_path), "--version", "1.1.0", "--dry-run", "--offline-check"])
        self.assertIn("不支持的占位符", str(cm.exception))
        for rel in ("release", "release/github", "release/gitee"):
            self.assertFalse((self.target / rel).exists(), rel)

        cfg["sources"][1]["zip_url_base"] = "https://gitee.com/alice/NotesApp/releases/download/{tag}"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
        with self.assertRaises(SystemExit) as cm:
            publish_release.main(["--config", str(cfg_path), "--version", "1.1.0", "--dry-run",
                                  "--offline-check", "--expires", "bad-time"])
        self.assertIn("非法的 --expires", str(cm.exception))
        with self.assertRaises(SystemExit) as cm:
            publish_release.main(["--config", str(cfg_path), "--version", "1.1.0", "--dry-run",
                                  "--offline-check", "--min-version", "9.9.9"])
        self.assertIn("不能高于 --version", str(cm.exception))
        self.assertFalse((self.target / "release").exists())

    def test_publish_workflow_notes_conditional_and_config_vars(self):
        text = (init_project._ROOT / "examples" / "workflows" / "publish-release.yml").read_text("utf-8")
        self.assertNotIn('--notes "$env:NOTES"', text)
        self.assertIn("IsNullOrWhiteSpace($env:NOTES)", text)
        self.assertIn("留空保留线上已有 Release 说明", text)
        self.assertIn('--config', text)
        self.assertIn('CONFIG_JSON: autoupdate.json', text)
        self.assertIn("bump_version.py \"$env:VERSION\" --config \"$env:CONFIG_JSON\"", text)

    def test_init_config_prefix_with_ci_parameterizes_workflow_security_readme(self):
        rc, _ = self._init("--config-prefix", "beta", "--with-ci")
        self.assertEqual(rc, 0)
        wf = (self.target / ".github" / "workflows" / "publish-release.yml").read_text("utf-8")
        self.assertIn("CONFIG_JSON: autoupdate-beta.json", wf)
        self.assertIn("CLIENT_CONFIG: autoupdate_config_beta.py", wf)
        self.assertNotIn("autoupdate.json", wf)
        self.assertNotIn("autoupdate_config.py", wf)
        self.assertIn("bump_version.py \"$env:VERSION\" --config \"$env:CONFIG_JSON\"", wf)
        self.assertIn("'--config', \"$env:CONFIG_JSON\"", wf)
        sec = (self.target / "SECURITY.md").read_text("utf-8")
        self.assertIn("autoupdate-beta.json", sec)
        self.assertIn("autoupdate_config_beta.py", sec)
        self.assertIn("AUTOUPDATE_BETA.md", sec)
        self.assertNotIn("`autoupdate_config.py`", sec)
        readme = (self.target / "README.md").read_text("utf-8")
        self.assertIn("autoupdate-beta.json", readme)
        self.assertIn("autoupdate_config_beta.py", readme)
        self.assertIn("AUTOUPDATE_BETA.md", readme)
        guide = (self.target / "AUTOUPDATE_BETA.md").read_text("utf-8")
        self.assertIn("autoupdate-beta.json", guide)
        self.assertIn("latest-beta.json", guide)
        self.assertNotIn("latest.json", guide)
        ci = (self.target / ".github" / "workflows" / "ci.yml").read_text("utf-8")
        self.assertIn('python-version: ["3.11", "3.12"]', ci)
        self.assertIn("coverage", ci)
        self.assertIn("--fail-under=80", ci)
        # 模拟 workflow 的 Validate release version python 片段（读取实际 beta 配置）
        script = (
            "import json,os,sys; sys.path.insert(0,'updater'); from app_updater import VERSION_RE, parse_version; "
            "v=os.environ['VERSION'].strip().lstrip('vV'); p=os.environ['CONFIG_JSON']; "
            "cur=str(json.load(open(p,encoding='utf-8'))['app']['version']).strip(); "
            "assert VERSION_RE.match(v), 'bad'; assert parse_version(v) > parse_version(cur), 'not newer'; "
            "print('version ok:', v, '>', cur)"
        )
        env = {**os.environ, "VERSION": "1.0.1", "CONFIG_JSON": "autoupdate-beta.json"}
        proc = subprocess.run([sys.executable, "-c", script], cwd=str(self.target), env=env,
                              capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("version ok: 1.0.1 > 1.0.0", proc.stdout)

    def test_init_branch_validation_and_upgrade_print_only_with_local_changes(self):
        with self.assertRaises(SystemExit):
            self._init("--branch", "../evil")
        with self.assertRaises(SystemExit):
            self._init("--branch", "/abs")
        rc, _ = self._init("--with-ci")
        self.assertEqual(rc, 0)
        local = self.target / "updater" / "app_updater.py"
        local.write_text(local.read_text("utf-8") + "\n# local change\n", "utf-8")
        before = local.read_text("utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = init_project.main(["--target", str(self.target), "--upgrade", "--print-only"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("将保留本地修改", out)
        self.assertIn("app_updater.py", out)
        self.assertEqual(local.read_text("utf-8"), before)

    def test_gitee_commit_manifest_refreshes_sha_on_conflict(self):
        manifest = self.tmp / "latest.json"
        manifest.write_text('{"version":"1.1.0"}', "utf-8")
        puts = []
        gets = {"n": 0}

        def fake_req(method, repo, path, token, *, params=None, form=None, data=None, headers=None):
            if method == "GET" and path.startswith("contents/"):
                gets["n"] += 1
                if gets["n"] == 1:
                    return 200, json.dumps({"sha": "oldsha", "content": base64.b64encode(b'{"version":"1.0.0"}').decode()}).encode()
                return 200, json.dumps({"sha": "newsha", "content": base64.b64encode(b'{"version":"1.0.0"}').decode()}).encode()
            if method == "PUT":
                puts.append(dict(form or {}))
                if len(puts) == 1:
                    return 409, b'{"message":"sha mismatch"}'
                return 200, b'{"content":{"sha":"newsha"}}'
            return 500, b"unexpected"

        with mock.patch.object(publish_release, "_gitee_req", side_effect=fake_req), \
                mock.patch.object(publish_release.time, "sleep"):
            publish_release._gitee_commit_manifest("alice/NotesApp", "main", "update/latest.json",
                                                   manifest, "NotesApp", "v1.1.0", "tok")
        self.assertEqual(len(puts), 2)
        self.assertEqual(puts[0]["sha"], "oldsha")
        self.assertEqual(puts[1]["sha"], "newsha")

    def test_github_list_paginated_and_restore_failure_message(self):
        def fake_list(method, url, **kw):
            page = int(url.rsplit("page=", 1)[1])
            if page == 1:
                return 200, json.dumps([{"id": i} for i in range(100)]).encode()
            return 200, json.dumps([{"id": 100}]).encode()

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_list):
            items = publish_release._github_list_paginated("https://api.github.com/x/assets", {}, "list")
        self.assertEqual(len(items), 101)

        zip_path = self.tmp / "App-1.1.0.zip"
        zip_path.write_bytes(b"PKnew")
        manifest_path = self.tmp / "latest.json"
        manifest_path.write_text('{"version":"1.1.0"}', "utf-8")
        requests = []

        def fake_http(method, url, *, headers=None, data=None, timeout=120):
            requests.append((method, url, data))
            clean = url.split("?", 1)[0]
            if method == "GET" and clean.endswith("/releases/tags/v1.1.0"):
                return 200, b'{"id":99}'
            if method == "PATCH" and clean.endswith("/releases/99"):
                return 200, b'{"id":99}'
            if method == "GET" and clean.endswith("/releases/99/assets"):
                return 200, json.dumps([{"id": 7, "name": "App-1.1.0.zip"}]).encode()
            if method == "GET" and clean.endswith("/releases/assets/7"):
                return 200, b"PKold"
            if method == "DELETE" and clean.endswith("/releases/assets/7"):
                return 204, b""
            if method == "POST" and "uploads.github.com" in clean:
                return 500, b"upload failed"
            return 500, b"unexpected"

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http), \
                mock.patch.object(publish_release.time, "sleep"):
            with self.assertRaises(SystemExit) as cm:
                publish_release.publish_github("alice/NotesApp", "v1.1.0", "1.1.0", None,
                                               [zip_path], "tok")
        self.assertIn("需立即重试同版本发布", str(cm.exception))
        # 上传失败后尝试恢复旧附件 2 次
        posts = [r for r in requests if r[0] == "POST" and "uploads.github.com" in r[1]]
        self.assertEqual(len(posts), 3)

    def test_retry_after_date_and_verify_manifest_no_retry_stacking(self):
        from datetime import datetime, timedelta, timezone
        from email.utils import format_datetime
        future = datetime.now(timezone.utc) + timedelta(seconds=5)
        parsed = publish_release._parse_retry_after(format_datetime(future, usegmt=True))
        self.assertGreater(parsed, 0)
        self.assertLessEqual(parsed, 6)
        self.assertEqual(publish_release._parse_retry_after("12"), 12.0)
        self.assertEqual(publish_release._parse_retry_after("garbage"), 0.0)
        manifest = self.tmp / "latest.json"
        manifest.write_text('{"version":"1.1.0","sha256":"a","size":1}', "utf-8")
        calls = []

        def fake_http(*args, **kw):
            calls.append(kw)
            return 500, b"err"

        with mock.patch.object(publish_release, "_http_request", side_effect=fake_http), \
                mock.patch.object(publish_release.time, "sleep"):
            with self.assertRaises(SystemExit):
                publish_release._verify_manifest_url("https://example.com/latest.json", manifest, attempts=2)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(c.get("retries") == 1 for c in calls))

    def test_mirror_workflow_no_force_and_docs_canonical(self):
        root = init_project._ROOT
        mirror_path = root / ".github" / "workflows" / "mirror-gitee.yml"
        if not mirror_path.is_file():
            self.skipTest("仅模板仓库校验 .github/workflows/mirror-gitee.yml")
        mirror = mirror_path.read_text("utf-8")
        code_lines = [ln for ln in mirror.splitlines() if not ln.strip().startswith("#")]
        self.assertNotIn("--force", "\n".join(code_lines))
        self.assertIn("git ls-remote gitee", mirror)
        self.assertIn("::error::未配置 GITEE_SSH_KEY", mirror)
        self.assertIn("拒绝强制覆盖", mirror)
        main_ci = (root / ".github" / "workflows" / "ci.yml").read_text("utf-8")
        self.assertIn("coverage", main_ci)
        self.assertIn("--fail-under=80", main_ci)


class FinalQaFixTests(unittest.TestCase):
    """v1.4.7 质检整改回归：占位符下载地址、URL 脱敏、--source 校验、pyproject 同步保真。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="wau-qa-")
        self.tmp = Path(self._tmp.name)
        self.target = self.tmp / "NotesApp"
        (self.target / "keys").mkdir(parents=True)
        (self.target / "keys" / "update_private.key").write_text(secrets.token_hex(32), "utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _init(self, *extra):
        return init_project.main([
            "--app", "NotesApp", "--exe", "NotesApp.exe", "--version", "1.0.0",
            "--github-repo", "alice/NotesApp", "--gitee-repo", "alice/NotesApp",
            "--branch", "main", "--sign-key", str(self.target / "keys" / "update_private.key"),
            "--target", str(self.target), *extra,
        ])

    def _make_dist(self, version="1.0.0"):
        dist = self.target / "dist" / "NotesApp"
        dist.mkdir(parents=True, exist_ok=True)
        (dist / "NotesApp.exe").write_bytes(b"MZ notes app " + version.encode())

    def test_zip_url_base_name_placeholder_not_duplicated(self):
        # {name} 已经是完整文件名时不能再追加一次 zip 文件名
        self.assertEqual(self._init(), 0)
        self._make_dist("1.1.0")
        self.assertEqual(bump_version.main(["1.1.0", "--config", str(self.target / "autoupdate.json")]), 0)
        cfg_path = self.target / "autoupdate.json"
        cfg = json.loads(cfg_path.read_text("utf-8"))
        for src in cfg["sources"]:
            if src["name"] == "gitee":
                src["zip_url_base"] = "https://downloads.example.com/releases/{version}/{name}"
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
        self.assertEqual(publish_release.main([
            "--config", str(cfg_path), "--version", "1.1.0", "--source", "gitee", "--dry-run",
        ]), 0)
        manifest = json.loads((self.target / "release" / "gitee" / "latest.json").read_text("utf-8"))
        self.assertEqual(
            manifest["url"],
            "https://downloads.example.com/releases/1.1.0/NotesApp-1.1.0-win64.zip",
        )
        # 直接调用 make_release --url-base 同样不重复
        out = self.tmp / "direct"
        self.assertEqual(make_release.main([
            "--app", "NotesApp", "--version", "2.0.0", "--exe", "NotesApp.exe",
            "--src", str(self.target / "dist" / "NotesApp"),
            "--out", str(out), "--url-base", "https://downloads.example.com/{version}/{name}",
        ]), 0)
        direct = json.loads((out / "latest.json").read_text("utf-8"))
        self.assertEqual(direct["url"], "https://downloads.example.com/2.0.0/NotesApp-2.0.0-win64.zip")

    def test_direct_url_base_directory_prefix_still_appends_filename(self):
        self._make_dist("1.0.0")
        out = self.tmp / "prefix"
        self.assertEqual(make_release.main([
            "--app", "NotesApp", "--version", "1.0.0", "--exe", "NotesApp.exe",
            "--src", str(self.target / "dist" / "NotesApp"),
            "--out", str(out), "--url-base", "https://downloads.example.com/files/",
        ]), 0)
        manifest = json.loads((out / "latest.json").read_text("utf-8"))
        self.assertEqual(manifest["url"], "https://downloads.example.com/files/NotesApp-1.0.0-win64.zip")

    def test_http_error_log_redacts_userinfo_and_ipv6_keeps_brackets(self):
        self.assertEqual(
            publish_release._redact_url("https://alice:s3cr3t@example.com/a/b?token=x#frag"),
            "https://example.com/a/b",
        )
        self.assertEqual(publish_release._redact_url("https://[::1]:8443/a/b?token=x"), "https://[::1]:8443/a/b")
        self.assertEqual(au._redact("https://alice:s3cr3t@example.com/a/b?token=x"), "https://example.com/a/b")
        self.assertEqual(au._redact("https://[::1]:8443/a/b?token=x"), "https://[::1]:8443/a/b")
        with mock.patch.object(publish_release.urllib.request, "urlopen", side_effect=OSError("boom")):
            with self.assertRaises(SystemExit) as cm:
                publish_release._http_request(
                    "GET", "https://alice:s3cr3t@example.com/latest.json?token=TOPSECRET#f", retries=1,
                )
        msg = str(cm.exception)
        self.assertNotIn("s3cr3t", msg)
        self.assertNotIn("alice", msg)
        self.assertNotIn("TOPSECRET", msg)
        self.assertIn("https://example.com/latest.json", msg)

    def test_empty_source_selection_and_non_object_sources_fail_loudly(self):
        self.assertEqual(self._init(), 0)
        self._make_dist("1.0.0")
        cfg_path = self.target / "autoupdate.json"
        with self.assertRaises(SystemExit) as cm:
            publish_release.main(["--config", str(cfg_path), "--version", "1.0.0", "--source", "", "--dry-run"])
        self.assertIn("未选择任何有效源", str(cm.exception))
        with self.assertRaises(SystemExit) as cm2:
            publish_release.main(["--config", str(cfg_path), "--version", "1.0.0", "--source", ",", "--dry-run"])
        self.assertIn("未选择任何有效源", str(cm2.exception))
        cfg = json.loads(cfg_path.read_text("utf-8"))
        cfg["sources"] = ["github"]
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), "utf-8")
        with self.assertRaises(SystemExit) as cm3:
            publish_release.main(["--config", str(cfg_path), "--version", "1.0.0", "--source", "all", "--dry-run"])
        self.assertIn("每一项必须是对象", str(cm3.exception))

    def test_generated_project_self_test_runs_from_project_root(self):
        # 工程根目录存在 autoupdate.json 时，self_test 不能被其 app.exe 干扰
        self.assertEqual(self._init("--with-ci"), 0)
        res = subprocess.run([sys.executable, str(self.target / "tools" / "self_test.py")],
                             cwd=str(self.target), capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stdout[-500:] + res.stderr[-500:])

    def test_bump_pyproject_preserves_trailing_comment_and_crlf(self):
        text = '[project]\r\nname = "NotesApp"\r\nversion = "1.0.0"  # keep me\r\nlicense = "MIT"\r\n'
        rendered = bump_version._render_pyproject_version(text, "1.2.0")
        self.assertEqual(
            rendered,
            '[project]\r\nname = "NotesApp"\r\nversion = "1.2.0"  # keep me\r\nlicense = "MIT"\r\n',
        )


if __name__ == "__main__":
    unittest.main()
