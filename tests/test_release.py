import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for p in (str(_ROOT / "updater"), str(_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_updater as au
import bump_version
import keygen
import make_release


class MakeReleaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="release-test-")
        self.tmp = Path(self._tmp.name)
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)  # 避免误读目标工程根目录的 autoupdate.json
        self.dist = self.tmp / "dist"
        self.dist.mkdir()
        (self.dist / "MyApp.exe").write_bytes(b"MZ" + b"\x00" * 100)
        (self.dist / "data.bin").write_bytes(b"payload")
        self.out = self.tmp / "release"
        self.keyfile = self.tmp / "keys" / "update_private.key"
        with contextlib.redirect_stdout(io.StringIO()):
            keygen.main(["--out", str(self.keyfile)])
        self.seed = bytes.fromhex(self.keyfile.read_text("utf-8").strip())
        self.pub = au.ed25519_publickey(self.seed)

    def tearDown(self):
        os.chdir(self._old_cwd)
        self._tmp.cleanup()

    def run_release(self, *extra, expect_fail=False):
        argv = [
            "--app", "MyApp",
            "--version", "1.2.0",
            "--src", str(self.dist),
            "--out", str(self.out),
            *extra,
        ]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = make_release.main(argv)
        except SystemExit as exc:
            if not expect_fail:
                raise
            return None, str(exc), buf.getvalue()
        if expect_fail:
            self.fail(f"预期失败但成功: {buf.getvalue()}")
        return rc, "", buf.getvalue()

    def test_signed_release_and_client_verify(self):
        rc, _, out = self.run_release("--sign-key", str(self.keyfile))
        self.assertEqual(rc, 0)
        manifest = json.loads((self.out / "latest.json").read_text("utf-8"))
        self.assertEqual(manifest["version"], "1.2.0")
        self.assertEqual(manifest["key_id"], au.public_key_id(self.pub))
        self.assertTrue(au.ed25519_verify(
            self.pub, au.canonical_manifest_bytes(manifest), bytes.fromhex(manifest["signature"])
        ))
        zip_path = self.out / manifest["url"]
        self.assertTrue(zip_path.is_file())
        with zipfile.ZipFile(zip_path) as zf:
            self.assertIn("MyApp.exe", zf.namelist())
        self.assertIn("signed: key_id=", out)

    def test_unsigned_release_warns(self):
        rc, _, out = self.run_release()
        self.assertEqual(rc, 0)
        manifest = json.loads((self.out / "latest.json").read_text("utf-8"))
        self.assertNotIn("signature", manifest)
        self.assertIn("未签名 manifest", out)

    def test_invalid_version_rejected(self):
        for bad in ["v", "", "1.2", "..", "1.2.3/../../x", "1.2.3\\x"]:
            with self.subTest(version=bad), self.assertRaises(SystemExit):
                make_release.main([
                    "--app", "MyApp", "--version", bad, "--src", str(self.dist), "--out", str(self.out)
                ])

    def test_optional_v_prefix_normalized(self):
        rc, _, _ = self.run_release("--version", "v1.3.0")
        self.assertEqual(rc, 0)
        self.assertTrue((self.out / "MyApp-1.3.0-win64.zip").is_file())
        self.assertEqual(json.loads((self.out / "latest.json").read_text("utf-8"))["version"], "1.3.0")

    def test_invalid_app_and_manifest_name_rejected(self):
        for argv in (
            ["--app", "My App", "--version", "1.2.0", "--src", str(self.dist)],
            ["--app", "../x", "--version", "1.2.0", "--src", str(self.dist)],
            ["--app", "MyApp", "--version", "1.2.0", "--src", str(self.dist), "--manifest-name", "../x.json"],
            ["--app", "MyApp", "--version", "1.2.0", "--src", str(self.dist), "--min-version", "bad"],
        ):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                make_release.main(argv + ["--out", str(self.out)])

    def test_non_exe_src_rejected(self):
        txt = self.tmp / "notes.txt"
        txt.write_text("x", "utf-8")
        with self.assertRaises(SystemExit):
            make_release.main(["--app", "MyApp", "--version", "1.2.0", "--src", str(txt), "--out", str(self.out)])
        empty = self.tmp / "emptydir"
        empty.mkdir()
        with self.assertRaises(SystemExit):
            make_release.main(["--app", "MyApp", "--version", "1.2.0", "--src", str(empty), "--out", str(self.out)])

    def test_exe_mismatch_rejected(self):
        with self.assertRaises(SystemExit):
            make_release.main([
                "--app", "MyApp", "--version", "1.2.0", "--src", str(self.dist),
                "--exe", "Other.exe", "--out", str(self.out),
            ])

    def test_output_cleanup_and_downgrade_guard(self):
        self.run_release()
        old_dummy = self.out / "MyApp-0.9.0-win64.zip"
        old_dummy.write_bytes(b"old")
        # 同版本重发默认拒绝，--republish 显式允许
        _, msg, _ = self.run_release(expect_fail=True)
        self.assertIn("同版本", msg)
        rc, _, _ = self.run_release("--republish")
        self.assertEqual(rc, 0)
        # 1.1.0 < 1.2.0：默认拒绝回退；--force 已弃用为同版本重发语义，不能绕过降级
        _, msg, _ = self.run_release("--version", "1.1.0", expect_fail=True)
        self.assertIn("拒绝版本回退", msg)
        _, msg, _ = self.run_release("--version", "1.1.0", "--force", expect_fail=True)
        self.assertIn("拒绝版本回退", msg)
        # 只有显式 --allow-downgrade 才允许，并清理旧 zip
        rc, _, out = self.run_release("--version", "1.1.0", "--allow-downgrade")
        self.assertEqual(rc, 0)
        self.assertIn("显式允许版本回退", out)
        zips = sorted(p.name for p in self.out.glob("MyApp-*.zip"))
        self.assertEqual(zips, ["MyApp-1.1.0-win64.zip"])
        self.assertFalse(old_dummy.exists())

    def test_key_id_option_removed_and_key_id_is_fingerprint(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            make_release.main([
                "--app", "MyApp", "--version", "1.2.0", "--src", str(self.dist),
                "--out", str(self.out), "--sign-key", str(self.keyfile),
                "--key-id", "deadbeefdeadbeef",
            ])
        rc, _, _ = self.run_release("--sign-key", str(self.keyfile))
        self.assertEqual(rc, 0)
        manifest = json.loads((self.out / "latest.json").read_text("utf-8"))
        self.assertEqual(manifest["key_id"], au.public_key_id(self.pub))

    def test_exclusions_and_warning(self):
        (self.dist / "MyApp.pdb").write_bytes(b"pdb")
        (self.dist / "__pycache__").mkdir()
        (self.dist / "__pycache__" / "x.pyc").write_bytes(b"x")
        (self.dist / "config.json").write_text("{}", "utf-8")
        (self.dist / "custom.tmpdata").write_bytes(b"x")
        rc, _, out = self.run_release("--exclude", "*.tmpdata")
        self.assertEqual(rc, 0)
        with zipfile.ZipFile(self.out / "MyApp-1.2.0-win64.zip") as zf:
            names = sorted(zf.namelist())
        self.assertEqual(names, ["MyApp.exe", "config.json", "data.bin"])
        self.assertIn("疑似配置/数据文件", out)

    def test_url_base_validation_and_gitee_limit(self):
        for bad in ["ftp://example.com/x", "https://example.com/x?y=1", "not a url"]:
            _, msg, _ = self.run_release("--url-base", bad, expect_fail=True)
            self.assertIn("--url-base", msg)
        rc, _, _ = self.run_release("--url-base", "https://example.com/releases/download/v1.2.0")
        self.assertEqual(rc, 0)
        m = json.loads((self.out / "latest.json").read_text("utf-8"))
        self.assertEqual(m["url"], "https://example.com/releases/download/v1.2.0/MyApp-1.2.0-win64.zip")

        old_limit = make_release.GITEE_MAX_FILE_BYTES
        make_release.GITEE_MAX_FILE_BYTES = 10
        try:
            _, msg, _ = self.run_release(
                "--out", str(self.tmp / "release_gitee"),
                "--url-base", "https://gitee.com/u/r/releases/download/v1.2.0",
                expect_fail=True,
            )
            self.assertIn("100MB", msg)
        finally:
            make_release.GITEE_MAX_FILE_BYTES = old_limit



    def test_semver_prerelease_release_order(self):
        rc, _, _ = self.run_release("--version", "1.2.0-beta.1")
        self.assertEqual(rc, 0)
        # 1.2.0-beta.2 > 1.2.0-beta.1，应允许
        rc, _, _ = self.run_release("--version", "1.2.0-beta.2")
        self.assertEqual(rc, 0)
        # 正式版 1.2.0 > 任意 1.2.0 预发布
        rc, _, _ = self.run_release("--version", "1.2.0")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads((self.out / "latest.json").read_text("utf-8"))["version"], "1.2.0")

    def test_min_version_above_version_rejected(self):
        _, msg, _ = self.run_release("--version", "1.2.0", "--min-version", "1.3.0", expect_fail=True)
        self.assertIn("--min-version", msg)
        rc, _, _ = self.run_release("--version", "1.2.0", "--min-version", "1.2.0-beta.1")
        self.assertEqual(rc, 0)

    def test_manifest_size_and_client_limits_enforced(self):
        _, msg, _ = self.run_release("--notes", "x" * (make_release.MAX_MANIFEST_BYTES + 10), expect_fail=True)
        self.assertIn("manifest 大小", msg)

        old_entries = make_release.MAX_EXTRACT_ENTRIES
        make_release.MAX_EXTRACT_ENTRIES = 1
        try:
            _, msg, _ = self.run_release(expect_fail=True)
            self.assertIn("条目数", msg)
        finally:
            make_release.MAX_EXTRACT_ENTRIES = old_entries

        old_bytes = make_release.MAX_EXTRACT_BYTES
        make_release.MAX_EXTRACT_BYTES = 1
        try:
            _, msg, _ = self.run_release(expect_fail=True)
            self.assertIn("总大小", msg)
        finally:
            make_release.MAX_EXTRACT_BYTES = old_bytes

    def test_safe_order_keeps_old_manifest_and_zip_when_manifest_replace_fails(self):
        self.run_release()
        old_manifest = (self.out / "latest.json").read_bytes()
        old_zip = self.out / "MyApp-1.2.0-win64.zip"
        self.assertTrue(old_zip.is_file())
        real_replace = os.replace

        def flaky_replace(src, dst):
            if str(dst).endswith("latest.json"):
                raise OSError("simulated crash before manifest replace")
            return real_replace(src, dst)

        with mock.patch.object(make_release.os, "replace", side_effect=flaky_replace):
            with self.assertRaises(OSError):
                make_release.main([
                    "--app", "MyApp", "--version", "1.3.0", "--src", str(self.dist),
                    "--out", str(self.out),
                ])
        self.assertEqual((self.out / "latest.json").read_bytes(), old_manifest)
        self.assertTrue(old_zip.is_file())
        self.assertEqual(json.loads((self.out / "latest.json").read_text("utf-8"))["version"], "1.2.0")

    def test_single_file_src_exclude_rejected(self):
        exe = self.dist / "MyApp.exe"
        with self.assertRaises(SystemExit) as cm:
            make_release.main([
                "--app", "MyApp", "--version", "1.2.0", "--src", str(exe),
                "--out", str(self.out), "--exclude", "MyApp.exe",
            ])
        self.assertIn("--exclude", str(cm.exception))

    def test_symlink_in_src_rejected(self):
        outside = self.tmp / "outside.txt"
        outside.write_text("secret", "utf-8")
        link = self.dist / "linked.txt"
        try:
            os.symlink(outside, link)
        except (OSError, NotImplementedError):
            self.skipTest("当前平台无法创建符号链接")
        _, msg, _ = self.run_release(expect_fail=True)
        self.assertIn("符号链接", msg)

    def test_published_at_utc_and_expires_fields(self):
        rc, _, _ = self.run_release(
            "--published-at", "2026-12-21T08:00:00+08:00",
            "--expires", "2099-01-01T00:00:00Z",
        )
        self.assertEqual(rc, 0)
        manifest = json.loads((self.out / "latest.json").read_text("utf-8"))
        self.assertEqual(manifest["published_at"], "2026-12-21T00:00:00Z")
        self.assertEqual(manifest["expires"], "2099-01-01T00:00:00Z")
        self.assertRegex(manifest["published_at"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        # 缺少时区的时间戳拒绝，避免本地时区歧义
        for flag in ("--published-at", "--expires"):
            _, msg, _ = self.run_release(flag, "2026-12-21T08:00:00", expect_fail=True)
            self.assertIn("时区", msg)

    def test_exe_name_shared_validation_rejects_reserved_and_edges(self):
        self.assertIs(make_release.validate_exe_name, au.validate_exe_name)
        for bad in ("CON.exe", "NUL.exe", "COM1.exe", " MyApp.exe", "MyApp.exe ", "MyApp.exe.", "a/b.exe", "MyApp.txt"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                au.validate_exe_name(bad)
        for good in ("MyApp.exe", "My.App-2.exe", "应用.exe"):
            self.assertEqual(au.validate_exe_name(good), good)
        for bad in ("CON.exe", "LPT1.exe", " MyApp.exe", "MyApp.exe "):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                make_release.main([
                    "--app", "MyApp", "--version", "1.2.0", "--src", str(self.dist),
                    "--exe", bad, "--out", str(self.out),
                ])


class SixReviewReleaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="release-six-")
        self.tmp = Path(self._tmp.name)
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)
        self.dist = self.tmp / "dist"
        self.dist.mkdir()
        (self.dist / "MyApp.exe").write_bytes(b"MZ" + b"\x00" * 100)
        self.out = self.tmp / "release"
        self.keyfile = self.tmp / "keys" / "update_private.key"
        with contextlib.redirect_stdout(io.StringIO()):
            keygen.main(["--out", str(self.keyfile)])

    def tearDown(self):
        os.chdir(self._old_cwd)
        self._tmp.cleanup()

    def run_release(self, *extra, expect_fail=False):
        argv = ["--app", "MyApp", "--version", "1.2.0", "--src", str(self.dist), "--out", str(self.out), *extra]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = make_release.main(argv)
        except SystemExit as exc:
            if not expect_fail:
                raise
            return None, str(exc), buf.getvalue()
        if expect_fail:
            self.fail(f"预期失败但成功: {buf.getvalue()}")
        return rc, "", buf.getvalue()

    def test_manifest_name_shared_validation_and_reserved_rejected(self):
        for bad in ("CON.json", "latest .json", "latest.json ", "../x.json", "a/b.json"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                make_release.main([
                    "--app", "MyApp", "--version", "1.2.0", "--src", str(self.dist),
                    "--manifest-name", bad, "--out", str(self.out),
                ])

    def test_expires_must_be_future_with_margin_and_after_published(self):
        _, msg, _ = self.run_release("--expires", "2000-01-01T00:00:00Z", expect_fail=True)
        self.assertIn("至少 1 小时", msg)
        # 在 1 小时余量内也拒绝
        from datetime import datetime, timedelta, timezone
        soon = (datetime.now(timezone.utc) + timedelta(minutes=5)).replace(microsecond=0)
        _, msg, _ = self.run_release("--expires", soon.isoformat(), expect_fail=True)
        self.assertIn("至少 1 小时", msg)
        # expires 早于 published_at 拒绝（published_at 过去但 expires 在 1h 后）
        now = datetime.now(timezone.utc).replace(microsecond=0)
        pub = (now + timedelta(hours=3)).isoformat()
        exp = (now + timedelta(hours=2)).isoformat()
        _, msg, _ = self.run_release("--published-at", pub, "--expires", exp, expect_fail=True)
        self.assertIn("必须晚于 --published-at", msg)

    def test_url_base_http_warns_and_fail_on_sensitive(self):
        (self.dist / "config.json").write_text("{}", "utf-8")
        rc, _, out = self.run_release("--url-base", "http://example.com/updates")
        self.assertEqual(rc, 0)
        self.assertIn("--url-base 使用明文 http://", out)
        self.assertIn("疑似配置/数据文件", out)
        self.out = self.tmp / "release2"
        _, msg, _ = self.run_release("--fail-on-sensitive", expect_fail=True)
        self.assertIn("--fail-on-sensitive", msg)
        self.assertFalse((self.out / "latest.json").exists())

    def test_secret_files_always_rejected_even_without_fail_flag(self):
        for name in ("update_private.key", ".env", ".env.local", "private.pem", "id_rsa",
                     "update_private.key.bak.20261222120000", "keys/update_private.key"):
            target = self.dist / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("SECRET", "utf-8")
            with self.subTest(name=name):
                _, msg, _ = self.run_release(expect_fail=True)
                self.assertIn("拒绝打包", msg)
                self.assertFalse((self.out / "latest.json").exists())
            target.unlink()
            if target.parent != self.dist:
                target.parent.rmdir()

    def test_keygen_windows_uses_icacls_and_acl_failure_warns(self):
        fake = mock.Mock(returncode=0)
        with mock.patch.object(keygen.os, "name", "nt"), mock.patch.dict(os.environ, {"USERNAME": "alice"}), \
                mock.patch.object(keygen.subprocess, "run", return_value=fake) as run:
            self.assertTrue(keygen.restrict_key_permissions(self.keyfile))
        self.assertEqual(run.call_args.args[0][0], "icacls")
        self.assertIn(str(self.keyfile), run.call_args.args[0])
        self.assertIn("alice:F", run.call_args.args[0])

    def test_verify_zip_rejects_nfc_duplicate_names(self):
        zpath = self.tmp / "nfc.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            zf.writestr("MyApp.exe", b"MZ")
            zf.writestr("caf\u00e9.txt", b"a")
            zf.writestr("cafe\u0301.txt", b"b")
        with self.assertRaises(SystemExit) as cm:
            make_release.verify_zip(zpath, "MyApp.exe", ["MyApp.exe", "caf\u00e9.txt", "cafe\u0301.txt"])
        self.assertIn("重复", str(cm.exception))

    def test_metadata_versions_are_consistent_in_template_repo(self):
        root = _ROOT
        if (root / "autoupdate.json").exists():
            self.skipTest("目标工程副本不校验模板版本元数据")
        version = au.__version__
        py_text = (root / "pyproject.toml").read_text("utf-8")
        self.assertIn(f'version = "{version}"', py_text)
        example = json.loads((root / "autoupdate.example.json").read_text("utf-8"))
        self.assertEqual(example["template_version"], version)
        changelog = (root / "CHANGELOG.md").read_text("utf-8")
        top_version = ""
        for line in changelog.splitlines():
            if line.startswith("## ["):
                top_version = line[len("## ["):].split("]", 1)[0]
                break
        self.assertEqual(top_version, version)

    def test_keygen_overwrite_backs_up_old_key_with_restricted_mode(self):
        old_text = self.keyfile.read_text("utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            keygen.main(["--out", str(self.keyfile), "--force"])
        out = buf.getvalue()
        self.assertIn("备份到", out)
        backups = list(self.keyfile.parent.glob("update_private.key.bak.*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text("utf-8"), old_text)
        self.assertNotEqual(self.keyfile.read_text("utf-8"), old_text)
        if os.name != "nt":
            self.assertEqual(os.stat(self.keyfile).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(backups[0]).st_mode & 0o777, 0o600)

class SevenReviewReleaseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="release-test-")
        self.tmp = Path(self._tmp.name)
        self._old_cwd = os.getcwd()
        os.chdir(self.tmp)
        self.dist = self.tmp / "dist"
        self.dist.mkdir()
        (self.dist / "MyApp.exe").write_bytes(b"MZ" + b"\x00" * 100)
        (self.dist / "data.bin").write_bytes(b"payload")
        self.out = self.tmp / "release"
        self.keyfile = self.tmp / "keys" / "update_private.key"
        with contextlib.redirect_stdout(io.StringIO()):
            keygen.main(["--out", str(self.keyfile)])

    def tearDown(self):
        os.chdir(self._old_cwd)
        self._tmp.cleanup()

    def run_release(self, *extra, expect_fail=False):
        argv = ["--app", "MyApp", "--version", "1.2.0", "--src", str(self.dist), "--out", str(self.out), *extra]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = make_release.main(argv)
        except SystemExit as exc:
            if not expect_fail:
                raise
            return None, str(exc), buf.getvalue()
        if expect_fail:
            self.fail(f"预期失败但成功: {buf.getvalue()}")
        return rc, "", buf.getvalue()

    def test_url_template_shared_validation(self):
        self.assertEqual(
            make_release.validate_url_template("https://gitee.com/a/b/releases/download/{tag}",
                                               "1.2.0", "v1.2.0", "MyApp-1.2.0-win64.zip",
                                               "zip_url_base"),
            "https://gitee.com/a/b/releases/download/v1.2.0",
        )
        self.assertEqual(
            make_release.validate_url_template("https://example.com/{version}/{name}",
                                               "1.2.0", "v1.2.0", "MyApp-1.2.0-win64.zip"),
            "https://example.com/1.2.0/MyApp-1.2.0-win64.zip",
        )
        for bad in ("https://example.com/{bad}", "https://example.com/{tag}?x=1",
                    "https://example.com/{tag}#frag", "ftp://example.com/{tag}", "https:///missing-host"):
            with self.subTest(bad=bad), self.assertRaises(SystemExit):
                make_release.validate_url_template(bad, "1.2.0", "v1.2.0", "MyApp-1.2.0-win64.zip")
        _, msg, _ = self.run_release("--url-base", "https://example.com/{bad}", expect_fail=True)
        self.assertIn("不支持的占位符", msg)
        self.assertFalse(self.out.exists())

    def test_min_version_and_time_helpers(self):
        _, msg, _ = self.run_release("--min-version", "9.9.9", expect_fail=True)
        self.assertIn("不能高于 --version", msg)
        self.assertIsNone(make_release.validate_min_version(None, "1.2.0"))
        self.assertEqual(make_release.validate_min_version("v1.1.0", "1.2.0"), "1.1.0")
        with self.assertRaises(SystemExit):
            make_release.validate_min_version("bad", "1.2.0")
        exp, pub = make_release.validate_release_time_args(None, None)
        self.assertIsNone(exp)
        self.assertIsNone(pub)
        with self.assertRaises(SystemExit):
            make_release.validate_release_time_args("not-a-time", None)
        with self.assertRaises(SystemExit):
            make_release.validate_release_time_args(None, "2026-01-01T00:00:00")
        with self.assertRaises(SystemExit):
            make_release.validate_release_time_args("2000-01-01T00:00:00Z", None)

    def test_bump_atomic_write_uses_unique_temp_and_cleans_on_failure(self):
        target = self.tmp / "version.txt"
        target.write_text("old", "utf-8")
        with mock.patch.object(bump_version.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                bump_version._atomic_write(target, "new")
        self.assertEqual(target.read_text("utf-8"), "old")
        leftovers = [p for p in self.tmp.iterdir() if p.name.startswith(".version.txt.") and p.name.endswith(".tmp")]
        self.assertEqual(leftovers, [])
        bump_version._atomic_write(target, "new2")
        self.assertEqual(target.read_text("utf-8"), "new2")
        self.assertEqual([p for p in self.tmp.iterdir() if p.name.endswith(".tmp")], [])


if __name__ == "__main__":
    unittest.main()