import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
for p in (str(_ROOT / "updater"), str(_ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import app_updater as au
from app_updater import AutoUpdater, UpdateCancelled, UpdateError

SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
PUB = au.ed25519_publickey(SEED)
KID = au.public_key_id(PUB)
OTHER_SEED = bytes.fromhex("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb")


def sign(manifest: dict, seed: bytes = SEED) -> dict:
    m = dict(manifest)
    m["key_id"] = au.public_key_id(au.ed25519_publickey(seed))
    m["signature"] = au.ed25519_sign(seed, au.canonical_manifest_bytes(m)).hex()
    return m


def make_zip(path: Path, files: dict | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    files = files or {"MyApp.exe": b"MZ dummy exe " + b"x" * 64}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


class UpdaterTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="updater-test-")
        self.tmp = Path(self._tmp.name)
        self._old_local = os.environ.get("LOCALAPPDATA")
        os.environ["LOCALAPPDATA"] = str(self.tmp / "localappdata")
        self.src = self.tmp / "src"
        self.src.mkdir()
        self.logs: list[str] = []

    def tearDown(self):
        if self._old_local is None:
            os.environ.pop("LOCALAPPDATA", None)
        else:
            os.environ["LOCALAPPDATA"] = self._old_local
        # 释放测试中可能持有的实例锁
        for lock in list(au._held_locks):
            lock.release()
        au._held_locks.clear()
        self._tmp.cleanup()

    def build_release(self, version="1.2.0", signed=True, **overrides):
        zip_name = f"MyApp-{version}-win64.zip"
        zip_path = make_zip(self.src / zip_name)
        data = zip_path.read_bytes()
        manifest = {
            "version": version,
            "url": zip_name,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
            "exe": "MyApp.exe",
            "notes": "test",
            "mandatory": False,
        }
        manifest.update(overrides)
        if signed:
            manifest = sign(manifest)
        return manifest, zip_path

    def write_manifest(self, manifest, name="latest.json"):
        p = self.src / name
        p.write_text(json.dumps(manifest, ensure_ascii=False), "utf-8")
        return p

    def make_updater(self, manifest_path=None, **kw):
        kw.setdefault("allow_local_sources", True)
        kw.setdefault("trusted_keys", {KID: PUB.hex()})
        kw.setdefault("log", self.logs.append)
        # 既有严格语义用例默认使用 strict（v1.4.7 行为）；新策略默认 balanced 的用例显式覆盖 policy
        kw.setdefault("policy", "strict")
        urls = [str(manifest_path or (self.src / "latest.json"))]
        return AutoUpdater("MyApp", "1.0.0", exe_name="MyApp.exe", manifest_urls=urls, **kw)


class ManifestAndSignatureTests(UpdaterTestBase):
    def test_signed_manifest_ok_and_state_clean(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        m = u.check(force=True)
        self.assertIsNotNone(m)
        self.assertEqual(m["version"], "1.2.0")
        state = json.loads(u.state_file.read_text("utf-8"))
        self.assertEqual(state["preferred_index"], 0)
        self.assertNotIn("preferred_source", state)
        self.assertNotIn("http", u.state_file.read_text("utf-8"))

    def test_unsigned_rejected_by_default(self):
        self.write_manifest(self.build_release(signed=False)[0])
        u = self.make_updater()
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("未签名" in s for s in self.logs), self.logs)

    def test_unsigned_allowed_only_explicitly(self):
        self.write_manifest(self.build_release(signed=False)[0])
        u = self.make_updater(trusted_keys=None, allow_unsigned=True)
        self.assertIsNotNone(u.check(force=True))

    def test_constructor_requires_trust_anchor(self):
        with self.assertRaises(ValueError):
            AutoUpdater("MyApp", "1.0.0", manifest_urls=[str(self.src / "latest.json")], allow_local_sources=True)

    def test_tampered_manifest_rejected(self):
        m, _ = self.build_release()
        m["notes"] = "tampered"
        self.write_manifest(m)
        u = self.make_updater()
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("签名校验失败" in s for s in self.logs), self.logs)

    def test_signature_verified_before_field_normalization(self):
        m = self.build_release(signed=False)[0]
        m["sha256"] = m["sha256"].upper()
        m["version"] = "  " + m["version"] + "  "
        m = sign(m)
        self.write_manifest(m)
        u = self.make_updater()
        got = u.check(force=True)
        self.assertIsNotNone(got)
        self.assertEqual(got["version"], "1.2.0")
        self.assertEqual(got["sha256"], m["sha256"].lower())

    def test_manifest_exe_mismatch_rejected(self):
        self.write_manifest(self.build_release(exe="OtherApp.exe")[0])
        u = self.make_updater()
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("exe 名已变更" in s for s in self.logs), self.logs)

    def test_all_sources_failure_sets_backoff_and_force_bypasses(self):
        u = self.make_updater(manifest_path=self.src / "missing.json", failure_backoff=3600)
        self.assertIsNone(u.check())
        state = json.loads(u.state_file.read_text("utf-8"))
        self.assertIn("last_failure", state)
        self.assertNotIn("last_check", state)
        n0 = len(self.logs)
        self.assertIsNone(u.check())
        self.assertGreater(len(self.logs), n0)
        self.assertTrue(any("已跳过" in s and "failure_backoff" in s for s in self.logs[n0:]), self.logs)
        n1 = len(self.logs)
        self.assertIsNone(u.check(force=True))
        self.assertGreater(len(self.logs), n1)

    def test_last_install_loop_guard_blocks_same_version(self):
        self.write_manifest(self.build_release(version="1.2.0")[0])
        u = self.make_updater()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.result_file.write_text("status=ok\nfrom=1.0.0\nto=1.2.0\n", "utf-8")
        res = u.consume_update_result()
        self.assertTrue(res and res["ok"])
        state = json.loads(u.state_file.read_text("utf-8"))
        self.assertEqual(state["last_install"]["to"], "1.2.0")
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("已停止自动更新" in s for s in self.logs), self.logs)

    def test_last_install_cleared_when_current_version_reached_target(self):
        self.write_manifest(self.build_release(version="1.2.0")[0])
        u = self.make_updater()
        u.current_version = "1.2.0"
        u._version_tuple = au.parse_version("1.2.0")
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.state_file.write_text(json.dumps({"last_install": {"from": "1.0.0", "to": "1.2.0", "at": 1}}), "utf-8")
        self.assertIsNone(u.check(force=True))
        state = json.loads(u.state_file.read_text("utf-8"))
        self.assertNotIn("last_install", state)

    def test_windows_drive_and_unc_manifest_sources(self):
        for url in (r"C:\Updates\NotesApp\latest.json", "D:/Updates/latest.json",
                    r"\\server\share\latest.json", "file:///C:/Updates/latest.json"):
            with self.subTest(url=url):
                u = AutoUpdater(
                    "MyApp", "1.0.0", exe_name="MyApp.exe", manifest_urls=[url],
                    allow_local_sources=True, trusted_keys={KID: PUB.hex()},
                )
                self.assertIn(url, u.manifest_urls)
                with self.assertRaises(ValueError) as cm:
                    AutoUpdater(
                        "MyApp", "1.0.0", exe_name="MyApp.exe", manifest_urls=[url],
                        allow_local_sources=False, trusted_keys={KID: PUB.hex()},
                    )
                self.assertIn("不允许本地/文件更新源", str(cm.exception))

    def test_unknown_key_id_rejected(self):
        m = sign(self.build_release(signed=False)[0], OTHER_SEED)
        self.write_manifest(m)
        u = self.make_updater()
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("未知的签名 key_id" in s for s in self.logs), self.logs)

    def test_invalid_fields_rejected(self):
        cases = [
            {"sha256": ""},
            {"sha256": "abc"},
            {"sha256": "g" * 64},
            {"version": "..\\..\\evil"},
            {"version": "1.2"},
            {"size": -1},
            {"min_version": "../1.0"},
            {"exe": "..\\evil.exe"},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                m = self.build_release(signed=False)[0]
                m.update(overrides)
                self.write_manifest(sign(m))
                self.logs.clear()
                u = self.make_updater()
                self.assertIsNone(u.check(force=True))
                self.assertTrue(self.logs)

    def test_manifest_size_limit(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater(max_manifest_size=50)
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("超过大小上限" in s for s in self.logs), self.logs)

    def test_clock_rollback_not_stuck(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.state_file.write_text(json.dumps({"last_check": time.time() + 100000}), "utf-8")
        self.assertIsNotNone(u.check())
        # 正常节流仍然生效
        self.assertIsNone(u.check())
        self.assertIsNotNone(u.check(force=True))

    def test_redact(self):
        self.assertEqual(
            au._redact("https://user:pass@example.com/a/b?token=secret&x=1#frag"),
            "https://example.com/a/b",
        )
        self.assertEqual(au._redact("https://example.com/a/b?X-Amz-Signature=abc"), "https://example.com/a/b")


class UrlPolicyTests(UpdaterTestBase):
    def test_remote_rejects_local_and_http(self):
        u = self.make_updater(manifest_path=self.src / "latest.json", allow_local_sources=True)
        u.allow_local_sources = False
        u._manifest_base = "https://example.com/update/latest.json"
        with self.assertRaises(UpdateError):
            u._resolve("file:///etc/passwd")
        with self.assertRaises(UpdateError):
            u._resolve("\\\\evil\\share\\x.zip")
        with self.assertRaises(UpdateError):
            u._resolve("http://example.com/x.zip")
        with self.assertRaises(UpdateError):
            u._resolve("C:\\Windows\\x.zip")
        self.assertEqual(u._resolve("MyApp.zip"), "https://example.com/update/MyApp.zip")
        self.assertEqual(u._resolve("https://cdn.example.com/a.zip"), "https://cdn.example.com/a.zip")

    def test_https_manifest_cannot_downgrade_to_http_even_if_insecure_allowed(self):
        u = self.make_updater(allow_insecure_http=True)
        u._manifest_base = "https://example.com/update/latest.json"
        with self.assertRaises(UpdateError):
            u._resolve("http://example.com/x.zip")

    def test_insecure_http_requires_flag(self):
        u = self.make_updater()
        u._manifest_base = "http://127.0.0.1:8000/latest.json"
        with self.assertRaises(UpdateError):
            u._resolve("x.zip")

    def test_local_relative_escape_rejected(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        with self.assertRaises(UpdateError):
            u._resolve("../../evil.zip")

    def test_local_source_requires_flag_at_construction(self):
        with self.assertRaises(ValueError) as cm:
            self.make_updater(allow_local_sources=False)
        self.assertIn("不允许本地/文件更新源", str(cm.exception))

    def test_unknown_scheme_and_bad_trusted_keys_rejected_at_construction(self):
        with self.assertRaises(ValueError) as cm:
            AutoUpdater(
                "MyApp", "1.0.0", exe_name="MyApp.exe",
                manifest_urls=["htps://example.com/latest.json"],
                trusted_keys={KID: PUB.hex()},
            )
        self.assertIn("不支持的更新源协议", str(cm.exception))
        identity = b"\x01" + b"\x00" * 31
        identity_kid = au.public_key_id(identity)
        for bad_keys in (
            {"<key_id>": "a" * 64},
            {"k": "zz"},
            {KID: "<64位十六进制Ed25519公钥>"},
            {"0" * 16: PUB.hex()},
            {KID.upper(): PUB.hex()},
            {identity_kid: identity.hex()},
        ):
            with self.subTest(bad_keys=bad_keys), self.assertRaises(ValueError):
                AutoUpdater(
                    "MyApp", "1.0.0", exe_name="MyApp.exe",
                    manifest_urls=[str(self.src / "latest.json")],
                    allow_local_sources=True, trusted_keys=bad_keys,
                )


class DownloadExtractTests(UpdaterTestBase):
    def setUp(self):
        super().setUp()
        self.manifest, self.zip_path = self.build_release()
        self.write_manifest(self.manifest)
        self.u = self.make_updater()

    def test_sha_required_even_if_bypass_validation(self):
        self.u._manifest = {"version": "1.2.0", "url": "MyApp-1.2.0-win64.zip"}
        with self.assertRaises(UpdateError) as cm:
            self.u.download()
        self.assertIn("sha256", str(cm.exception))

    def test_sha_mismatch_and_no_part_left(self):
        m = dict(self.manifest)
        m["sha256"] = "0" * 64
        self.u._manifest = m
        with self.assertRaises(UpdateError) as cm:
            self.u.download()
        self.assertIn("SHA256 校验失败", str(cm.exception))
        dl = self.u.work_dir / "download"
        self.assertEqual([p for p in dl.iterdir() if p.is_file()], [])

    def test_size_mismatch_rejected(self):
        m = dict(self.manifest)
        m["size"] = 1
        self.u._manifest = m
        with self.assertRaises(UpdateError) as cm:
            self.u.download()
        self.assertIn("大小", str(cm.exception))

    def test_progress_cancel_cleans_part(self):
        self.u._manifest = self.manifest
        with self.assertRaises(UpdateCancelled):
            self.u.download(progress=lambda done, total: False)
        dl = self.u.work_dir / "download"
        self.assertEqual([p for p in dl.iterdir() if p.is_file()], [])
        self.assertIsNone(self.u._zip_path)

    def test_download_and_extract_ok(self):
        self.assertIsNotNone(self.u.check(force=True))
        zp = self.u.download(progress=lambda d, t: True)
        self.assertTrue(zp.is_file())
        staging = self.u.extract()
        self.assertTrue((staging / "MyApp.exe").is_file())

    def test_extract_traversal_rejected(self):
        bad = make_zip(self.tmp / "bad.zip", {"../evil.txt": b"x", "MyApp.exe": b"MZ"})
        self.u._zip_path = bad
        with self.assertRaises(UpdateError) as cm:
            self.u.extract()
        self.assertIn("非法路径", str(cm.exception))
        self.assertFalse((self.tmp / "evil.txt").exists())

    def test_extract_symlink_rejected(self):
        p = self.tmp / "sym.zip"
        with zipfile.ZipFile(p, "w") as zf:
            info = zipfile.ZipInfo("link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "MyApp.exe")
            zf.writestr("MyApp.exe", b"MZ")
        self.u._zip_path = p
        with self.assertRaises(UpdateError) as cm:
            self.u.extract()
        self.assertIn("符号链接", str(cm.exception))

    def test_extract_encrypted_flag_rejected(self):
        p = make_zip(self.tmp / "enc.zip")
        raw = bytearray(p.read_bytes())
        idx = 0
        while True:
            idx = raw.find(b"PK\x01\x02", idx)
            if idx < 0:
                break
            raw[idx + 8] |= 1
            idx += 4
        p.write_bytes(bytes(raw))
        self.u._zip_path = p
        with self.assertRaises(UpdateError) as cm:
            self.u.extract()
        self.assertIn("加密条目", str(cm.exception))

    def test_extract_too_many_entries(self):
        p = make_zip(self.tmp / "many.zip", {f"f{i}.txt": b"x" for i in range(5)})
        self.u._zip_path = p
        self.u.max_extract_entries = 3
        with self.assertRaises(UpdateError) as cm:
            self.u.extract()
        self.assertIn("条目数超过上限", str(cm.exception))

    def test_extract_too_large(self):
        p = make_zip(self.tmp / "big.zip", {"MyApp.exe": b"x" * 1000})
        self.u._zip_path = p
        self.u.max_extract_size = 100
        with self.assertRaises(UpdateError) as cm:
            self.u.extract()
        self.assertIn("总大小超过上限", str(cm.exception))

    def test_extract_missing_exe_and_verifier_hook(self):
        p = make_zip(self.tmp / "noexe.zip", {"other.exe": b"MZ"})
        self.u._zip_path = p
        with self.assertRaises(UpdateError) as cm:
            self.u.extract()
        self.assertIn("缺少 MyApp.exe", str(cm.exception))

        p2 = make_zip(self.tmp / "ok.zip")
        self.u._zip_path = p2
        self.u.exe_verifier = lambda exe: (_ for _ in ()).throw(ValueError("bad signer"))
        with self.assertRaises(UpdateError) as cm:
            self.u.extract()
        self.assertIn("exe 校验失败", str(cm.exception))


class LockAndCleanupTests(UpdaterTestBase):
    def test_instance_lock_exclusive(self):
        p = self.tmp / "locks" / "instance.lock"
        l1 = au._InstanceLock(p).acquire()
        try:
            with self.assertRaises(UpdateError):
                au._InstanceLock(p).acquire()
        finally:
            l1.release()
        l2 = au._InstanceLock(p).acquire()
        l2.release()

    def test_lock_release_removes_from_held_locks(self):
        p = self.tmp / "locks" / "instance.lock"
        before = len(au._held_locks)
        lock = au._InstanceLock(p).acquire()
        self.assertEqual(len(au._held_locks), before + 1)
        lock.release()
        self.assertEqual(len(au._held_locks), before)

    def test_cleanup_removes_stale_bat_only(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        old = u.work_dir / "apply_update_old.bat"
        new = u.work_dir / "apply_update_new.bat"
        old.write_text("x")
        new.write_text("x")
        old_time = time.time() - 48 * 3600
        os.utime(old, (old_time, old_time))
        u.cleanup()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_consume_update_result_ok_and_failed(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        backup = u.backup_dir / "1.0.0-old"
        backup.mkdir(parents=True, exist_ok=True)
        (backup / "old.exe").write_bytes(b"old")
        u.result_file.write_text(
            f'status=ok\nfrom=1.0.0\nto=1.2.0\nbackup="{backup}"\n', "utf-8")
        res = u.consume_update_result()
        self.assertTrue(res and res["ok"])
        self.assertTrue(backup.exists())
        self.assertTrue((backup / "old.exe").exists())
        self.assertFalse(u.result_file.exists())

        u.backup_dir.mkdir(parents=True, exist_ok=True)
        (u.backup_dir / "old.exe").write_bytes(b"old")
        u.result_file.write_text("status=rolled_back\nfrom=1.0.0\nto=1.2.0\nrc=8\nrollback_rc=1\n", "utf-8")
        res = u.consume_update_result()
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "rolled_back")
        self.assertTrue((u.backup_dir / "old.exe").exists())
        self.assertFalse(u.result_file.exists())
        self.assertIsNone(u.consume_update_result())

    def test_consume_ok_keeps_recent_backups_and_prunes_older(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater(backup_keep_count=2)
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.backup_dir.mkdir(parents=True, exist_ok=True)
        backups = []
        base = time.time() - 1000
        for i in range(5):
            b = u.backup_dir / f"1.0.0-{i}-stamp"
            b.mkdir()
            (b / "old.exe").write_bytes(b"old")
            os.utime(b, (base + i, base + i))
            backups.append(b)
        newest = backups[-1]
        u.result_file.write_text(
            f'status=ok\nfrom=1.0.0\nto=1.2.0\nbackup="{newest}"\n', "utf-8")
        res = u.consume_update_result()
        self.assertTrue(res["ok"])
        self.assertTrue(newest.exists())
        self.assertTrue(backups[3].exists())
        for old in backups[:3]:
            self.assertFalse(old.exists())

    def test_failed_result_does_not_prune_backups(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater(backup_keep_count=1)
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.backup_dir.mkdir(parents=True, exist_ok=True)
        old = u.backup_dir / "1.0.0-old"
        new = u.backup_dir / "1.1.0-new"
        for b in (old, new):
            b.mkdir()
            (b / "MyApp.exe").write_bytes(b"exe")
        u.result_file.write_text(
            f'status=rollback_failed\nfrom=1.0.0\nto=1.2.0\nbackup="{old}"\n', "utf-8")
        res = u.consume_update_result()
        self.assertFalse(res["ok"])
        self.assertTrue(old.exists())
        self.assertTrue(new.exists())

    def test_cleanup_prunes_old_backups_but_protects_result_and_halt_backup(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater(backup_keep_count=1)
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.backup_dir.mkdir(parents=True, exist_ok=True)
        b0 = u.backup_dir / "1.0.0-0"
        b1 = u.backup_dir / "1.0.0-1"
        b2 = u.backup_dir / "1.0.0-2"
        base = time.time() - 1000
        for i, b in enumerate((b0, b1, b2)):
            b.mkdir()
            (b / "old.exe").write_bytes(b"old")
            os.utime(b, (base + i, base + i))
        # 未消费结果引用的旧备份受保护；同时保留最新 1 份
        u.result_file.write_text(f'status=rolled_back\nbackup="{b0}"\n', "utf-8")
        u.cleanup()
        self.assertTrue(b0.exists())
        self.assertTrue(b2.exists())
        self.assertFalse(b1.exists())
        # install_halt 引用的更旧备份同样受保护
        u.result_file.unlink()
        u.state_file.write_text(json.dumps({"install_halt": {
            "status": "rollback_failed", "result": {"backup": str(b0)}}}), "utf-8")
        u.cleanup()
        self.assertTrue(b0.exists())
        self.assertTrue(b2.exists())

    def test_backup_keep_count_validation(self):
        self.assertEqual(self.make_updater().backup_keep_count, 3)
        for bad in (0, 51, -1, True, "abc", None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.make_updater(backup_keep_count=bad)

    def test_bat_template_transactional(self):
        text = au.render_apply_bat(
            r"C:\Apps\MyApp 100%",
            r"C:\Temp\stage",
            1234,
            "MyApp.exe",
            True,
            backup=r"C:\Temp\backup",
            work_dir=r"C:\Temp\work",
            from_version="1.0.0",
            to_version="1.2.0",
        )
        self.assertIn("\r\n", text)
        self.assertIn(r'robocopy "%APPDIR%" "%BACKUP%"', text)
        # 成功覆盖不得使用 /PURGE：保留安装目录里不属于更新包的文件；仅回滚时用 /PURGE 恢复备份精确状态
        self.assertIn(r'robocopy "%STAGING%" "%APPDIR%" /E /IS', text)
        self.assertNotIn(r'robocopy "%STAGING%" "%APPDIR%" /E /PURGE', text)
        self.assertIn(r'robocopy "%BACKUP%" "%APPDIR%" /E /PURGE', text)
        self.assertIn(":backup_failed", text)
        self.assertIn(":rollback", text)
        self.assertIn('set "STATUS=rolled_back"', text)
        self.assertIn('set "STATUS=rollback_failed"', text)
        self.assertIn('if %RC% LSS 8 if exist "%APPDIR%\\%EXENAME%" goto ok', text)
        # 结果行不放在括号块内，且 backup/log 加双引号避免 & ( ) 被 cmd 解释
        self.assertIn('if defined SHOWBACKUP >> "%RESULT%" echo backup="%BACKUP%"', text)
        self.assertIn('if defined SHOWLOG >> "%RESULT%" echo log="%LOG%"', text)
        self.assertNotIn("(echo", text)
        # 仅 ok / backup_failed / rolled_back 分支可启动 exe；rollback_failed 不匹配任何启动条件
        start_i = text.index(":write_result")
        end_i = text.index(":end", start_i)
        wr = text[start_i:end_i]
        self.assertIn('if /i "%STATUS%"=="ok" if /i "%AUTOSTART%"=="1" start "" /D "%APPDIR%" "%APPDIR%\\%EXENAME%"', wr)
        self.assertNotIn('"rollback_failed" if', wr)
        # 成功分支才写 ok 并启动
        ok_block = text[text.index(":ok"):text.index(":backup_failed")]
        self.assertIn('set "STATUS=ok"', ok_block)
        # % 转义
        self.assertIn("100%%", text)
        # 失败结果文件与日志保留，不会只在失败时删脚本前静默
        self.assertIn('set "RESULT=', text)
        self.assertIn('set "LOG=', text)
        self.assertIn('set "APPLOCK=', text)
        self.assertIn('> "%APPLOCK%" echo %PID%', text)
        self.assertIn('del "%APPLOCK%"', text)
        # 真实 1 秒/轮等待，且超时安全中止、不触碰安装目录
        self.assertIn("if %TRIES% GEQ 60 goto wait_timeout", text)
        self.assertIn("ping -n 2 127.0.0.1 >nul", text)
        wait_block = text[text.index(":wait\r\n"):text.index(":backup\r\n")]
        self.assertNotIn("robocopy", wait_block)
        timeout_block = text[text.index(":wait_timeout\r\n"):text.index(":rollback\r\n")]
        self.assertIn('set "STATUS=wait_timeout"', timeout_block)
        self.assertNotIn("robocopy", timeout_block)
        self.assertNotIn('start ""', timeout_block)

    def test_bat_rejects_injected_versions(self):
        with self.assertRaises(ValueError):
            au.render_apply_bat(
                r"C:\App", r"C:\Stage", 1, "MyApp.exe", True,
                from_version="1.0.0 & calc", to_version="1.2.0",
            )
        with self.assertRaises(ValueError):
            au.render_apply_bat(
                r"C:\App", r"C:\Stage", 1, "MyApp.exe", True,
                from_version="1.0.0", to_version="1.2.0) & calc",
            )


class VersionTests(unittest.TestCase):
    def test_semver_order_and_build_ignored(self):
        v = au.parse_version
        self.assertLess(v("1.2.0-beta.1"), v("1.2.0-beta.2"))
        self.assertLess(v("1.2.0-beta.2"), v("1.2.0"))
        self.assertLess(v("1.2.0-alpha"), v("1.2.0-alpha.1"))
        self.assertLess(v("1.2.0-1"), v("1.2.0-alpha"))
        self.assertEqual(v("1.2.3+build.7"), v("1.2.3"))
        self.assertGreater(v("1.10.0"), v("1.9.9"))
        for bad in ("1.2", "1.2.0-", "1.2.0-beta..1", "1.2.0 & calc"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                v(bad)


class ConstructorAndSemverUpdateTests(UpdaterTestBase):
    def test_invalid_current_version_and_app_name_rejected(self):
        for bad_version in ("1.0.0 & calc", "1.2", "1.2.0-+", ""):
            with self.subTest(bad_version=bad_version):
                with self.assertRaises(ValueError):
                    AutoUpdater("MyApp", bad_version, manifest_urls=[str(self.src / "latest.json")], allow_local_sources=True)
        for bad_app in ("My App", "../x", "MyApp&calc", "", "a" * 65):
            with self.subTest(bad_app=bad_app), self.assertRaises(ValueError):
                AutoUpdater(bad_app, "1.0.0", manifest_urls=[str(self.src / "latest.json")], allow_local_sources=True)

    def test_prerelease_update_ordering(self):
        self.write_manifest(self.build_release(version="1.2.0-beta.2")[0])
        u_beta = AutoUpdater(
            "MyApp", "1.2.0-beta.1", exe_name="MyApp.exe",
            manifest_urls=[str(self.src / "latest.json")],
            allow_local_sources=True, trusted_keys={KID: PUB.hex()}, log=self.logs.append,
        )
        self.assertIsNotNone(u_beta.check(force=True))
        u_stable = AutoUpdater(
            "MyApp", "1.2.0", exe_name="MyApp.exe",
            manifest_urls=[str(self.src / "latest.json")],
            allow_local_sources=True, trusted_keys={KID: PUB.hex()}, log=self.logs.append,
        )
        self.assertIsNone(u_stable.check(force=True))

        self.write_manifest(self.build_release(version="1.2.0")[0])
        self.assertIsNotNone(u_beta.check(force=True))


class InstallAndLockTests(UpdaterTestBase):
    def prepare_install(self, version="2.0.0"):
        self.write_manifest(self.build_release(version=version)[0])
        u = self.make_updater()
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True, exist_ok=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old exe")
        staging = u.work_dir / "staging"
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "MyApp.exe").write_bytes(b"new exe")
        u._manifest = {"version": version}
        return u, staging

    def test_install_rejects_non_frozen_and_outside_staging(self):
        u, staging = self.prepare_install()
        with mock.patch.object(au, "_IS_WINDOWS", True):
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
        self.assertIn("frozen", str(cm.exception))
        outside = self.tmp / "outside_staging"
        outside.mkdir()
        (outside / "MyApp.exe").write_bytes(b"new")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False):
            with self.assertRaises(UpdateError) as cm:
                u.install(outside)
        self.assertIn("staging", str(cm.exception))
        # work_dir 根、backup、download 不得作为 staging（否则会被 robocopy 进安装目录）
        for bad in (u.work_dir, u.work_dir / "backup", u.work_dir / "download"):
            bad.mkdir(parents=True, exist_ok=True)
            (bad / "MyApp.exe").write_bytes(b"bad")
            with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(au, "_is_process_elevated", return_value=False):
                with self.assertRaises(UpdateError) as cm2:
                    u.install(bad)
            self.assertIn("staging", str(cm2.exception))

    def test_install_preserves_previous_result_and_backup_and_uses_current_version(self):
        u, staging = self.prepare_install()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.result_file.write_text("status=rolled_back\nfrom=1.0.0\nto=1.1.0\nrc=8\n", "utf-8")
        u.backup_dir.mkdir(parents=True, exist_ok=True)
        (u.backup_dir / "MyApp.exe").write_bytes(b"previous backup")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            bat = u.install(staging)
        self.assertTrue(u.result_file.exists())
        self.assertEqual(u.result_file.read_text("utf-8"), "status=rolled_back\nfrom=1.0.0\nto=1.1.0\nrc=8\n")
        self.assertEqual((u.backup_dir / "MyApp.exe").read_bytes(), b"previous backup")
        bat_data = bat.read_bytes()
        self.assertIn(b'FROMVER=1.0.0', bat_data)
        self.assertNotIn(b'FROMVER=1.1.0', bat_data)
        popen.assert_called_once()

    def test_install_failure_releases_lock_so_same_instance_can_download_again(self):
        u, staging = self.prepare_install()
        manifest = self.build_release()[0]
        self.write_manifest(manifest)
        u._manifest = manifest
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au, "_write_bat", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                u.install(staging)
        self.assertIsNone(u._instance_lock)
        self.assertTrue(u.download().is_file())

    def test_popen_failure_releases_lock_and_allows_retry(self):
        u, staging = self.prepare_install()
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen", side_effect=OSError("blocked by antivirus")):
            with self.assertRaises(OSError):
                u.install(staging)
        self.assertIsNone(u._instance_lock)
        self.assertTrue(au._InstanceLock(u.lock_file).acquire().release() is None)

    def test_install_rejects_elevated_by_default_and_uses_absolute_cmd(self):
        u, staging = self.prepare_install()
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=True):
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
        self.assertIn("管理员权限", str(cm.exception))
        u.allow_elevated_install = True
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=True), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            u.install(staging)
        argv = popen.call_args.args[0]
        cwd = popen.call_args.kwargs["cwd"]
        # 字符串命令行：/s + 双层引号，cmd 剥外层后仍保留批处理路径引号（兼容路径含空格 / & / ()）
        self.assertIsInstance(argv, str)
        self.assertIn('" /d /s /c ""', argv)
        self.assertEqual(argv.count('"'), 6)
        self.assertTrue(argv.split('"')[1].replace("\\", "/").lower().endswith("system32/cmd.exe"))
        self.assertTrue(argv.endswith('.bat""'))
        self.assertTrue(cwd.replace("\\", "/").lower().endswith("system32"))

    def test_download_and_install_acquires_lock_once(self):
        self.write_manifest(self.build_release(version="2.0.0")[0])
        u = self.make_updater()
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old")
        u._manifest = self.build_release(version="2.0.0")[0]
        acquire = au._InstanceLock.acquire
        calls = []

        def spy(lock):
            calls.append(lock)
            return acquire(lock)

        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen"), \
                mock.patch.object(au._InstanceLock, "acquire", spy):
            u.download_and_install()
        self.assertEqual(len(calls), 1)
        self.assertIsNotNone(u._instance_lock)

    def test_cleanup_skips_when_another_instance_holds_lock(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        part = u.work_dir / "download" / "in-progress.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"partial")
        staging_file = u.work_dir / "staging" / "MyApp.exe"
        staging_file.parent.mkdir(parents=True, exist_ok=True)
        staging_file.write_bytes(b"staged")
        other = au._InstanceLock(u.lock_file).acquire()
        try:
            u.cleanup()
            self.assertTrue(part.exists())
            self.assertTrue(staging_file.exists())
        finally:
            other.release()
        u.cleanup()
        self.assertFalse(part.exists())
        self.assertFalse(staging_file.exists())

    def test_consume_result_filters_invalid_versions(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.result_file.write_text("status=rolled_back\nfrom=1.0.0 & calc\nto=1.2.0\n", "utf-8")
        res = u.consume_update_result()
        self.assertNotIn("from", res)
        self.assertEqual(res["to"], "1.2.0")


class UrlRedirectAndZipNameTests(UpdaterTestBase):
    def _serve(self):
        state = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/redirect-file":
                    self.send_response(302)
                    self.send_header("Location", "file:///etc/hosts")
                    self.end_headers()
                    return
                if self.path == "/redirect-http":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:1/other")
                    self.end_headers()
                    return
                state["accept_encoding"] = self.headers.get("Accept-Encoding")
                body = b"hello"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server, state

    def test_redirect_to_file_rejected_and_identity_header_sent(self):
        server, state = self._serve()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            u = self.make_updater(allow_insecure_http=True, allow_local_sources=True)
            with self.assertRaises(UpdateError) as cm:
                u._open_url(base + "/redirect-file")
            self.assertIn("重定向", str(cm.exception))
            stream, _ = u._open_url(base + "/ok")
            self.assertEqual(stream.read(), b"hello")
            stream.close()
            self.assertEqual(state.get("accept_encoding"), "identity")
        finally:
            server.shutdown()
            server.server_close()

    def test_https_to_http_redirect_rejected_by_handler(self):
        u = self.make_updater(allow_insecure_http=True)

        class Req:
            full_url = "https://example.com/a"
            headers = {}

        handler = au._PolicyRedirectHandler(u._validate_url_policy)
        with self.assertRaises(UpdateError) as cm:
            handler.redirect_request(Req(), None, 302, "Found", {}, "http://example.com/b")
        self.assertIn("https", str(cm.exception))

    def test_extract_rejects_windows_dangerous_names(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        for bad in ("MyApp.exe ", "dir./x.txt", "CON", "sub/NUL.txt", "foo:bar", "a//b.txt"):
            with self.subTest(bad=bad):
                p = make_zip(self.tmp / "badname.zip", {"MyApp.exe": b"MZ", bad: b"x"})
                u._zip_path = p
                with self.assertRaises(UpdateError):
                    u.extract()

    def test_extract_rejects_casefold_duplicate_entries(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        p = self.tmp / "dup.zip"
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("MyApp.exe", b"MZ")
                zf.writestr("myapp.exe", b"MZ2")
        u._zip_path = p
        with self.assertRaises(UpdateError) as cm:
            u.extract()
        self.assertIn("重复", str(cm.exception))


class ConcurrentProbeTests(UpdaterTestBase):
    def test_slow_source_does_not_block_total_budget(self):
        self.write_manifest(self.build_release()[0])

        class SlowHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                time.sleep(2.0)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                except OSError:
                    pass

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), SlowHandler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        slow_url = f"http://127.0.0.1:{server.server_address[1]}/blocking.json"
        try:
            u = self.make_updater(
                manifest_path=self.src / "latest.json",
                check_budget=0.4,
                source_timeout=5,
                allow_insecure_http=True,
            )
            u.manifest_urls = [slow_url, str(self.src / "latest.json")]
            t0 = time.time()
            m = u.check(force=True)
            elapsed = time.time() - t0
            self.assertIsNotNone(m)
            self.assertLess(elapsed, 3.0)
        finally:
            server.shutdown()
            server.server_close()



class FiveReviewHardeningTests(UpdaterTestBase):
    def test_manifest_expires_and_timestamp_validation(self):
        self.write_manifest(self.build_release(
            published_at="2026-12-01T00:00:00Z", expires="2000-01-01T00:00:00Z")[0])
        u = self.make_updater()
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("已过期" in line for line in self.logs), self.logs)

        self.logs.clear()
        self.write_manifest(self.build_release(published_at="2026-12-01T00:00:00")[0])
        u2 = self.make_updater()
        self.assertIsNone(u2.check(force=True))
        self.assertTrue(any("published_at" in line and "UTC" in line for line in self.logs), self.logs)

    def test_anti_rollback_watermark_only_blocks_against_installed_baseline(self):
        self.write_manifest(self.build_release(version="1.2.0", published_at="2026-12-10T00:00:00Z")[0])
        u = self.make_updater()
        self.assertIsNotNone(u.check(force=True))
        # 只是“见过”1.2.0、并未成功安装：之后收到 1.1.0 不应被永久拒绝
        self.write_manifest(self.build_release(version="1.1.0", published_at="2026-12-11T00:00:00Z")[0])
        u2 = self.make_updater()
        got = u2.check(force=True)
        self.assertIsNotNone(got)
        self.assertEqual(got["version"], "1.1.0")
        # published_at 早于曾见过的最高发布时间：仅提示，不按 highest_seen 硬拒绝
        self.write_manifest(self.build_release(version="1.3.0", published_at="2026-11-01T00:00:00Z")[0])
        self.logs.clear()
        got = u2.check(force=True)
        self.assertIsNotNone(got)
        self.assertEqual(got["version"], "1.3.0")
        self.assertTrue(any("仅提示不阻断" in line for line in self.logs), self.logs)

        # 硬基线 = 上次成功安装并消费的 installed_version / installed_published_at
        self.write_manifest(self.build_release(version="2.0.0", published_at="2026-12-20T00:00:00Z")[0])
        u3 = self.make_updater()
        self.assertIsNotNone(u3.check(force=True))
        u3.work_dir.mkdir(parents=True, exist_ok=True)
        u3.result_file.write_text("status=ok\nfrom=1.0.0\nto=2.0.0\n", "utf-8")
        self.assertTrue(u3.consume_update_result()["ok"])
        self.write_manifest(self.build_release(version="1.5.0", published_at="2026-12-21T00:00:00Z")[0])
        self.logs.clear()
        self.assertIsNone(u3.check(force=True))
        self.assertTrue(any("拒绝疑似回滚" in line and "installed_version" in line for line in self.logs), self.logs)
        self.assertEqual(u3.get_last_check_status()["status"], "rollback_blocked")
        # allow_rollback 应急放行，但不降低已安装水位
        u4 = self.make_updater(allow_rollback=True)
        got = u4.check(force=True)
        self.assertIsNotNone(got)
        self.assertEqual(got["version"], "1.5.0")
        state = json.loads(u4.state_file.read_text("utf-8"))
        self.assertEqual(state["installed_version"], "2.0.0")
        # 人工 reset_rollback_state 后才能恢复
        removed = u3.reset_rollback_state()
        self.assertEqual(removed.get("installed_version"), "2.0.0")
        self.assertIsNotNone(u3.check(force=True))

    def test_backoff_log_emitted_once_per_window(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater(check_interval=0, failure_backoff=3600)
        self.assertIsNotNone(u.check(force=True))
        (self.src / "latest.json").unlink()
        self.assertIsNone(u.check(force=True))
        self.logs.clear()
        self.assertIsNone(u.check())
        self.assertIsNone(u.check())
        self.assertIsNone(u.check())
        backoff_lines = [x for x in self.logs if "距上次检查失败不足" in x]
        self.assertEqual(len(backoff_lines), 1, self.logs)

    def test_update_session_holds_instance_lock_across_steps(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        with u.session() as session:
            self.assertIsNotNone(session.check())
            downloaded = session.download()
            staging = session.extract()
            self.assertTrue(downloaded.is_file())
            self.assertTrue((staging / "MyApp.exe").is_file())
            # 持锁期间其他实例 cleanup 不应删掉下载包/staging
            other = self.make_updater()
            other.cleanup()
            self.assertTrue(downloaded.is_file())
            self.assertTrue((staging / "MyApp.exe").is_file())
        self.assertIsNone(u._instance_lock)
        u.cleanup()
        self.assertFalse(staging.exists())
        self.assertFalse(downloaded.exists())

    def test_rollback_failed_blocks_new_install_and_releases_lock(self):
        self.write_manifest(self.build_release(version="2.0.0")[0])
        u = self.make_updater()
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old")
        staging = u.work_dir / "staging"
        staging.mkdir(parents=True)
        (staging / "MyApp.exe").write_bytes(b"new")
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.result_file.write_text(
            "status=rollback_failed\nfrom=1.0.0\nto=1.5.0\nrc=8\nrollback_rc=16\nbackup=X\n", "utf-8")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
            popen.assert_not_called()
        self.assertIn("回滚失败", str(cm.exception))
        self.assertIsNone(u._instance_lock)
        self.assertTrue(u.result_file.exists())

    def test_install_uses_unique_backup_bat_log_and_incomplete_result_fields(self):
        self.write_manifest(self.build_release(version="2.0.0")[0])
        u = self.make_updater()
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old")
        staging = u.work_dir / "staging"
        staging.mkdir(parents=True)
        (staging / "MyApp.exe").write_bytes(b"new")
        u._manifest = {"version": "2.0.0"}
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen"):
            bat = u.install(staging)
        self.assertRegex(bat.name, r"^apply_update_\d+_\d+_[0-9a-f]{8}\.bat$")
        data = bat.read_text(encoding="utf-8", errors="replace")
        self.assertNotIn('rmdir /s /q "%BACKUP%"', data)
        self.assertIn('if exist "%BACKUP%" goto backup_failed', data)
        self.assertIn('echo backup="%BACKUP%"', data)
        self.assertIn('echo log="%LOG%"', data)
        self.assertRegex(data, r"apply_update_\d+_\d+_[0-9a-f]{8}\.log")
        self.assertRegex(data, r"apply_update_\d+_\d+_[0-9a-f]{8}\.lock")
        self.assertIn("1.0.0-", data)
        # rollback_failed 分支没有任何自动启动 exe 的条件
        wr = data[data.index(":write_result"):data.index(":end")]
        self.assertNotIn('"rollback_failed" if', wr)
        self.assertEqual(wr.count('start "" /D "%APPDIR%" "%APPDIR%'), 3)

    def test_cleanup_rotates_old_logs_and_keeps_latest_ten(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        old_log = u.work_dir / "apply_update_old.log"
        old_log.write_text("old", "utf-8")
        old_time = time.time() - 48 * 3600
        os.utime(old_log, (old_time, old_time))
        old_apply = u.work_dir / "apply.log"
        old_apply.write_text("old", "utf-8")
        os.utime(old_apply, (old_time, old_time))
        base = time.time() - 5
        for i in range(12):
            f = u.work_dir / f"apply_update_{i:02d}.log"
            f.write_text("recent", "utf-8")
            os.utime(f, (base + i, base + i))
        u.cleanup()
        self.assertFalse(old_log.exists())
        self.assertFalse(old_apply.exists())
        remaining = sorted(p.name for p in u.work_dir.glob("apply*.log"))
        self.assertEqual(len(remaining), 10)
        # 保留最新的 10 个（02..11）
        self.assertIn("apply_update_11.log", remaining)
        self.assertNotIn("apply_update_00.log", remaining)
        self.assertNotIn("apply_update_01.log", remaining)


class SixReviewHardeningTests(UpdaterTestBase):
    def test_manifest_name_and_app_name_validation_rejects_reserved_and_trailing(self):
        for bad in ("CON", "con", "NUL", "MyApp.", "MyApp-", "My App", "a" * 65):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                AutoUpdater(bad, "1.0.0", manifest_urls=[str(self.src / "latest.json")], allow_local_sources=True)
        for bad_channel in ("bad channel", "CON", "beta.", "beta-", ""):
            with self.subTest(bad_channel=bad_channel), self.assertRaises(ValueError):
                AutoUpdater("MyApp", "1.0.0", manifest_urls=[str(self.src / "latest.json")],
                            allow_local_sources=True, trusted_keys={KID: PUB.hex()}, channel=bad_channel)
        for bad in ("CON.json", "nul.json", "latest .json", " latest.json", "../latest.json",
                    "a/b.json", "latest.txt", "", "COM1.json"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                au.validate_manifest_name(bad)
        self.assertEqual(au.validate_manifest_name("latest-beta.json"), "latest-beta.json")
        self.assertTrue(au.APP_NAME_RE.match("NotesApp"))
        self.assertIsNone(au.APP_NAME_RE.match("CON"))
        self.assertIsNone(au.APP_NAME_RE.match("MyApp."))
        # 客户端 manifest.exe 也使用统一校验，拒绝 Windows 保留名
        self.write_manifest(self.build_release(exe="CON.exe")[0])
        u = self.make_updater()
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("exe" in line for line in self.logs), self.logs)

    def test_channel_isolates_work_dir_state_and_watermarks(self):
        self.write_manifest(self.build_release(version="2.0.0")[0])
        stable = self.make_updater()
        beta = self.make_updater(channel="beta")
        self.assertNotEqual(stable.work_dir, beta.work_dir)
        self.assertEqual(stable.work_dir.name, "MyApp")
        self.assertEqual(beta.work_dir.name, "MyApp-beta")
        self.assertIsNotNone(stable.check(force=True))
        stable.work_dir.mkdir(parents=True, exist_ok=True)
        stable.result_file.write_text("status=ok\nfrom=1.0.0\nto=2.0.0\n", "utf-8")
        stable.consume_update_result()
        self.assertEqual(json.loads(stable.state_file.read_text("utf-8"))["installed_version"], "2.0.0")
        # beta 通道不受 stable 已安装水位影响，仍能正常看到 2.0.0
        self.assertIsNotNone(beta.check(force=True))
        self.assertFalse(beta.state_file.exists() and "installed_version" in beta.state_file.read_text("utf-8"))
        self.assertFalse(beta.state_file.exists() and "installed_version" in beta.state_file.read_text("utf-8"))
        beta_state = json.loads(beta.state_file.read_text("utf-8"))
        self.assertEqual(beta_state["channel"], "beta")
        self.assertNotIn("installed_version", beta_state)

    def test_rollback_failed_persists_halt_until_clear(self):
        self.write_manifest(self.build_release(version="2.0.0")[0])
        u = self.make_updater()
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old")
        staging = u.work_dir / "staging"
        staging.mkdir(parents=True)
        (staging / "MyApp.exe").write_bytes(b"new")
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.result_file.write_text(
            "status=rollback_failed\nfrom=1.0.0\nto=1.5.0\nrc=8\nrollback_rc=16\nbackup=\"X\"\nlog=\"Y\"\n", "utf-8")
        res = u.consume_update_result()
        self.assertFalse(res["ok"])
        self.assertFalse(u.result_file.exists())
        state = json.loads(u.state_file.read_text("utf-8"))
        self.assertEqual(state["install_halt"]["status"], "rollback_failed")
        u._manifest = {"version": "2.0.0"}
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
            popen.assert_not_called()
        self.assertIn("clear_install_halt", str(cm.exception))
        self.assertIsNone(u._instance_lock)
        self.assertTrue(u.clear_install_halt())
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            u.install(staging)
            popen.assert_called_once()

    def test_consume_ok_advances_installed_watermarks_and_published_at_guard(self):
        self.write_manifest(self.build_release(version="2.0.0", published_at="2026-12-20T00:00:00Z")[0])
        u = self.make_updater()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        backup_one = u.backup_dir / "1.0.0-weird&(1)"
        backup_one.mkdir(parents=True)
        (backup_one / "old.txt").write_text("old", "utf-8")
        other_backup = u.backup_dir / "keep-me"
        other_backup.mkdir(parents=True)
        u.state_file.write_text(json.dumps({"pending_install": {"published_at": "2026-12-20T00:00:00Z"}}), "utf-8")
        u.result_file.write_text(
            f'status=ok\nfrom=1.0.0\nto=2.0.0\nbackup="{backup_one}"\nlog="C:\\\\tmp\\\\a&b.log"\n', "utf-8")
        res = u.consume_update_result()
        self.assertTrue(res["ok"])
        self.assertEqual(res["backup"], str(backup_one))
        self.assertTrue(backup_one.exists())
        self.assertTrue(other_backup.exists())
        state = json.loads(u.state_file.read_text("utf-8"))
        self.assertEqual(state["installed_version"], "2.0.0")
        self.assertEqual(state["installed_published_at"], au._parse_utc_timestamp("2026-12-20T00:00:00Z", "t"))
        self.assertNotIn("pending_install", state)
        # 更高版本但 published_at 早于已安装发布时间：硬拒绝
        self.write_manifest(self.build_release(version="2.1.0", published_at="2026-12-01T00:00:00Z")[0])
        self.logs.clear()
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("published_at 回退" in line for line in self.logs), self.logs)

    def test_download_revalidates_version_expiry_and_size_cap(self):
        self.write_manifest(self.build_release(version="1.2.0")[0])
        u = self.make_updater()
        self.assertIsNotNone(u.check(force=True))
        # 过期
        u._manifest["expires"] = "2000-01-01T00:00:00Z"
        with self.assertRaises(UpdateError) as cm:
            u.download()
        self.assertIn("已过期", str(cm.exception))
        # 低于当前版本
        u._manifest.pop("expires", None)
        u._manifest["version"] = "0.9.0"
        with self.assertRaises(UpdateError) as cm:
            u.download()
        self.assertIn("不高于当前版本", str(cm.exception))
        self.assertFalse(u.download.__self__._instance_lock)
        # 下载大小上限（manifest.size）
        self.write_manifest(self.build_release(version="1.2.0")[0])
        small = self.make_updater(max_download_size=16)
        self.assertIsNotNone(small.check(force=True))
        with self.assertRaises(UpdateError) as cm:
            small.download()
        self.assertIn("超过下载大小上限", str(cm.exception))
        # manifest 缺少 size 时仍按 max_download_size 硬上限拦截
        self.write_manifest(self.build_release(version="1.2.0")[0])
        nosize = self.make_updater(max_download_size=16)
        m = nosize.check(force=True)
        m.pop("size")
        with self.assertRaises(UpdateError) as cm:
            nosize.download()
        self.assertIn("超过", str(cm.exception))

    def test_extract_rejects_nfc_duplicate_and_overlong_path(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        p = make_zip(self.tmp / "nfc.zip", {"MyApp.exe": b"MZ", "caf\u00e9.txt": b"a", "cafe\u0301.txt": b"b"})
        u._zip_path = p
        with self.assertRaises(UpdateError) as cm:
            u.extract()
        self.assertIn("重复", str(cm.exception))
        long_name = "a" * 250 + "/x.txt"
        p2 = make_zip(self.tmp / "long.zip", {"MyApp.exe": b"MZ", long_name: b"x"})
        u._zip_path = p2
        with self.assertRaises(UpdateError) as cm:
            u.extract()
        self.assertIn("过长", str(cm.exception))

    def test_update_session_reuses_lock_for_public_methods_and_keeps_after_install(self):
        self.write_manifest(self.build_release(version="2.0.0")[0])
        u = self.make_updater()
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old")
        with u.session() as session:
            self.assertIsNotNone(session.check())
            downloaded = u.download()          # 应复用 session 持有的实例锁，不能自锁失败
            self.assertTrue(downloaded.is_file())
            staging = u.extract()
            self.assertTrue((staging / "MyApp.exe").is_file())
            with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                    mock.patch.object(au, "_is_process_elevated", return_value=False), \
                    mock.patch.object(au.subprocess, "Popen"):
                session.install(staging)
        # install 成功后退出 with 仍保持实例锁，避免主程序退出前被其他实例 cleanup 删除 staging
        self.assertIsNotNone(u._instance_lock)

    def test_cleanup_skips_while_active_apply_lock_then_cleans_old(self):
        self.write_manifest(self.build_release()[0])
        u = self.make_updater()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        staging_file = u.work_dir / "staging" / "MyApp.exe"
        staging_file.parent.mkdir(parents=True, exist_ok=True)
        staging_file.write_bytes(b"staged")
        part = u.work_dir / "download" / "a.part"
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"part")
        lock = u.work_dir / "apply_update_123.lock"
        lock.write_text("123", "utf-8")
        u.cleanup()
        self.assertTrue(staging_file.exists())
        self.assertTrue(part.exists())
        self.assertTrue(lock.exists())
        old = time.time() - 48 * 3600
        os.utime(lock, (old, old))
        u.cleanup()
        self.assertFalse(staging_file.exists())
        self.assertFalse(part.exists())
        self.assertFalse(lock.exists())

    def test_last_check_status_distinguishes_outcomes(self):
        self.write_manifest(self.build_release(version="1.2.0")[0])
        u = self.make_updater()
        self.assertIsNotNone(u.check(force=True))
        self.assertEqual(u.get_last_check_status()["status"], "update")
        u.current_version = "1.2.0"
        u._version_tuple = au.parse_version("1.2.0")
        self.assertIsNone(u.check(force=True))
        self.assertEqual(u.get_last_check_status()["status"], "up_to_date")
        bad = self.make_updater(manifest_path=self.src / "missing.json")
        self.assertIsNone(bad.check(force=True))
        self.assertEqual(bad.get_last_check_status()["status"], "failed")
        # 陈旧 manifest 不得残留：前一次成功后再失败，download 必须要求重新 check
        ok = self.make_updater()
        self.assertIsNotNone(ok.check(force=True))
        ok.manifest_urls = [str(self.src / "missing.json")]
        self.assertIsNone(ok.check(force=True))
        self.assertIsNone(ok._manifest)
        with self.assertRaises(UpdateError):
            ok.download()


class SevenReviewUpdaterTests(UpdaterTestBase):
    def _prepared_install(self, version="2.0.0"):
        self.write_manifest(self.build_release(version=version)[0])
        u = self.make_updater()
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old")
        staging = u.work_dir / "staging"
        staging.mkdir(parents=True)
        (staging / "MyApp.exe").write_bytes(b"new")
        u._manifest = {"version": version}
        return u, staging

    def test_manifest_name_tightened_and_channel_mapping(self):
        for bad in ("my latest.json", "update latest.json", "latest-beta .json", "latest.name.json.bak"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                au.validate_manifest_name(bad)
        self.assertEqual(au.validate_manifest_name("latest-beta.json"), "latest-beta.json")
        self.assertEqual(au.manifest_channel("latest.json"), "stable")
        self.assertEqual(au.manifest_channel("LATEST.JSON"), "stable")
        self.assertEqual(au.manifest_channel("latest-beta.json"), "beta")
        self.assertTrue(au.is_stable_channel_manifest("latest.json"))
        self.assertFalse(au.is_stable_channel_manifest("latest-beta.json"))

    def test_zip_member_rejects_windows_invalid_chars_and_leading_space(self):
        for bad in ("a*b.txt", "a?b.txt", 'a"b.txt', "a<b.txt", "a>b.txt", "a|b.txt", " leading.txt",
                    "dir/ leading.txt", "trail.txt ", "file. ", "dir./file.txt", "dir /file.txt"):
            with self.subTest(bad=bad), self.assertRaises(UpdateError):
                au._validate_zip_member_name(bad)
        self.assertEqual(au._validate_zip_member_name("dir/MyApp.exe"), "dir/MyApp.exe")
        self.assertEqual(au._validate_zip_member_name(".hidden/file.txt"), ".hidden/file.txt")

    def test_safe_name_does_not_collide_and_channel_lowercased(self):
        u1 = AutoUpdater(
            "MyApp", "1.0.0", exe_name="MyApp.exe", manifest_urls=[str(self.src / "latest.json")],
            allow_local_sources=True, trusted_keys={KID: PUB.hex()})
        u2 = AutoUpdater(
            "MyApp_", "1.0.0", exe_name="MyApp.exe", manifest_urls=[str(self.src / "latest.json")],
            allow_local_sources=True, trusted_keys={KID: PUB.hex()})
        self.assertEqual(u1.work_dir.name, "MyApp")
        self.assertEqual(u2.work_dir.name, "MyApp_")
        self.assertNotEqual(u1.work_dir, u2.work_dir)
        upper = AutoUpdater(
            "MyApp", "1.0.0", exe_name="MyApp.exe", manifest_urls=[str(self.src / "latest.json")],
            allow_local_sources=True, trusted_keys={KID: PUB.hex()}, channel="Stable")
        lower = AutoUpdater(
            "MyApp", "1.0.0", exe_name="MyApp.exe", manifest_urls=[str(self.src / "latest.json")],
            allow_local_sources=True, trusted_keys={KID: PUB.hex()}, channel="stable")
        self.assertEqual(upper.channel, "stable")
        self.assertEqual(upper.work_dir, lower.work_dir)
        upper.work_dir.mkdir(parents=True, exist_ok=True)
        upper._save_state({"channel": upper.channel})
        self.assertEqual(json.loads(upper.state_file.read_text("utf-8"))["channel"], "stable")

    def test_default_exe_name_non_frozen_error_has_explicit_hint(self):
        fake_exe = self.tmp / "python3.11"
        fake_exe.write_text("", "utf-8")
        with mock.patch.object(sys, "executable", str(fake_exe)), \
                mock.patch.object(sys, "frozen", False, create=True):
            with self.assertRaises(ValueError) as cm:
                AutoUpdater("MyApp", "1.0.0", manifest_urls=[str(self.src / "latest.json")],
                            allow_local_sources=True, trusted_keys={KID: PUB.hex()})
        self.assertIn("非 frozen 环境请显式传入 exe_name='YourApp.exe'", str(cm.exception))

    def test_install_rejects_active_apply_lock_and_atomic_lock_written(self):
        u, staging = self._prepared_install()
        u.work_dir.mkdir(parents=True, exist_ok=True)
        fresh = u.work_dir / "apply_update_active.lock"
        fresh.write_text("999", "utf-8")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
            popen.assert_not_called()
        self.assertIn("已有更新正在安装", str(cm.exception))
        self.assertIn("apply_update", str(cm.exception))
        # 超 24h 的旧锁不拦截，但新一次安装会原子创建自己的锁并写 pid/时间
        old_time = time.time() - 48 * 3600
        os.utime(fresh, (old_time, old_time))
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            bat = u.install(staging)
            popen.assert_called_once()
        new_locks = [lp for lp in u.work_dir.glob("apply_update_*.lock") if lp != fresh]
        self.assertEqual(len(new_locks), 1)
        content = new_locks[0].read_text("utf-8")
        self.assertIn(f"pid={os.getpid()}", content)
        self.assertIn("started_at=", content)
        self.assertEqual(new_locks[0].stem, bat.stem)
        active = u._active_apply_locks()
        self.assertEqual(active, [new_locks[0]])

    def test_install_lock_create_conflict_cleans_up(self):
        u, staging = self._prepared_install()
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(u, "_check_install_preconditions"), \
                mock.patch.object(au.os, "open", side_effect=FileExistsError("exists")), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
            popen.assert_not_called()
        self.assertIn("apply_update 锁已存在", str(cm.exception))
        self.assertIsNone(u._instance_lock)


class FinalQaBatAndCmdTests(unittest.TestCase):
    """v1.4.7 质检整改回归：bat 重启工作目录、cmd 命令行引号、UTF-8 bat 的 chcp。"""

    def test_apply_bat_restarts_exe_in_app_dir(self):
        text = au.render_apply_bat(r"C:\Apps\My App", r"C:\Work\staging", 1, "MyApp.exe", True)
        for status in ("ok", "backup_failed", "rolled_back"):
            self.assertIn(
                f'if /i "%STATUS%"=="{status}" if /i "%AUTOSTART%"=="1" '
                f'start "" /D "%APPDIR%" "%APPDIR%\\%EXENAME%"',
                text,
            )

    def test_apply_cmdline_quotes_bat_path_with_double_layer(self):
        cmdline = au._apply_cmdline(r"C:\Users\R&D X\AppData\Local\AppUpdater\MyApp\apply_update_1.bat")
        self.assertIn('" /d /s /c ""', cmdline)
        self.assertTrue(cmdline.endswith('.bat""'))
        self.assertIn(r'C:\Users\R&D X\AppData\Local\AppUpdater\MyApp\apply_update_1.bat', cmdline)
        self.assertEqual(cmdline.count('"'), 6)

    def test_write_bat_adds_chcp_only_for_utf8_encoding(self):
        with tempfile.TemporaryDirectory(prefix="bat-enc-") as td:
            p = Path(td) / "a.bat"
            text = au.render_apply_bat(r"C:\应用\App", r"C:\工作\staging", 1, "MyApp.exe", True)
            with mock.patch.object(au.locale, "getpreferredencoding", return_value="utf-8"):
                au._write_bat(p, text)
            data = p.read_bytes()
            self.assertTrue(data.startswith(b"@echo off\r\nchcp 65001 >nul\r\n"))
            self.assertIn("应用".encode("utf-8"), data)
            with mock.patch.object(au.locale, "getpreferredencoding", return_value="gbk"):
                au._write_bat(p, text)
            data = p.read_bytes()
            self.assertTrue(data.startswith(b"@echo off\r\nsetlocal"))
            self.assertNotIn(b"chcp 65001", data)
            self.assertIn("应用".encode("gbk"), data)

    def test_write_bat_falls_back_to_chcp_on_encode_error_even_non_utf8_locale(self):
        with tempfile.TemporaryDirectory(prefix="bat-enc-") as td:
            p = Path(td) / "b.bat"
            text = au.render_apply_bat(r"C:\应用\App", r"C:\staging", 1, "MyApp.exe", True)
            # ascii 是合法编码但编不了中文：异常路径应切到 UTF-8 并补 chcp 65001
            with mock.patch.object(au.locale, "getpreferredencoding", return_value="ascii"):
                au._write_bat(p, text)
            data = p.read_bytes()
            self.assertTrue(data.startswith(b"@echo off\r\nchcp 65001 >nul\r\n"))
            self.assertIn("应用".encode("utf-8"), data)

    def test_redact_ipv6_keeps_brackets(self):
        self.assertEqual(au._redact("https://[::1]:8443/a/b?token=x"), "https://[::1]:8443/a/b")
        self.assertEqual(au._redact("https://alice:pw@example.com/a/b?x=1"), "https://example.com/a/b")



class UpdatePolicyTests(UpdaterTestBase):
    """v1.5.0 更新拒绝策略可配置化：balanced 默认仅告警、strict 恢复 v1.4.7 行为。"""

    def prepare_install(self, policy="balanced", **kw):
        self.write_manifest(self.build_release(version="2.0.0")[0])
        u = self.make_updater(policy=policy, **kw)
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True, exist_ok=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old exe")
        staging = u.work_dir / "staging"
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "MyApp.exe").write_bytes(b"new exe")
        u._manifest = {"version": "2.0.0"}
        return u, staging

    def _advance_watermark(self, u, version="2.0.0", published_at="2026-12-20T00:00:00Z"):
        u.work_dir.mkdir(parents=True, exist_ok=True)
        if published_at:
            u.state_file.write_text(
                json.dumps({"pending_install": {"published_at": published_at}}), "utf-8")
        u.result_file.write_text(f"status=ok\nfrom=1.0.0\nto={version}\n", "utf-8")
        res = u.consume_update_result()
        self.assertTrue(res["ok"])

    def test_resolve_policy_defaults_presets_dict_and_invalid(self):
        p = au.resolve_policy()
        self.assertEqual(
            (p.elevated_install, p.protected_install_dir, p.rollback_guard),
            ("warn", "warn", "warn"),
        )
        self.assertEqual(au.resolve_policy(None), p)
        self.assertIs(au.resolve_policy(p), p)
        strict = au.resolve_policy(" STRICT ")
        self.assertEqual(
            (strict.elevated_install, strict.protected_install_dir, strict.rollback_guard),
            ("block", "block", "block"),
        )
        part = au.resolve_policy({"elevated_install": "block"})
        self.assertEqual(
            (part.elevated_install, part.protected_install_dir, part.rollback_guard),
            ("block", "warn", "warn"),
        )
        self.assertEqual(au.UpdatePolicy(elevated_install=" Allow ").elevated_install, "allow")
        for bad in ("bogus", 123, ["warn"]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    au.resolve_policy(bad)
        for bad in ({"elevated_install": "bogus"}, {"unknown": "block"}, {"rollback_guard": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    au.resolve_policy(bad)
        with self.assertRaises(ValueError):
            au.UpdatePolicy(rollback_guard="nope")

    def test_auto_updater_policy_defaults_and_legacy_flags(self):
        u = self.make_updater(policy="balanced")
        self.assertEqual(
            (u.policy.elevated_install, u.policy.protected_install_dir, u.policy.rollback_guard),
            ("warn", "warn", "warn"),
        )
        self.assertTrue(u.allow_elevated_install)
        self.assertTrue(u.allow_rollback)
        u_allow = self.make_updater(policy="balanced", allow_elevated_install=True, allow_rollback=True)
        self.assertEqual((u_allow.policy.elevated_install, u_allow.policy.rollback_guard), ("allow", "allow"))
        u_block = self.make_updater(policy="balanced", allow_elevated_install=False, allow_rollback=False)
        self.assertEqual((u_block.policy.elevated_install, u_block.policy.rollback_guard), ("block", "block"))
        self.assertFalse(u_block.allow_elevated_install)
        self.assertFalse(u_block.allow_rollback)
        # 旧代码的属性读写仍然生效
        u.allow_elevated_install = False
        self.assertEqual(u.policy.elevated_install, "block")
        u.allow_elevated_install = True
        self.assertEqual(u.policy.elevated_install, "allow")
        u.allow_rollback = False
        self.assertEqual(u.policy.rollback_guard, "block")
        u.allow_rollback = True
        self.assertEqual(u.policy.rollback_guard, "allow")
        u_strict = self.make_updater(policy="strict")
        self.assertEqual(
            (u_strict.policy.elevated_install, u_strict.policy.protected_install_dir, u_strict.policy.rollback_guard),
            ("block", "block", "block"),
        )
        with self.assertRaises(ValueError):
            self.make_updater(policy="bogus")

    def test_elevated_install_balanced_warns_and_proceeds(self):
        u, staging = self.prepare_install(policy="balanced")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=True), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            u.install(staging)
        popen.assert_called_once()
        self.assertTrue(any("[policy][warn] elevated_install" in line for line in self.logs), self.logs)
        self.assertTrue(any("elevated_install" in line for line in u.get_policy_warnings()), self.logs)
        copy = u.get_policy_warnings()
        copy.append("tampered")
        self.assertNotIn("tampered", u.get_policy_warnings())

    def test_elevated_install_allow_mode_is_silent(self):
        u, staging = self.prepare_install(policy={"elevated_install": "allow"})
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=True), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            u.install(staging)
        popen.assert_called_once()
        self.assertFalse(any("elevated_install" in line for line in self.logs), self.logs)
        self.assertEqual(u.get_policy_warnings(), [])

    def test_elevated_install_strict_blocks(self):
        u, staging = self.prepare_install(policy="strict")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=True), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
        self.assertIn("管理员权限", str(cm.exception))
        popen.assert_not_called()
        self.assertEqual(u.get_policy_warnings(), [])

    def test_elevated_probe_failure_fails_closed(self):
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.dict(sys.modules, {"ctypes": None}):
            self.assertTrue(au._is_process_elevated())

    def test_install_ignores_corrupt_installed_published_at_state(self):
        u, staging = self.prepare_install(policy="balanced")
        u._manifest = {"version": "2.0.0", "published_at": "2026-12-20T00:00:00Z"}
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.state_file.write_text(
            json.dumps({"installed_version": "2.0.0", "installed_published_at": "bad"}),
            "utf-8",
        )
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            u.install(staging)
        popen.assert_called_once()

    def test_last_check_status_property_includes_late_policy_warnings(self):
        u, staging = self.prepare_install(policy="balanced")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=True), \
                mock.patch.object(au.subprocess, "Popen"):
            u.install(staging)
        self.assertTrue(any("elevated_install" in line for line in u.last_check_status.get("policy_warnings", [])))
        self.assertEqual(u.get_last_check_status(), u.last_check_status)

    def test_protected_install_dir_balanced_warns_and_proceeds(self):
        protected_root = self.tmp / "ProgramFiles"
        u, staging = self.prepare_install(policy="balanced")
        u.app_dir = protected_root / "MyApp"
        u.app_dir.mkdir(parents=True, exist_ok=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old exe")
        with mock.patch.dict(os.environ, {"ProgramFiles": str(protected_root)}), \
                mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            u.install(staging)
        popen.assert_called_once()
        self.assertTrue(any("[policy][warn] protected_install_dir" in line for line in self.logs), self.logs)

    def test_protected_install_dir_strict_blocks(self):
        protected_root = self.tmp / "ProgramFiles"
        u, staging = self.prepare_install(policy="strict")
        u.app_dir = protected_root / "MyApp"
        u.app_dir.mkdir(parents=True, exist_ok=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old exe")
        with mock.patch.dict(os.environ, {"ProgramFiles": str(protected_root)}), \
                mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
        self.assertIn("位于受保护目录", str(cm.exception))
        popen.assert_not_called()

    def test_protected_dir_warn_still_fails_when_not_writable(self):
        protected_root = self.tmp / "ProgramFiles"
        u, staging = self.prepare_install(policy="balanced")
        u.app_dir = protected_root / "MyApp"
        u.app_dir.mkdir(parents=True, exist_ok=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old exe")
        with mock.patch.dict(os.environ, {"ProgramFiles": str(protected_root)}), \
                mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.tempfile, "mkstemp", side_effect=PermissionError("denied")):
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
        self.assertIn("安装目录不可写", str(cm.exception))

    def test_rollback_guard_balanced_warns_and_keeps_watermark(self):
        self.write_manifest(self.build_release(version="2.0.0", published_at="2026-12-20T00:00:00Z")[0])
        u = self.make_updater(policy="balanced")
        self.assertIsNotNone(u.check(force=True))
        self._advance_watermark(u)
        self.write_manifest(self.build_release(version="1.5.0", published_at="2026-12-21T00:00:00Z")[0])
        self.logs.clear()
        got = u.check(force=True)
        self.assertIsNotNone(got)
        self.assertEqual(got["version"], "1.5.0")
        self.assertTrue(any("[policy][warn] rollback_guard" in line for line in self.logs), self.logs)
        status = u.get_last_check_status()
        self.assertEqual(status["status"], "update")
        self.assertTrue(any("rollback_guard" in item for item in status.get("policy_warnings", [])))
        self.assertEqual(json.loads(u.state_file.read_text("utf-8"))["installed_version"], "2.0.0")
        # 下一次 check 开头清空上一轮告警；高于已安装水位的版本不再触发回滚告警
        self.write_manifest(self.build_release(version="2.1.0", published_at="2026-12-21T00:00:00Z")[0])
        self.assertIsNotNone(u.check(force=True))
        self.assertEqual(u.get_policy_warnings(), [])
        self.assertNotIn("policy_warnings", u.get_last_check_status())

    def test_rollback_guard_strict_blocks_as_v147(self):
        self.write_manifest(self.build_release(version="2.0.0", published_at="2026-12-20T00:00:00Z")[0])
        u = self.make_updater(policy="strict")
        self.assertIsNotNone(u.check(force=True))
        self._advance_watermark(u)
        self.write_manifest(self.build_release(version="1.5.0", published_at="2026-12-21T00:00:00Z")[0])
        self.logs.clear()
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("拒绝疑似回滚" in line and "installed_version" in line for line in self.logs), self.logs)
        self.assertEqual(u.get_last_check_status()["status"], "rollback_blocked")

    def test_rollback_guard_published_at_balanced_warns(self):
        self.write_manifest(self.build_release(version="2.0.0", published_at="2026-12-20T00:00:00Z")[0])
        u = self.make_updater(policy="balanced")
        self.assertIsNotNone(u.check(force=True))
        self._advance_watermark(u, published_at="2026-12-20T00:00:00Z")
        self.write_manifest(self.build_release(version="2.1.0", published_at="2026-12-01T00:00:00Z")[0])
        self.logs.clear()
        got = u.check(force=True)
        self.assertIsNotNone(got)
        self.assertEqual(got["version"], "2.1.0")
        self.assertTrue(any("published_at 回退候选" in line for line in self.policy_logs_containing("rollback_guard")), self.logs)

    def policy_logs_containing(self, needle):
        return [line for line in self.logs if needle in line]

    def test_rollback_guard_download_and_install_revalidation_balanced(self):
        self.write_manifest(self.build_release(version="2.0.0", published_at="2026-12-20T00:00:00Z")[0])
        u = self.make_updater(policy="balanced")
        self.assertIsNotNone(u.check(force=True))
        self._advance_watermark(u)
        m15, _ = self.build_release(version="1.5.0", published_at="2026-12-21T00:00:00Z")
        self.write_manifest(m15)
        self.logs.clear()
        got = u.check(force=True)
        self.assertEqual(got["version"], "1.5.0")
        self.assertTrue(u.download().is_file())
        self.assertTrue(any("继续下载（复核阶段）" in line for line in self.policy_logs_containing("rollback_guard")), self.logs)
        staging = u.extract()
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True, exist_ok=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old exe")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            u.install(staging)
        popen.assert_called_once()
        self.assertTrue(any("继续安装（复核阶段）" in line for line in self.policy_logs_containing("rollback_guard")), self.logs)

    def test_rollback_guard_download_and_install_revalidation_strict(self):
        self.write_manifest(self.build_release(version="2.0.0", published_at="2026-12-20T00:00:00Z")[0])
        u = self.make_updater(policy="strict")
        self.assertIsNotNone(u.check(force=True))
        self._advance_watermark(u)
        m15, _ = self.build_release(version="1.5.0", published_at="2026-12-21T00:00:00Z")
        self.write_manifest(m15)
        u._manifest = m15
        with self.assertRaises(UpdateError) as cm:
            u.download()
        self.assertIn("拒绝疑似回滚下载", str(cm.exception))
        # 安装前复核：严格模式同样拒绝
        staging = u.work_dir / "staging"
        staging.mkdir(parents=True, exist_ok=True)
        (staging / "MyApp.exe").write_bytes(b"new exe")
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True, exist_ok=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old exe")
        u._manifest = m15
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            with self.assertRaises(UpdateError) as cm2:
                u.install(staging)
        self.assertIn("拒绝疑似回滚安装", str(cm2.exception))
        popen.assert_not_called()
        self.assertIsNone(u._instance_lock)

    def test_rollback_guard_published_at_download_install_balanced_warns(self):
        self.write_manifest(self.build_release(version="2.0.0", published_at="2026-12-20T00:00:00Z")[0])
        u = self.make_updater(policy="balanced")
        self.assertIsNotNone(u.check(force=True))
        self._advance_watermark(u, published_at="2026-12-20T00:00:00Z")
        m21, _ = self.build_release(version="2.1.0", published_at="2026-12-01T00:00:00Z")
        u._manifest = m21
        self.logs.clear()
        self.assertTrue(u.download().is_file())
        self.assertTrue(any("published_at 早于已安装版本发布时间" in line
                            for line in self.policy_logs_containing("rollback_guard")), self.logs)
        staging = u.extract()
        u.app_dir = self.tmp / "app"
        u.app_dir.mkdir(parents=True, exist_ok=True)
        (u.app_dir / "MyApp.exe").write_bytes(b"old exe")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True),                 mock.patch.object(au, "_is_process_elevated", return_value=False),                 mock.patch.object(au.subprocess, "Popen") as popen:
            u.install(staging)
        popen.assert_called_once()
        self.assertTrue(any("继续安装（复核阶段）" in line
                            for line in self.policy_logs_containing("rollback_guard")), self.logs)

    def test_balanced_policy_keeps_install_halt_rejection(self):
        u, staging = self.prepare_install(policy="balanced")
        u.work_dir.mkdir(parents=True, exist_ok=True)
        u.result_file.write_text(
            "status=rollback_failed\nfrom=1.0.0\nto=2.0.0\nrc=8\nrollback_rc=16\n", "utf-8")
        self.assertFalse(u.consume_update_result()["ok"])
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(au, "_is_process_elevated", return_value=False), \
                mock.patch.object(au.subprocess, "Popen") as popen:
            with self.assertRaises(UpdateError) as cm:
                u.install(staging)
        self.assertIn("clear_install_halt", str(cm.exception))
        popen.assert_not_called()
        self.assertIsNone(u._instance_lock)

    def test_balanced_policy_keeps_signature_expiry_and_sha256_rejections(self):
        m, _ = self.build_release()
        m["notes"] = "tampered"
        self.write_manifest(m)
        u = self.make_updater(policy="balanced")
        self.assertIsNone(u.check(force=True))
        self.assertTrue(any("签名校验失败" in line for line in self.logs), self.logs)
        # 过期与 sha256 篡改在 balanced 下仍强制拒绝
        self.write_manifest(self.build_release(version="1.2.0")[0])
        self.assertIsNotNone(u.check(force=True))
        u._manifest["expires"] = "2000-01-01T00:00:00Z"
        with self.assertRaises(UpdateError) as cm:
            u.download()
        self.assertIn("已过期", str(cm.exception))
        u._manifest.pop("expires")
        u._manifest["sha256"] = "0" * 64
        with self.assertRaises(UpdateError) as cm2:
            u.download()
        self.assertIn("SHA256", str(cm2.exception))

    def test_balanced_policy_keeps_staging_and_apply_lock_rejections(self):
        u, staging = self.prepare_install(policy="balanced")
        outside = self.tmp / "outside_staging"
        outside.mkdir()
        (outside / "MyApp.exe").write_bytes(b"new exe")
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True),                 mock.patch.object(au, "_is_process_elevated", return_value=False),                 mock.patch.object(au.subprocess, "Popen") as popen:
            with self.assertRaises(UpdateError) as cm:
                u.install(outside)
        self.assertIn("staging", str(cm.exception))
        popen.assert_not_called()
        self.assertIsNone(u._instance_lock)
        with mock.patch.object(au, "_IS_WINDOWS", True), mock.patch.object(sys, "frozen", True, create=True),                 mock.patch.object(u, "_check_install_preconditions"),                 mock.patch.object(au.os, "open", side_effect=FileExistsError("exists")),                 mock.patch.object(au.subprocess, "Popen") as popen2:
            with self.assertRaises(UpdateError) as cm2:
                u.install(staging)
        self.assertIn("apply_update 锁已存在", str(cm2.exception))
        popen2.assert_not_called()
        self.assertIsNone(u._instance_lock)


if __name__ == "__main__":
    unittest.main()
