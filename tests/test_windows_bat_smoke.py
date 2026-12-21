"""Windows 实机 bat 集成冒烟：验证等待、替换、备份、结果文件与超时安全中止。"""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "updater") not in sys.path:
    sys.path.insert(0, str(_ROOT / "updater"))

import app_updater as au


@unittest.skipUnless(os.name == "nt", "仅 Windows 运行真实 cmd.exe 集成测试")
class WindowsBatIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bat-smoke-")
        self.tmp = Path(self._tmp.name)
        self.app = self.tmp / "app"
        self.staging = self.tmp / "staging"
        self.work = self.tmp / "work"
        self.app.mkdir()
        self.staging.mkdir()
        self.work.mkdir()
        (self.app / "MyApp.exe").write_bytes(b"old exe")
        (self.app / "old_only.txt").write_text("old", "utf-8")
        (self.staging / "MyApp.exe").write_bytes(b"new exe v2")

    def tearDown(self):
        self._tmp.cleanup()

    def _run_bat(self, pid, wait_seconds=10):
        bat = self.work / "apply.bat"
        text = au.render_apply_bat(
            str(self.app), str(self.staging), pid, "MyApp.exe", False,
            backup=str(self.work / "backup"), work_dir=str(self.work),
            from_version="1.0.0", to_version="1.2.0", wait_seconds=wait_seconds,
        )
        au._write_bat(bat, text)
        subprocess.run(["cmd.exe", "/c", str(bat)], cwd=str(self.work), timeout=60, check=False)
        result = self.work / "update_result.txt"
        return result.read_text("utf-8", errors="replace") if result.exists() else ""

    def test_apply_bat_replaces_and_reports_ok(self):
        proc = subprocess.Popen(["cmd.exe", "/c", "exit", "0"])
        pid = proc.pid
        proc.wait(timeout=10)
        result = self._run_bat(pid, wait_seconds=10)
        self.assertIn("status=ok", result)
        self.assertIn("backup=", result)
        self.assertIn("log=", result)
        self.assertEqual((self.app / "MyApp.exe").read_bytes(), b"new exe v2")
        # 覆盖不使用 /PURGE：不在更新包内的组织/用户文件必须保留
        self.assertTrue((self.app / "old_only.txt").exists())
        self.assertEqual((self.app / "old_only.txt").read_text("utf-8"), "old")
        self.assertEqual((self.work / "backup" / "MyApp.exe").read_bytes(), b"old exe")
        self.assertTrue((self.work / "apply.log").exists())

    def test_wait_timeout_aborts_without_touching_install_dir(self):
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"])
        try:
            result = self._run_bat(sleeper.pid, wait_seconds=1)
            self.assertIn("status=wait_timeout", result)
            self.assertEqual((self.app / "MyApp.exe").read_bytes(), b"old exe")
            self.assertTrue((self.app / "old_only.txt").exists())
            self.assertFalse((self.work / "backup").exists())
        finally:
            sleeper.terminate()
            try:
                sleeper.wait(timeout=5)
            except subprocess.TimeoutExpired:
                sleeper.kill()


    def test_existing_backup_dir_fails_safely_without_deleting_it(self):
        backup = self.work / "backup"
        backup.mkdir()
        (backup / "keep.txt").write_text("keep", "utf-8")
        proc = subprocess.Popen(["cmd.exe", "/c", "exit", "0"])
        pid = proc.pid
        proc.wait(timeout=10)
        result = self._run_bat(pid, wait_seconds=10)
        self.assertIn("status=backup_failed", result)
        self.assertIn("backup=", result)
        self.assertEqual((self.app / "MyApp.exe").read_bytes(), b"old exe")
        self.assertTrue((self.app / "old_only.txt").exists())
        self.assertEqual((backup / "keep.txt").read_text("utf-8"), "keep")

if __name__ == "__main__":
    unittest.main()
